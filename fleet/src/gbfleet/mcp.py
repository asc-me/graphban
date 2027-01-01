"""The local stdio surface. PRD-22 S3 and D-a.

**Two servers, and only one of them has authority.** Arbitration is remote and
authoritative; process control is local and unprivileged. The planner attaches both:

    planner
     ├─ graphban   (remote HTTP)  → mint_enrolment, propose_allocation, assign_role, fleet_status
     └─ gbfleet    (local stdio)  → spawn, stop, ps, orphans

`gbfleet` runs on the developer's machine and the Graphban server never learns its calls
happened. **There are no HTTP routes on this surface and no HTTP status codes anywhere
in it** — the grill misread that three times, asking for the endpoint URLs by which the
supervisor would invoke `spawn` on the Graphban server. There are none.

**Authentication is process ownership.** The planner speaks over a pipe to a child it
launched. There is no credential on this surface because there is nothing for one to
protect: `spawn` takes a seat it cannot mint and a cluster it cannot assign. It is a
launcher, and a launcher that lies gets a process the server refuses.

**Errors are tool results carrying `isError`**, with the message in `content` — the same
shape the Graphban server uses. A JSON-RPC error is reserved for the protocol itself
(unparseable input, an unknown method), because the planner must be able to tell *your
adapter is broken* from *the supervisor is gone*, and collapsing those two into one
transport failure is exactly what takes that away.

**`spawn` starts ONE child and takes no count.** The planner decides how many to run:
it holds both servers, so it can read `collision_clusters` and `get_backlog` itself,
mint that many seats, and call this once per child. The supervisor executes. That is
D-j's shape — the server computes, the planner commits, the supervisor executes — and it
is why nothing here needs to know how much work is outstanding.
"""

from __future__ import annotations

import threading
import time

import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

from . import block as block_mod
from . import pieces as pieces_mod
from . import worktree as wt_mod
from .adapters import AdapterError, Tuning
from .tiers import TierTable
from . import matrix as matrix_mod
from .client import Graphban, ProtocolError, ToolFailed
from .hostos import pid_is_alive, who_holds_file_check
from .lock import Acquired, Holder, RepoLocked, acquire, describe_holder, release
from .seat import Seat
from .spawn import Child, LaunchFailed, Reason, stop
from .progress import NEVER_WROTE
from . import adopt as adopt_mod
from . import observe
from .supervisor import (
    Limits, LaunchFactory, Partition, Wave, WaveBase, _reap_exited, _tree_for, item_status,
    resolve_wave_base, saved_host_id, start_one, watch_tick,
)

PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "gbfleet"

#: JSON-RPC codes used for PROTOCOL failures only. A tool that fails is a successful
#: exchange carrying `isError`, not one of these.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601

TOOLS: list[dict[str, Any]] = [
    {
        "name": "spawn",
        "description": (
            "Start ONE fleet member on a seat you already minted, in its own worktree. "
            "Takes no count: mint a seat and call this per child. Returns its agent id "
            "once it registers, or an error naming the adapter if it never does. The "
            "reply's `base` names the ref that worktree was cut from and which rule chose "
            "it — `--base`, the project's measured `gitops.base_branch`, or the remote's "
            "default ref; never this checkout's HEAD."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "adapter": {"type": "string", "description": "Vendor to run. Named, never inferred. Optional when `tier` is given."},
                "tier": {
                    "type": "string",
                    "description": (
                        "A tier the operator mapped at launch (`gbfleet mcp --tier "
                        "cheap=gbagent:<model>`), resolved to adapter+model here (PRD-36 D6). "
                        "`adapter`/`model` override it when both are given. Unmapped: refused "
                        "naming the flag."
                    ),
                },
                "role": {"type": "string", "description": "DEPRECATED (S5/GRPH-758): accepted and ignored. The matrix key is now harness × model × lane × tier; role has been removed."},
                "lane": {"type": "string", "description": "frontend | backend | mixed; narrows the matrix rows. Default any."},
                "item": {
                    "type": "string",
                    "description": (
                        "The item this seat is BOUND to (from delegate(seat=true)), so the "
                        "instruction names it and gbagent gets --item. The registration "
                        "reply's `assigned` is the authority; this only tells the child what "
                        "to expect."
                    ),
                },
                "enrolment_code": {"type": "string", "description": "The seat. Single-use."},
                "wave": {"type": "string", "description": "Names the branch: gb/<wave>-<n>."},
                "fallback_model": {
                    "type": "string",
                    "description": (
                        "claude only. Comma-separated models to try when the primary is "
                        "overloaded. An unattended child that cannot get a model never "
                        "registers, so this turns a dead spawn into a slower one."
                    ),
                },
                "effort": {
                    "type": "string",
                    "description": "grok only. Reasoning effort, passed through unvalidated.",
                },
                "turns": {
                    "type": "string",
                    "description": (
                        "gbagent only. Turn budget (PRD-24 D6). Required for gbagent: the "
                        "adapter refuses to guess it, so a gbagent spawn without it exits "
                        "before registering."
                    ),
                },
                "window": {
                    "type": "string",
                    "description": (
                        "gbagent only. The model's context window in tokens (PRD-24 D7). "
                        "Required for gbagent, for the same reason as `turns`."
                    ),
                },
                "debug": {
                    "type": "boolean",
                    "description": (
                        "Ask this vendor to write a debug log beside its stdout. grok and "
                        "claude can; cursor-agent and gbagent have no such flag and the "
                        "reply says so rather than leaving you to assume otherwise."
                    ),
                },
                "model": {
                    "type": "string",
                    "description": (
                        "Vendor model for this child, e.g. 'sonnet' or 'grok-4.5'. Omit "
                        "for the vendor default. NAMED, never inferred — the supervisor "
                        "carries it and chooses nothing."
                    ),
                },
                "child_wall_clock": {
                    "type": "number",
                    "description": (
                        "Per-child wall-clock cap in seconds, overriding the process default "
                        "(3600). Use for effort-8 frontier slices that need more than an hour; "
                        "omit to use the process default set by --child-wall-clock."
                    ),
                },
            },
            "required": ["enrolment_code"],
        },
    },
    {
        "name": "stop",
        "description": (
            "Stop a child by agent id or pid. Idempotent — stopping something already "
            "gone is not an error. Cleans up nothing: the worktree survives for salvage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "pid": {"type": "integer"},
                "reason": {"type": "string", "description": "asked | scaled_down | shutdown"},
            },
        },
    },
    {
        "name": "ps",
        "description": (
            "Children this supervisor started, running or not, with why each stopped, how "
            "much each has WRITTEN, and what its work came to. `running` alone cannot tell a "
            "child that is thinking from one that is wedged — `output.silent_for` and `quiet` "
            "can — nor a child that signed off from one that did nothing, which is what "
            "`outcome` is for: `did`, `nothing`, or `unknown` when the ledger cannot be asked."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "orphans",
        "description": (
            "gb/ branches with no worktree, and whether each carries a salvage commit. "
            "Mechanical: whether a half-finished diff is worth resuming is yours to decide."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def read_preferences(client) -> tuple["matrix_mod.Profile | None", "matrix_mod.Policy", str,
                                      "matrix_mod.Measured", "matrix_mod.CapMeasured",
                                      "TierMap"]:
    """PRD-37 D9/D10: the key owner's profile and the project's policy ride on `fleet_status`,
    read ONCE at launch — a profile change is read at the next launch, not mid-run (PRD-36
    D16). A server that cannot be reached leaves both empty and says so, so a resolution made
    without them is explained as `profile: none` rather than mistaken for a preference.

    GRPH-1003 adds the tier map on the same call, for the same reason: it is routing, and a
    wave's routing has to be READ rather than inferred from the wheel version now that a
    deployment can retune its own.
    """
    profile, policy, note, measured, _bands, cap, _suggestions, tiers = read_status(client)
    return profile, policy, note, measured, cap, tiers


@dataclass(frozen=True)
class TierMap:
    """This deployment's tier map as the server stated it at wave start (GRPH-1003).

    `reachable` is the load-bearing half, and the reason this is a class rather than the bare
    dict `matrix.tier_map_of` returns. An empty `overrides` with `reachable=True` means the
    packaged matrix governs — a decision the deployment made and can see. An empty `overrides`
    with `reachable=False` means NOBODY ASKED. A supervisor that treated those alike would
    route a wave on the wheel's defaults and report that as the operator's choice, which is
    this repo's recurring defect class: an absence reading as a clean result.
    """

    overrides: dict = field(default_factory=dict)
    reachable: bool = True

    def apply(self, matrix: "matrix_mod.Matrix") -> tuple["matrix_mod.Matrix", list[str]]:
        """The matrix this wave resolves against, plus anything layering had to say.

        Unreachable returns the PACKAGED matrix and no note of its own: `read_status` already
        put the unreachability in the launch note, and saying it twice in one stderr is noise
        where the operator is trying to read what happened.
        """
        if not self.reachable:
            return matrix, []
        return matrix_mod.apply_tier_overrides(matrix, self.overrides)


def read_status(client) -> tuple["matrix_mod.Profile | None", "matrix_mod.Policy", str,
                                 "matrix_mod.Measured", "matrix_mod.Bands",
                                 "matrix_mod.CapMeasured", list, "TierMap"]:
    """`read_preferences` plus the band breakdown (PRD-38 D9), on ONE `fleet_status` call.

    Two entry points rather than a fifth element on the old tuple: the resolver's callers must
    not acquire a dimension the resolver cannot supply a value for, and only the doctor — which
    prints for a person — has any business with bands and probe suggestions. Capability cells
    (PRD-41) travel with the same payload and feed `resolve(..., capabilities=...)`.
    """
    try:
        # GRPH-2791. The one read that needs `measured`: every other roster read is
        # `view=roster`, which leaves the matrix out.
        status = client.fleet_status(view="lean") or {}
    except Exception as exc:  # noqa: BLE001 - the note is the point
        return (None, matrix_mod.Policy(),
                f"fleet_status unreachable ({str(exc)[:80]}); resolving with no profile or "
                "policy and the packaged matrix — the tier map was not read, not empty",
                {}, {}, {}, [], TierMap(reachable=False))
    profile = matrix_mod.Profile.of(status.get("profile"))
    policy = matrix_mod.Policy.of(status.get("policy"))
    measured = matrix_mod.measured_of(status.get("measured"))
    bands = matrix_mod.bands_of(status.get("measured"))
    cap = matrix_mod.cap_measured_of(status.get("measured"))
    suggestions = list(status.get("probe_suggestions") or [])
    tier_map = TierMap(overrides=matrix_mod.tier_map_of(status.get("tier_map")))
    n_cells = len(cap) or len(measured)
    note = (f"profile {profile.user} ({len(profile.defaults)} default(s))" if profile else "profile: none") + \
           ("; policy on" if status.get("policy") else "; policy: none") + \
           f"; measured cells: {n_cells}" + \
           (f"; tier map: {len(tier_map.overrides)} override(s)" if tier_map.overrides
            else "; tier map: packaged")
    return profile, policy, note, measured, bands, cap, suggestions, tier_map


@dataclass
class Fleet:
    """Everything one supervisor process is holding.

    The lock is held for the server's lifetime (D-h), so a second `gbfleet mcp` on the
    same repository refuses to start rather than exceeding `--max-workers` between them.
    """

    repo: Path
    workspace: Path
    client: Graphban
    launch_for: Callable[..., LaunchFactory]
    lock: Acquired | None = None
    limits: Limits = field(default_factory=Limits)
    partition: Partition = field(default_factory=Partition)
    children: list[Child] = field(default_factory=list)
    started: int = 0
    #: Same record `up` uses, so the MCP watch tick writes wall-clock and disown
    #: failures somewhere `ps` and a later `until` can read (P30 D6).
    wave: Wave = field(default_factory=Wave)
    #: PRD-36 D6/D16: what each tier means on this machine, named at launch, fixed for
    #: the life of the process.
    tiers: TierTable = field(default_factory=TierTable)
    #: PRD-37: the committed matrix, resolved through when a tier has no --tier flag.
    matrix: "matrix_mod.Matrix | None" = None
    #: GRPH-1003: this deployment's tier map as the server stated it at wave start, applied to
    #: `matrix` before the first resolve. Kept as read — including whether the server was
    #: reachable — so a wave's routing can be explained from the record rather than inferred
    #: from the wheel version.
    tier_map: TierMap = field(default_factory=TierMap)
    #: MCP servers the operator named at launch to share with every child (GRPH-816).
    #: Fixed for the life of the process, like the tier table: a grant that could change
    #: mid-wave would make "what could that child reach" unanswerable after the fact.
    shared: dict = field(default_factory=dict)
    #: PRD-37 D14: profile and policy read from the server (PR 2); None until then.
    profile: "matrix_mod.Profile | None" = None
    policy: "matrix_mod.Policy | None" = None
    #: PRD-37 D7: `fleet_status.measured` as the resolver reads it, taken at launch with the rest.
    measured: "matrix_mod.Measured" = field(default_factory=dict)
    #: PRD-41 D5: the same payload re-keyed on capability, with a layer per cell.
    cap_measured: "matrix_mod.CapMeasured" = field(default_factory=dict)
    #: GRPH-881: when this supervisor could not take the exclusive lock because another
    #: supervisor already holds it, this is the holder's record. `spawn` refuses with a
    #: tool error naming the holder; `ps`/`stop`/`orphans` observe the holder's children.
    #: NONE when the lock file was empty — which does NOT mean nobody holds it, and is the
    #: reason `attached` below is a fact of its own rather than a reading of this field.
    attached_holder: Holder | None = None
    #: GRPH-1011: this process was refused the lock, so it observes for its whole life.
    #: Set by `cli._serve_attached` and never inferred. It cannot be inferred: a gc sweep
    #: holds the flock for the length of its pass and deliberately writes no record (see
    #: `lock.sweep_hold`, whose docstring says why), so the `RepoLocked` that reaches
    #: `_serve_attached` carries holder=None — as does one caught in the microseconds
    #: before `hold` writes its own. Gating read-only on a PARSEABLE holder let an `mcp`
    #: started while any sweep held its repository serve as a FULL supervisor without
    #: holding the lock, for its whole life: spawning past --max-workers beside the real
    #: holder, and persisting children.json from a process nothing had admitted.
    #: Not `Child.attached`, which is per-child and says that one was adopted from a
    #: previous roster rather than spawned here.
    attached: bool = False
    #: Set when a write call takes the lock after this process attached read-only
    #: (GRPH-2728). `serve` releases that lock on the way out. Left false when
    #: `hold` owns the descriptor: releasing it here would close an fd the
    #: context manager still closes.
    releases_lock: bool = False
    #: GRPH-1012: the ref every child this process cuts, and the rule that named it —
    #: resolved ONCE, by `cli._serve_stdio` at startup or by the first `spawn` that finds it
    #: unset, and fixed for the life of the process like `tiers` and `shared`, so "what were
    #: those children built on?" stays answerable after the fact. The REF is not fixed with
    #: it: `spawn` fetches it again before every worktree it cuts, because this process outlives
    #: the fetch by hours. `None` means nobody has resolved one yet, which is NOT
    #: `WaveBase(ref="")` — that is a repository with no remote to cut from.
    base: "WaveBase | None" = None

    def __post_init__(self) -> None:
        # One partition object. `start_one` is given `fleet.partition`; `watch_tick`
        # reads `wave.partition`. Two copies would mean MCP never learned the presence
        # TTL that `await_registration` just fetched.
        self.wave.partition = self.partition

    def tick(self, *, debug: bool = False) -> None:
        """One pass of the same watch loop `up` runs. Tests call this; `serve` ticks it.

        In attach mode (GRPH-881) this is a no-op: we do not own these children and must
        neither watch them nor overwrite the holder's children.json. Gated on `attached`
        rather than on a holder record, which a sweep leaves empty (GRPH-1011).
        """
        if self.attached:
            return
        # GRPH-1056. A tick with nobody to watch is not supervisor work — that is
        # the forgotten `mcp` that held the lock for a day. A running child is.
        if self.lock is not None and any(child.running for child in self.children):
            self.lock.touch()
        watch_tick(self.wave, self.children, self.limits, self.client, debug=debug,
                   repo=self.repo)
        adopt_mod.persist(adopt_mod.children_path(self.repo), self.children)

    def find(self, agent_id: str | None, pid: int | None) -> Child | None:
        for child in self.children:
            if agent_id and child.agent_id == agent_id:
                return child
            if pid and child.pid == pid:
                return child
        return None


def _result(id_: Any, payload: dict) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "result": payload}


def _ok(id_: Any, value: dict) -> dict:
    return _result(id_, {
        "content": [{"type": "text", "text": json.dumps(value)}],
        "structuredContent": value,
    })


def _tool_error(id_: Any, message: str) -> dict:
    """A tool that failed. NOT a JSON-RPC error.

    The planner has to be able to tell "your adapter is broken" from "the supervisor is
    gone", and a transport-level failure says the second when it means the first.
    """
    return _result(id_, {
        "content": [{"type": "text", "text": message}],
        "structuredContent": {"error": {"message": message}},
        "isError": True,
    })


def _rpc_error(id_: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


#: Item states that mean the child DID the work, as against merely holding it. `review` counts:
#: a worker's job ends there, and the reviewer's claim is a separate agent's work.
DID_THE_WORK = frozenset({"review", "done"})


def _outcome(child: Child, statuses: dict[str, dict]) -> dict:
    """What this child's work came to, as against whether its process is alive (GRPH-812).

    `running: false, stopped_because: null` is what a child that signed off an item looks
    like, and it is also what a child that did nothing looks like. That identity actively
    misled an operator into reporting two children had done nothing when one had already
    signed off — the most expensive kind of wrong, because it is confidently specific.

    THREE ANSWERS, and collapsing them is the failure this replaces:

    * `did` — it held items and at least one reached review or done.
    * `nothing` — it held items and none moved, or it held none at all.
    * `unknown` — the ledger could not be asked. NOT `nothing`: a supervisor whose client may
      not read items would otherwise report every child as idle, which is the original bug
      with a new cause.
    """
    held = [i for i in (child.held_items or []) if i]
    if not held and isinstance(child.assigned, dict) and child.assigned.get("item"):
        held = [str(child.assigned["item"])]
    if not held:
        return {"verdict": "nothing", "items": [], "detail": "held no item"}
    if not statuses:
        return {"verdict": "unknown", "items": held,
                "detail": "this supervisor's client may not read items, so what became of "
                          "them is not known here"}
    rows = [{"id": i, "status": (statuses.get(i) or {}).get("status") or "unknown"}
            for i in held]
    moved = [r["id"] for r in rows if r["status"] in DID_THE_WORK]
    if moved:
        return {"verdict": "did", "items": rows,
                "detail": f"{', '.join(moved)} reached review or done"}
    return {"verdict": "nothing", "items": rows,
            "detail": "held " + ", ".join(r["id"] for r in rows) + ", none of them moved"}


def _describe(child: Child, statuses: dict[str, dict] | None = None) -> dict:
    """One child, including whether it is actually producing anything.

    `running` alone cannot answer the question a planner is really asking. A child
    thinking hard and a child wedged on a prompt nobody can answer both report
    `running: true`, and until GRPH-586 that was the whole of what this returned — while
    `spawn()` had already attached an output watcher to every child and nothing here
    ever read it.

    Sampling mutates the watcher: it records when output was last seen. If the watch
    tick and this both sample one child they split `new_bytes` between them, each
    seeing only the delta the other had not consumed. `silent_for` stays right either
    way, because it derives from the shared last-seen timestamp.
    """
    described = {
        "agent_id": child.agent_id,
        "pid": child.pid,
        "adapter": child.adapter,
        "branch": child.branch,
        "worktree": str(child.worktree),
        "running": child.running,
        "registration_latency": child.registration_latency,
        "stopped_because": child.stopped_because.value if child.stopped_because else None,
        "debug_log": str(child.debug_path) if child.debug_path else None,
        # GRPH-849: per-child wall-clock cap, when overridden at spawn.
        "wall_clock_cap": child.wall_clock_cap,
        # The question `running` cannot answer (GRPH-812).
        "outcome": _outcome(child, statuses or {}),
    }
    if child.output is not None:
        reading = child.output.sample(time.monotonic())
        described["output"] = reading.as_dict()
    return described


def _is_quiet(described: dict, quiet_after: float) -> bool:
    """Whether this child has produced nothing for longer than the supervisor allows
    before saying so.

    `NEVER_WROTE` is not a duration and must not be compared as one. It is treated as
    quiet once the child is older than the threshold — a child that has made no sound
    since it started is the worse case, not an exempt one.
    """
    reading = described.get("output")
    if not reading:
        return False
    silent = reading.get("silent_for")
    if silent == NEVER_WROTE:
        return float(reading.get("age") or 0.0) >= quiet_after
    try:
        return float(silent) >= quiet_after
    except (TypeError, ValueError):
        return False


def _brief_for(fleet: "Fleet", item_id: str | None) -> dict | None:
    """The item's brief, when spawn named it. Failures are silence: resolving without
    capabilities is the old path, not a crash. Mix counts ride here, next to spend,
    because fleet_status is read once at launch and a mix frozen there cannot rebalance."""
    if not item_id or fleet.client is None:
        return None
    # A read WITH the brief is never answered from the cross-tick cache (GRPH-2795,
    # `ItemCache.holds`): the item's `version` does not cover the mix this read is for.
    try:
        details = fleet.client.call("get_item_details", id=item_id, include_brief=True)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(details, dict):
        return None
    brief = details.get("brief")
    return brief if isinstance(brief, dict) else None


def _block_for(fleet: "Fleet", item_id: str | None) -> "block_mod.Block | None":
    """The block the named item is, or None (GRPH-2837). An item that cannot be read spawns as
    before; a block record that cannot be read raises, and the spawn is refused by name."""
    if not item_id or fleet.client is None:
        return None
    try:
        details = fleet.client.call("get_item_details", id=item_id)
    except Exception:  # noqa: BLE001
        return None
    details = details if isinstance(details, dict) else None
    return block_mod.with_bounce(block_mod.block_of(details), details)


def _runner_up(resolution: dict | None, matrix=None) -> str:
    """The vendor:model the resolver would have picked instead, in the same spelling a child
    declares. Empty when nothing was second — a flag resolution has no runner-up by
    construction, and saying "" is not the same as naming one."""
    row = (resolution or {}).get("runner_up") or None
    if not isinstance(row, dict):
        return ""
    vendor = matrix_mod.vendor_of(row.get("harness") or "", matrix)
    return f"{vendor}:{row.get('model') or ''}"


def _checked_tuning(adapter: str, tuning: "Tuning") -> "Tuning":
    """The tuning, once the adapter has agreed it can spawn with it (GRPH-813).

    Delegates to `adapters.checked_tuning`, which is where this moved when the CLI spawn path
    turned out never to have called it (GRPH-831). Kept as a name here because the MCP tool
    reads better for it, not as a second copy of the rule.
    """
    from .adapters import checked_tuning

    return checked_tuning(adapter, tuning)


#: Calls that write into the repository as THIS supervisor. Each one re-tries
#: the lock first (GRPH-2728). `ps`, `stop` and `orphans` are not in here: while
#: attached they are how a planner looks at and stops the holder's children
#: without becoming a second supervisor (GRPH-881). A new write joins this set;
#: a check pasted only onto `spawn` is how the frozen refusal comes back.
_WRITE_CALLS = frozenset({"spawn"})


def _readonly_refusal(fleet: Fleet, exc: RepoLocked) -> str:
    """Why this write cannot proceed, from the lock file as it reads NOW.

    `fleet.attached_holder` is who held the lock when this process started. That
    pid can have exited weeks ago while the file names someone else, or names
    them and the flock is free. The refusal never consults the snapshot
    (GRPH-2728). A dead pid with the flock still taken is not "nobody": say the
    pid is gone and name the command that shows who has the file open.
    """
    h = exc.holder
    path = exc.path
    if h is None:
        # holder=None is NOT "nobody holds it": the lock file was empty, which is what a
        # gc sweep leaves behind for the seconds its pass takes, and what a supervisor
        # leaves before `hold` writes its record (GRPH-1011). Saying "free" would invite
        # the planner to retry into the same refusal, and saying "nobody" would invite
        # it to delete a live lock — the two readings `RepoLocked` refuses for the same
        # reason.
        who = "a process that has not written its record (possibly a gc sweep)"
        liveness = ""
        repo = fleet.repo
    else:
        who = describe_holder(h)
        repo = h.repo
        # pid <= 0 is not a process. `kill(0, 0)` signals our own group and would
        # report that pid as alive.
        alive = h.pid > 0 and pid_is_alive(h.pid)
        if alive:
            liveness = f" pid {h.pid} is alive."
        else:
            liveness = (
                f" pid {h.pid} is not alive, but the lock is still held. "
                f"Check who has it open: {who_holds_file_check(path)}."
            )
    return (
        f"this supervisor is attached read-only: {repo} is held by {who}.{liveness} "
        f"spawn refuses while another supervisor holds the lock "
        f"(PRD-22 D-h). Lock: {path}"
    )


def _claim_for_write(fleet: Fleet) -> None:
    """Take the repository lock if this process only attached read-only.

    A free flock is taken and the call proceeds as the supervisor. A held one
    raises ValueError from the current lock file, not from the attach-time
    snapshot. A process that already holds the lock (`attached` false) is left
    alone — asking again would refuse our own descriptor.
    """
    if not fleet.attached:
        return
    try:
        acquired = acquire(fleet.repo)
    except RepoLocked as exc:
        raise ValueError(_readonly_refusal(fleet, exc)) from None
    fleet.lock = acquired
    fleet.attached = False
    fleet.attached_holder = None
    fleet.releases_lock = True


def call_tool(fleet: Fleet, name: str, args: dict) -> dict:
    """Dispatch one tool. Raises nothing the caller has to translate — failures return
    a message, and `handle` wraps them in `isError`."""
    if name in _WRITE_CALLS:
        _claim_for_write(fleet)
    if name == "spawn":
        adapter = args.get("adapter") or ""
        model = args.get("model") or ""
        tier = args.get("tier") or ""
        code = args.get("enrolment_code") or ""
        if not code:
            raise ValueError("spawn needs `enrolment_code`")
        via_tier = bool(tier) and not adapter
        resolution: dict | None = None
        #: GRPH-2338: the effort the resolved cell names; an explicit `effort` argument wins.
        cell_effort = ""
        if via_tier:
            # PRD-36 D6: an explicit --tier flag is the resolution, and the reply says
            # `source: flag`. Without one, PRD-37 resolves through the matrix, policy,
            # profile and what this machine has installed — and explains itself (D8).
            if tier in fleet.tiers.lanes:
                lane = fleet.tiers.resolve(tier)
                adapter, model = lane.adapter, (model or lane.model)
                cell_effort = lane.effort
                resolution = {"source": "flag", "tier": tier, "adapter": adapter, "model": model,
                              **({"effort": lane.effort} if lane.effort else {})}
            else:
                mat = fleet.matrix or matrix_mod.load()
                brief = _brief_for(fleet, args.get("item"))
                res = mat.resolve(tier=tier,
                                  lane=args.get("lane") or "any", profile=fleet.profile,
                                  policy=fleet.policy, installed=matrix_mod.installed_checker(),
                                  measured=fleet.measured,
                                  capabilities=(brief or {}).get("capabilities"),
                                  cap_measured=fleet.cap_measured,
                                  spend=(brief or {}).get("spend"),
                                  mix=(brief or {}).get("mix"))
                if res.winner is None:
                    raise ValueError(f"no harness resolves for tier {tier!r}: {res.refused}. "
                                     + json.dumps(res.explain()["dropped"]))
                adapter, model = res.winner.harness, (model or res.winner.model)
                cell_effort = res.winner.effort
                resolution = res.explain()
        if not adapter:
            raise ValueError("spawn needs `adapter` or a mapped `tier`")

        live = sum(1 for child in fleet.children if child.running)
        if live >= fleet.limits.max_workers:
            raise ValueError(
                f"already {live} live worker(s); max_workers is {fleet.limits.max_workers}. "
                "stop one, or wait for one to exit"
            )

        block = _block_for(fleet, args.get("item"))
        if block is not None and tier and block_mod.parent_tier(tier) != tier:
            raise ValueError(f"{args['item']} is a block of {len(block.pieces)} pieces; its "
                             f"parent runs at tier frontier or above, not {tier!r}")

        wave = args.get("wave") or "wave"
        tree = None
        slot = str(fleet.started + 1)
        item = str(args.get("item") or "").strip()
        statuses = item_status(fleet.client)
        resumes = list(wt_mod.choose_resume(wt_mod.orphans(fleet.repo), statuses))
        # GRPH-2905. A bounced item resumes its recorded branch merged with the fetched
        # base, as `supervisor._start` does. A "start over" bounce is a fresh cut.
        row = statuses.get(item) if item else None
        bounced = ""
        merge_ref = ""
        resume_note = ""
        restart = "start over" in str((row or {}).get("bounce_reason") or "").lower()
        if row and not restart:
            if fleet.base is None:
                fleet.base = resolve_wave_base(fleet.repo, fleet.client)
            merge_ref = fleet.base.ref or "HEAD"
            fetched = True
            if fleet.base.ref:
                fetched = wt_mod.refresh_ref(
                    fleet.repo, wt_mod.remote_for(fleet.repo), fleet.base.ref)
            bounced = wt_mod.bounce_branch_of(row)
            if not bounced:
                # GRPH-3329. Same contract as `supervisor._start`: a fetch that
                # failed is not "no prior work", and this spawn must not cut from
                # the base over a branch the remote may still hold.
                try:
                    bounced = wt_mod.prior_resume(
                        fleet.repo, row, merge_ref, item).branch
                except wt_mod.ResumeFailed as exc:
                    recorded = str(row.get("branch") or "").strip()
                    raise ValueError(
                        f"{item} has branch {recorded}, which could not be "
                        f"resumed: {exc}") from exc
        if bounced:
            # GRPH-3283. The same `<wave>-<slot>-bounce` the drain uses. A
            # directory that is already there belongs to another resume; the
            # next free name is used and that directory is left alone.
            bounce_slot = wt_mod.resume_slot(bounced) or slot
            try:
                tree = wt_mod.resume_bounced_apart(
                    fleet.repo, fleet.workspace, wave, bounce_slot, bounced,
                    base=merge_ref)
                slot = bounce_slot
                fleet.wave.resumed.append(bounced)
                resume_note = (
                    f"resumed {bounced} at its bounced head; {merge_ref} was not merged in, "
                    f"it conflicts in {', '.join(tree.behind_conflicts)}"
                    if tree.behind_conflicts else
                    f"resumed {bounced} with {merge_ref} merged in")
                if not fetched:
                    resume_note += (f" — THE FETCH FAILED for this spawn, so {merge_ref} is as "
                                    "of the last successful fetch, not as of now")
            except wt_mod.ResumeFailed as exc:
                # Never fall through to a cut from the base: that rebuilds reviewed work.
                raise ValueError(
                    f"{item} is bounced with branch {bounced}, which could not be "
                    f"resumed: {exc}") from exc
        # Bound spawn resumes only the salvage that names its item. An unbound spawn
        # still takes the next eligible one (P30 D9). The nearest other salvage is how
        # one child's work was started under a different item (GRPH-1053).
        # A "start over" bounce rejects the salvage of that attempt too.
        orphan = (wt_mod.take_resume(resumes, item or None)
                  if tree is None and not restart else None)
        if orphan is not None:
            # A `--late` divert's last segment is `late` or a sha, so two items
            # in one wave shared `<wave>-late-resume` (GRPH-2736). The slot is
            # the branch the divert was cut from, including a divert of a divert
            # and an 8–40 hex `--late-<sha>` (worktree.resume_slot, GRPH-2735).
            slot = wt_mod.resume_slot(orphan.branch) or slot
            try:
                tree = wt_mod.resume(
                    fleet.repo, fleet.workspace / f"{wave}-{slot}-resume", orphan,
                )
                fleet.wave.resumed.append(orphan.branch)
            except wt_mod.ResumeFailed:
                tree = None
        resumed = tree is not None
        if tree is None and fleet.base is None:
            # GRPH-1012. Resolved here when startup did not — a Fleet that never went
            # through `cli._serve_stdio`, or a startup whose base the remote refused. The
            # point is that no worktree is cut before this has run: `spawn` used to call
            # `_tree_for` with no base at all, so every child inherited whatever branch this
            # checkout was standing on.
            fleet.base = resolve_wave_base(fleet.repo, fleet.client)
        base_note = fleet.base.note if fleet.base is not None else ""
        if tree is None and fleet.base is not None and fleet.base.ref:
            # GRPH-1012, second pass. What `fleet.base` caches is WHICH RULE named the ref —
            # a fact about this process, fixed for its life like `tiers` and `shared`. How
            # fresh that ref is, is a fact about now: `gbfleet mcp` lives for hours (seven
            # processes were measured on one repository), so a child spawned hours in and cut
            # from the startup fetch is built on a trunk that has since moved, and its diff
            # is against a world that no longer exists. Hence one fetch per spawn, and a
            # fetch that FAILED says so on THIS child's reply — the resolve-time note cannot,
            # because it was true when it was written.
            if not wt_mod.refresh_ref(fleet.repo, wt_mod.remote_for(fleet.repo),
                                      fleet.base.ref):
                base_note = (
                    f"{fleet.base.note} — THE FETCH FAILED for this spawn, so this child "
                    f"is cut from {fleet.base.ref} as of the last successful fetch, not as "
                    "of now"
                )
        while tree is None:
            fleet.started += 1
            if fleet.started > 1000:
                raise ValueError("no free gb/ slot under 1000")
            slot = str(fleet.started)
            try:
                tree = _tree_for(fleet.repo, fleet.workspace, wave, slot, base=fleet.base.ref,
                                 host=saved_host_id())
            except wt_mod.BranchExists as exc:
                if isinstance(exc, wt_mod.RemoteBranchTaken):
                    fleet.wave.remote_taken.append(str(exc))
                continue
        effort = args.get("effort") or cell_effort
        declare = matrix_mod.declaration(adapter, model or "", tier if via_tier else None,
                                         fleet.matrix, effort=effort)
        seat = Seat(shared=dict(fleet.shared or {}),
                    code=code, server_url=fleet.client.base_url, api_key=fleet.client.api_key,
                    item=(args.get("item") or None), declare=declare, block=block,
                    # GRPH-2838. The `--tier` lanes only: a spawn by hand resolves no
                    # other tier than the one it was asked for.
                    lanes=pieces_mod.lanes_for(fleet.tiers) if block is not None else ())
        # PRD-38 D3, the launch post: what this supervisor resolved, sent BEFORE the child
        # starts and keyed by the seat, because no delegation is linked yet. Fire-and-forget
        # inside the client — a measurement that could fail a spawn would be a bad bargain,
        # and a post that never lands leaves `sampled` as `unknown` rather than as a guess.
        fleet.client.post_attempt(
            enrolment_code=code, adapter=adapter,
            winner=f"{declare.get('vendor', '')}:{declare.get('model', '')}",
            runner_up=_runner_up(resolution, fleet.matrix),
            source=("explicit" if not via_tier else (resolution or {}).get("source") or "matrix"),
            # PRD-38 D7: the whole explanation, not just its verdict. A recommendation's replay
            # re-ranks THIS resolution under a proposed change, and it can only do that if the
            # scores and statuses that produced it were written down at the time.
            #
            # An EXPLICIT spawn resolved nothing, so there is no explanation to send — and
            # sending nothing left the server unable to learn that harness's matrix status at
            # all, so R1 could never promote a row that is only ever named outright (GRPH-772).
            # What goes instead is the matrix's own view of the row that ran, marked `explicit`
            # so it is never mistaken for a choice the resolver made.
            resolution=(resolution if via_tier else matrix_mod.explicit_resolution(
                adapter, model or "",
                lane=args.get("lane") or "any", tier=tier, matrix=fleet.matrix)),
        )

        started: list[Child] = []

        def remember(child: Child) -> None:
            started.append(child)
            fleet.children.append(child)
            adopt_mod.persist(adopt_mod.children_path(fleet.repo), fleet.children)

        try:
            child = start_one(
                tree, seat,
                fleet.launch_for(
                    adapter,
                    model,
                    _checked_tuning(adapter, Tuning(
                        fallback_model=args.get("fallback_model") or "",
                        effort=effort,
                        turns=str(args.get("turns") or ""),
                        window=str(args.get("window") or ""),
                    )),
                ),
                fleet.client, fleet.limits,
                fleet.partition, workspace=fleet.workspace, wave_name=wave,
                slot=slot, on_spawned=remember,
                debug_file=(
                    fleet.workspace / "logs" / f"{wave}-{slot}" / "debug.log"
                    if args.get("debug")
                    else None
                ),
            )
        except ToolFailed as exc:
            # GRPH-1669. The roster read in the registration wait answered with a tool error.
            # `start_one` has stopped the child; reap it now — salvage, push — rather than
            # leave it to a watch tick that is failing on the same read. The caller gets a
            # tool error and this server keeps serving.
            _reap_exited(fleet.wave, started, fleet.client,
                         base_branch=fleet.base.ref if fleet.base is not None else "")
            adopt_mod.persist(adopt_mod.children_path(fleet.repo), fleet.children)
            raise ValueError(
                f"spawn stopped: the roster read failed ({exc}); the child it started "
                "was stopped and reaped") from exc
        # What this child was launched with, so the exit report can say whether it stopped AT
        # its budget or finished early — the same turn count read two ways otherwise. Only
        # this path knows it: `up` builds its Tuning elsewhere and leaves the field null,
        # which the page renders as "not reported" rather than as no budget.
        try:
            child.turn_budget = int(args["turns"]) if args.get("turns") else None
        except (TypeError, ValueError):
            child.turn_budget = None
        # GRPH-849: per-child wall-clock cap. When set, overrides the process default so
        # frontier/effort-8 spawns can request more time without changing the global cap.
        cwc = args.get("child_wall_clock")
        if cwc is not None:
            try:
                child.wall_clock_cap = float(cwc)
            except (TypeError, ValueError):
                child.wall_clock_cap = None
        adopt_mod.persist(adopt_mod.children_path(fleet.repo), fleet.children)
        described = _describe(child)
        # PRD-36 D6/D15: name what ran and what the seat handed the child. `assigned` is
        # None when the seat was unbound; `tier` is None when adapter/model were explicit.
        described["model"] = model
        described["tier"] = tier if via_tier else None
        described["assigned"] = child.assigned
        described["resolution"] = resolution
        # GRPH-1012: what this child was built on, and which of the three rules named it.
        # The planner is the party who has to explain a wave that built on the wrong trunk,
        # so the answer travels with the child rather than staying in a startup stderr line
        # nobody captured. `resume` is its own source and not an omitted key: a child that
        # inherited an orphaned branch keeps THAT branch's base, and a reply with no `base`
        # in it would read as "cut from the resolved one". Gated on `resumed` rather than on
        # `fleet.base is None`, because a process started through `cli._serve_stdio` holds a
        # base and still did not cut this child from it — reporting the cached rule there
        # would pair `ref: origin/main` with a commit from somewhere else and read as normal.
        described["base"] = (
            {"ref": fleet.base.ref or "the checkout HEAD", "commit": tree.base,
             "source": fleet.base.source, "note": base_note}
            if fleet.base is not None and not resumed else
            {"ref": "resumed branch", "commit": tree.base, "source": "resume",
             "note": resume_note or f"resumed {tree.branch}, so it keeps the base that branch was cut "
                     "from; this child was not cut from the ref this process resolves"}
        )
        # Said once, at spawn, for the same reason the wave summary says it: an operator
        # who asked for debug and gets a quiet log from an adapter that has no debug flag
        # would reasonably conclude the child is fine.
        if args.get("debug") and child.debug_path is None:
            described["debug_unavailable"] = (
                f"{child.adapter} has no debug flag; output sampling only"
            )
        # S5 (GRPH-758): role is deprecated. If the caller passed it, say so in the reply.
        if args.get("role"):
            described["role_deprecated"] = (
                "`role` is deprecated and was ignored (S5/GRPH-758); "
                "the matrix key is now harness × model × lane × tier"
            )
        return described

    if name == "stop":
        child = fleet.find(args.get("agent_id"), args.get("pid"))
        if child is None:
            # Not an error. `stop` is idempotent because D-d gives revocation two paths
            # to it — the planner noticing, and the supervisor's backstop poll — and two
            # paths to the same transition is fine only if the second is harmless.
            return {"stopped": False, "reason": "no such child, or already forgotten"}
        reason = Reason(args.get("reason") or Reason.ASKED.value)
        result = stop(child, reason)
        return {"stopped": True, "escalated": result.escalated, "exit_code": result.exit_code,
                "child": _describe(child)}

    if name == "ps":
        # ONE ledger read for the whole roster, not one per child: `ps` is what a planner
        # polls, and a call that scaled with the fleet would be paid on every poll. An
        # unreadable ledger is `{}`, which `_outcome` reports as `unknown` rather than as
        # a fleet that did nothing.
        statuses = item_status(fleet.client) if fleet.client else {}
        children = [_describe(c, statuses) for c in fleet.children]
        # Counted here rather than left to the caller. A planner that has to compare
        # `silent_for` against a threshold per child in order to notice a stuck worker
        # is a planner that will not — and the number it would need, `quiet_after`, is
        # the supervisor's, not something the planner should be guessing at.
        quiet = [
            c["agent_id"] or f"{c['adapter']}:{c['pid']}"
            for c in children
            if c["running"] and _is_quiet(c, fleet.limits.quiet_after)
        ]
        return {
            "children": children,
            "running": sum(1 for c in fleet.children if c.running),
            "quiet": quiet,
            "quiet_after": fleet.limits.quiet_after,
        }

    if name == "orphans":
        found = wt_mod.orphans(fleet.repo)
        return {"orphans": [
            {"branch": o.branch, "commit": o.commit, "subject": o.subject,
             "salvaged": o.salvaged, "item_keys": list(o.item_keys)}
            for o in found
        ]}

    raise LookupError(name)


def handle(fleet: Fleet, message: dict) -> dict | None:
    """One JSON-RPC message in, one response out. None means "no reply" (a notification)."""
    id_ = message.get("id")
    method = message.get("method")

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return _result(id_, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": _version()},
        })
    if method == "tools/list":
        return _result(id_, {"tools": TOOLS})
    if method != "tools/call":
        return _rpc_error(id_, METHOD_NOT_FOUND, f"unknown method {method!r}")

    # GRPH-1056. A tool call is the planner using this supervisor. `tools/list`
    # and `initialize` are not: a client polls those on a session nobody is
    # driving, and counting them would make a forgotten `mcp` look busy forever.
    if fleet.lock is not None:
        fleet.lock.touch()

    params = message.get("params") or {}
    name = params.get("name")
    try:
        return _ok(id_, call_tool(fleet, name, params.get("arguments") or {}))
    except LookupError:
        return _rpc_error(id_, METHOD_NOT_FOUND, f"no such tool {name!r}")
    except (LaunchFailed, AdapterError, wt_mod.BranchExists, wt_mod.GitError, ValueError,
            ToolFailed) as exc:
        # Everything a tool can legitimately fail with, reported as a tool result. The
        # adapter name and the child's stderr are already in these messages (D-a).
        return _tool_error(id_, str(exc))


def _version() -> str:
    from . import __version__

    return __version__


def serve(fleet: Fleet, stdin: TextIO | None = None, stdout: TextIO | None = None,
          *, poll: float = 1.0) -> None:
    """Read JSON-RPC lines, write JSON-RPC lines. That is the whole transport.

    A daemon ticks `watch_tick` while stdin is open (P30 D6). `spawn` used to return
    and leave wall-clock, disowned-after and reap only in `up`'s `_wait_out`, so a
    hung child on this surface ran until a human called `stop`.
    """
    source = stdin or sys.stdin
    sink = stdout or sys.stdout
    halt = threading.Event()

    def _ticks() -> None:
        # First pass immediately, then on `poll`. `wait` rather than sleep so close
        # of stdin does not spend a full interval being tidy.
        while not halt.is_set():
            try:
                fleet.tick()
            except Exception as exc:  # noqa: BLE001 — the watcher must outlive one bad tick
                # GRPH-1669. A tool error from `fleet_status` used to end this thread, and
                # with it the wall clock, the reap and the push for every child. Logged,
                # and the next tick retries.
                observe.emit("watch_retry", detail=str(exc))
                print(f"gbfleet mcp: watch tick failed, retrying: {exc}", file=sys.stderr)
            halt.wait(poll)

    watcher = threading.Thread(target=_ticks, name="gbfleet-watch", daemon=True)
    watcher.start()
    try:
        for line in source:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                _write(sink, _rpc_error(None, PARSE_ERROR, "request is not valid JSON"))
                continue
            if not isinstance(message, dict):
                _write(sink, _rpc_error(None, INVALID_REQUEST, "request must be a JSON object"))
                continue

            reply = handle(fleet, message)
            if reply is not None:
                _write(sink, reply)
    finally:
        halt.set()
        watcher.join(timeout=5.0)
        # ONE last pass, after the ticker has stopped and before this process goes.
        #
        # A child that exits between the final tick and shutdown was, until this, left with
        # its worktree intact, its work uncommitted, its branch unpushed and its item sitting
        # in review pointing at nothing. `up` has always ended with `_reap_all`; this surface
        # ended by simply stopping. Measured on the deployed instance: a supervisor closed
        # about twenty seconds after its child was stopped, and the work never reached the
        # branch the item named.
        #
        # Deliberately AFTER `halt`, so it cannot race the ticker into reaping the same child
        # twice, and it reaps only what has already exited — `watch_tick` skips a running
        # child, because removing the worktree it is still writing would destroy the work
        # this exists to save.
        try:
            fleet.tick()
        except Exception as exc:  # noqa: BLE001 — shutdown must not fail on the way out
            fleet.wave.failures.append(f"final reap on shutdown failed: {exc}")
        # A write that took the lock after a read-only attach owns the descriptor
        # (GRPH-2728). Releasing here is the clean shutdown `hold` does for a
        # process that had the lock from the start. The final tick above still
        # ran while we held it.
        if fleet.releases_lock and fleet.lock is not None:
            release(fleet.lock)
            fleet.releases_lock = False


def _write(sink: TextIO, message: dict) -> None:
    sink.write(json.dumps(message) + "\n")
    sink.flush()


# ---- GRPH-2688: the harness entry resolves its project from the directory -------------------
#
# Grok and Codex keep ONE global `mcp_servers` table, so an entry naming `--repo X --project P`
# makes every session, in every repository, talk to P. The entry instead names neither, and
# `gbfleet mcp` works out both from the directory the harness started it in: the repository is
# the checkout around cwd, the project is the one whose repository that checkout is. The rule
# is `gban setup`'s (`cli/src/gban/setup.py: resolve_project`) — remote first, then the
# directory name, refuse rather than guess — copied because a separate distribution cannot
# import it, the same way `normalize_remote` is already copied there from the backend.

#: The reads resolution makes, on a client of its own. Deliberately NOT added to the serving
#: client's set: the supervisor's authority (PRD-22 §4) stays what it was, and these two reads
#: happen once, before anything is served.
RESOLVE_READS: frozenset[str] = frozenset({"list_projects", "get_context"})


class Unresolved(RuntimeError):
    """This directory is no readable project's repository, or is several. Never guessed."""


def slug(text: str) -> str:
    """`Super Arc`, `super-arc` and `SUPER_ARC` are one name. Same rule as `gban`'s."""
    out = [c.lower() if c.isalnum() else "-" for c in (text or "")]
    return "-".join(part for part in "".join(out).split("-") if part)


def normalize_remote(raw: str, *, accept_key: bool = False) -> str:
    """Normalize a remote like the backend and gban. A stored key can itself end in .git."""
    value = (raw or "").strip()
    m = re.match(r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d*)?|(?:[^@/]*@)?([^/:]+):?)/?(.+)$",
                 value, re.IGNORECASE)
    if not m or any(ch.isspace() for ch in value):
        return ""
    host = m.group(1) or m.group(2)
    path = m.group(3).strip("/")
    # One trailing ".git", any case — the same rule as normalize_repo_url. A case-sensitive
    # check runs before lowercasing, so ".GIT" would stay.
    is_key = accept_key and value == f"{host}/{path}".lower()
    if not is_key and path.lower().endswith(".git"):
        path = path[:-4]
    return f"{host}/{path}".lower() if "/" in path else ""


def git_remotes(here: Path) -> list[str]:
    """Keys to match against project repositories, `origin` first, as in gban.setup.
    Older projects stripped only lowercase .git before lowercasing the remote. Include
    that old key too so a conflict reaches the existing multiple-project refusal."""
    try:
        listed = subprocess.run(["git", "-C", str(here), "remote"], capture_output=True,
                                text=True, timeout=10)
        if listed.returncode != 0:
            return []
        out: list[str] = []
        for name in sorted(listed.stdout.split(), key=lambda n: n != "origin"):
            got = subprocess.run(["git", "-C", str(here), "remote", "get-url", name],
                                 capture_output=True, text=True, timeout=10)
            raw = got.stdout.strip().rstrip("/") if got.returncode == 0 else ""
            norm = normalize_remote(raw)
            if not norm:
                continue
            if norm not in out:
                out.append(norm)
            if raw.lower().endswith(".git") and not raw.endswith(".git"):
                legacy = norm + ".git"
                if legacy not in out:
                    out.append(legacy)
        return out
    except (OSError, subprocess.SubprocessError):
        return []


def resolve_project(client, root: Path) -> tuple[str, str]:
    """`(project_id, how)` for the checkout at `root`, or `Unresolved`.

    Remote first — a directory can be renamed, a remote names the repository — then the
    checkout's directory name against each readable project's id and name. Several matches
    refuse as firmly as none: serving the wrong project's fleet is the failure this exists
    to prevent, and `--project` costs a person nothing next to it.

    A project whose repository could not be read refuses too. The remote match is only an
    answer when every project was asked: the one that did not answer may be the one whose
    repository this is, and falling through to the directory name would then serve some
    other project that merely shares the checkout's name. The same holds beside one match —
    the silent project could be the second, which is a refusal when it answers. So the
    result never depends on which lookups happened to fail.
    """
    listed = client.call("list_projects")
    rows = listed.get("results") if isinstance(listed, dict) else None
    projects = [p for p in (rows or []) if isinstance(p, dict) and p.get("id")]
    remotes = git_remotes(root)
    if remotes:
        by_remote: list[tuple[str, str]] = []
        silent: list[tuple[str, str]] = []
        for p in projects:
            pid = str(p["id"])
            try:
                ctx = client.call("get_context", project_id=pid)
            except (ToolFailed, ProtocolError) as exc:
                # The server answered, but not for this project. Remembered, not skipped:
                # see the docstring. An unreachable server is not caught here — that is a
                # verdict on the whole resolution and the caller refuses on it.
                silent.append((pid, str(exc)))
            else:
                url = normalize_remote(str((ctx or {}).get("repo_url") or ""), accept_key=True)
                if url and url in remotes:
                    by_remote.append((pid, url))
        if silent and len(by_remote) < 2:
            matched = (f"; {by_remote[0][0]} matched, and a second match would be a refusal"
                       if by_remote else "")
            raise Unresolved(
                f"unable to resolve a project for {root}: the repository of "
                f"{', '.join(sorted(pid for pid, _ in silent))} could not be read "
                f"({silent[0][1]}), so this checkout's remote ({', '.join(remotes)}) was not "
                f"compared against every project you can read{matched}. None was chosen — "
                f"try again, or name one with --project")
        if len(by_remote) == 1:
            pid, url = by_remote[0]
            return pid, f"matched the git remote {url!r}"
        if len(by_remote) > 1:
            raise Unresolved(
                f"this checkout's remote matches several projects "
                f"({', '.join(sorted(pid for pid, _ in by_remote))}), so none was chosen — "
                f"name one with --project")
    name = slug(root.name)
    hits = sorted(str(p["id"]) for p in projects
                  if name in {slug(str(p.get(k) or "")) for k in ("id", "name")} - {""})
    if len(hits) == 1:
        return hits[0], f"matched the directory name {root.name!r}"
    if len(hits) > 1:
        raise Unresolved(f"{root.name!r} matches several projects ({', '.join(hits)}), so "
                         f"none was chosen — name one with --project")
    known = ", ".join(sorted(str(p["id"]) for p in projects)) or "none"
    raise Unresolved(
        f"unable to resolve a project for {root}: no readable project has this checkout's "
        f"remote ({', '.join(remotes) or 'none'}) or is named {name!r} (you can read: "
        f"{known}). Name one with --project")
