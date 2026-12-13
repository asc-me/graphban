"""`gbfleet until` — planner-mode loop, not a thicker supervisor (P30 D1).

Same binary, in-process: `start_one` / the watch loop / reap as Python calls, not MCP
and not a socket. Two Graphban clients share one key and split by allowlist. The
supervisor client stays `{fleet_status, propose_allocation}`. Minting lives on the
planner client. Mixing those into `ALLOWED_TOOLS` is the widening G5 forbids.

Idle is not "the last child exited." Idle is: no ready non-colliding work, no unsigned
`review`, and no live worker still holding a lease. A running child that holds nothing
is not that lease. Typed human waits (D11) are not ready work; a wave that has only
those left is `idle-with-waits`. A wave that exits 0 with leftover `review` is a failed
run (`review-unsigned`).

A `--prd` whose server can say the PRD is closed, or that it has no open items, exits
on that probe. It does not re-walk done items, re-say merges already verified, or
rewrite a dependency hold. A service drain of a closed PRD, or of one that stays empty
for several cycles, unloads its own unit so the machine supervisor stops starting it.
"""

from __future__ import annotations

import os
import re
import subprocess

import fnmatch
import json
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import adopt as adopt_mod
from . import deps
from . import drain_outcome as outcome_mod
from . import worktree as wt_mod
from . import observe
from . import waits as wait_mod
from . import watchdog as watchdog_mod
from .client import ALLOWED_TOOLS, Graphban, NotPermitted, OBSERVATION_PROBE, ObservationRefused, ServerUnreachable, ToolFailed
from .lock import hold
from .state import repo_key, repo_root, state_root
from .seat import Seat
from .tiers import TierTable
from . import matrix as matrix_mod
from .spawn import Child, Reason, build_holdings, stop
from . import heartbeat as heartbeat_mod
from .heartbeat import lapsed_under_live
from . import spend as spend_mod
from . import touchpoints as tp_mod
from .spawn import LaunchFailed, VendorLimit
from . import entitlements as ent_mod
from .adapters import AdapterError
from .headroom import Headroom
from . import headroom as headroom_mod
from . import scheduler as sched
from . import watcher as watcher_mod
from .supervisor import (
    _declared_into, unreaped as unreaped_of,
    DEFAULT_MAX_WORKERS, LaunchFactory, Limits, Merger, ResumeBlocked, Wave, WaveBase,
    _reap_all, _rooted, _report_exits, _start, item_status, publish_salvaged,
    reap_stragglers, record_server_error, resolve_wave_base, seats_refusal, seats_unrecordable,
    server_failed, watch_tick,
)

#: Planner-held tools. `register_agent` is how this process gets an `agent_id` to mint
#: against (two terminals on one key are two agents). `search_items` is how idle sees
#: `review` and typed waits — a read, not a supervisor write. Neither belongs in
#: `ALLOWED_TOOLS`.
PLANNER_TOOLS: frozenset[str] = frozenset({
    "propose_allocation",
    "collision_clusters",
    "mint_enrolment",
    "retire_wave",
    "fleet_status",
    "register_agent",
    # PRD-62 S1↔S3 (GRPH-1258). The wave's own ledger events for the entitlements it declared
    # at `register_agent`; the server refuses a reporter that did not declare the id.
    "report_entitlement_event",
    # PRD-62 S4 (GRPH-1479). Headroom and stated reset for choosing the next local record.
    "list_entitlements",
    # PRD-62 S5 (GRPH-1480): wave-end counts for the org utilization rollup.
    "report_utilization",
    "search_items",
    # GRPH-1012: the base this wave cuts children from. Step 2 of the three is the
    # project's MEASURED `gitops.base_branch`, and `get_context` is the only way to ask
    # for it — a read, exactly like `search_items` above. It stays OFF `ALLOWED_TOOLS`:
    # the supervisor's own two reads still decide how many children of an already
    # authorised kind to run, and nothing else.
    "get_context",
    # PRD-35 D12: the delegation is written BEFORE the seat is minted, for the seed of the
    # next free cluster; `get_item_details` is where the brief (lane/tier suggestion) lives.
    "get_item_details",
    "delegate",
    # GRPH-846, and a repair on the way in. `related_work` is what the GRPH-798 dependency
    # check reads — and it was never in this set, so the check raised `NotPermitted` before
    # any request left the process, `deps.check` swallowed it, and the hold this loop
    # documents had never once fired. `update_item` is the receipt: the PR the supervisor
    # proposes (GRPH-804) and the merge it finishes are recorded on the item, and both
    # writes failed the same way. The planner has the standing (`record.py`: "`until`
    # (planner) after a reap"); the server bounds what an `update_item` may write by role,
    # not this set. The supervisor's own `ALLOWED_TOOLS` stays two.
    "related_work",
    "update_item",
    # GRPH-850: when a child dies (wall_clock / reap / stop), the planner releases its
    # held items so `choose_resume` can pick up the salvage branch. Without this, the row
    # stays `in_progress` / `claimed_by=<dead agent>` until the agent goes offline and
    # `fleet_status` calls `requeue_offline_items` — but by then a fresh spawn has already
    # cut from main and lost the work. The planner has the standing (it minted the seat);
    # the server bounds what `release_item` may do by role, not this set.
    "release_item",
    # GRPH-1472: a red review is returned to its author ONCE with `bounce`. A later red head
    # is reopened to `next` with the blocker cleared (GRPH-1471), not parked `blocked`.
    # The planner may bounce, never `sign_off` (the server's TOOL_ROLES decides).
    "bounce",
    # GRPH-1190: `--prd` is resolved ONCE to the PRD's canonical key. A read, like the rest.
    "get_prd",
    # GRPH-1273: `review.staff_every_row`, read at the start of each cycle. A read.
    "get_rule_toggles",
    # GRPH-2395: `--prd` / `--line` create or reuse their one-scope drain record. The server
    # gates it to planners and bounds a PRD-limited key to its own PRD.
    "add_to_drain",
    # GRPH-2399: a `--drain` run takes a finished PRD scope out of its own record, the way a
    # single-PRD service unloads its unit. Planner-gated on the server, like `add_to_drain`.
    "remove_from_drain",
})

#: The library rule that widens review staffing past `--prd` (GRPH-1273). Level `checked`:
#: the server refuses nothing here, this loop is the only thing that honours it.
STAFF_EVERY_ROW = "review.staff_every_row"

EMPTY_TICKS = 3
#: Statuses that still have work a restart might pick up (GRPH-1645). `done` is
#: not one of them: counting it is the scan an idle drain must not do.
_OPEN_STATUSES = ("backlog", "next", "in_progress", "review", "blocked")
MINT_TRIES = 3
MINT_BUDGET_S = 30.0
#: S6 (PRD-39 D-i): consecutive spawns that exited against unheld review rows before
#: until stops trying. Re-keyed off the fact it measures (a child exited and the
#: review rows are still unheld) rather than off a role that no longer exists.
REVIEWER_FAILS = 3
#: GRPH-2426. After a reviewer exits holding nothing, the next reviewer waits this long,
#: doubled for each further failure in the run (capped below). Respawning at the poll
#: interval is how one unreleasable row was handed to three reviewers a pass for hours.
REVIEW_RETRY_BACKOFF_S = 30.0
REVIEW_RETRY_BACKOFF_MAX_S = 300.0
#: GRPH-2426. A pass that spawned children and none of them ever claimed anything delays
#: the next pass's start: this long after the first such pass, doubled for each one in a
#: row, capped. A pass where any child claims anything resets the count.
FRUITLESS_BACKOFF_S = 60.0
FRUITLESS_BACKOFF_MAX_S = 600.0
#: GRPH-1401 bounce. Seconds a registered child that has never held anything still
#: counts as busy. Registration is not a claim: a reviewer spends several LLM turns on
#: search_items and claim_review before the roster shows its claim, and `empty_ticks`
#: polls of one second would stop it first. A constant, not a setting. A child empty
#: for longer than this (the GRPH-P72 drain: tens of minutes) is not busy.
CLAIM_WINDOW = 300.0

#: 4xx-shaped server refusals that will not change this process. Quota is config, not idle.
_CONFIG_CODES = frozenset({
    "forbidden", "not_permitted", "unauthorized", "unauthorised",
    "quota", "revoked", "validation", "role",
})


class ConfigError(RuntimeError):
    """Operator/credential/adapter. Exit 2. Not a cap and not idle."""


class SpawnTransient(RuntimeError):
    """A spawn failed on something that does not repeat: origin unreachable, an SSH timeout.

    GRPH-2349. Not a `ConfigError`: nothing the operator set is wrong, and a fresh process
    a few minutes later starts the same item. The drain offers it again on the next cycle
    of the same run instead of keeping it cooled until a restart.
    """


#: GRPH-2349. What a spawn failure says when the network, not the item, failed. The first
#: is `worktree.create`'s own refusal when `ls-remote` gave no answer; the rest are what
#: ssh and git print for an origin that did not answer in time.
_TRANSIENT_SIGNS = (
    "could not ask ",
    "operation timed out",
    "connection timed out",
    "connection reset",
    "connection refused",
    "connection closed by remote host",
    "kex_exchange_identification",
    "could not resolve host",
    "could not read from remote repository",
    "temporary failure in name resolution",
    "network is unreachable",
)


def transient_spawn_failure(text: str) -> bool:
    """True when a spawn failure names an origin that did not answer (GRPH-2349)."""
    low = (text or "").lower()
    return any(sign in low for sign in _TRANSIENT_SIGNS)


class SlotStall(RuntimeError):
    """No `gb/<wave>-N` slot is free even after the prune (GRPH-2234).

    Not a `ConfigError`: nothing about the operator's flags or credential is wrong, and
    recording it as one on every cycle buried the counts under 40 identical lines. The
    drain says it once per process, as a stall, and leaves the items claimable.
    """

    def __init__(self, detail: str, counts: dict) -> None:
        super().__init__(detail)
        self.counts = counts


class CapError(RuntimeError):
    """A stated limit with ready work left. Exit 1. `reason` names which."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(detail or reason)


@dataclass
class Report:
    """What `until` prints as JSON. Machines key on `reason` + `exit`."""

    ok: bool
    reason: str
    exit: int
    spawned: int = 0
    minted: int = 0
    waits: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)
    review_outside_prd: list[str] = field(default_factory=list)
    unready: list[dict] | None = None
    detail: str = ""
    wave: Wave | None = None
    #: GRPH-1962. `[{item, reason}]` on a `stuck` exit; None on every other.
    stuck: list[dict] | None = None
    #: GRPH-2395. A `--drain` run only: the drain record's name, and the scopes its LAST
    #: good read named (`{scope, kind, priority, max_seats}`, the record's order). None on a
    #: one-scope run. `drain_reads` is how many times the record was read: once per cycle.
    drain: str | None = None
    scopes: list[dict] | None = None
    drain_reads: int | None = None
    #: GRPH-2399. A `--drain` run only: the scopes this run found finished and took out of the
    #: record, in order. Each also got a `drained` notice naming the drain.
    scopes_left: list[str] | None = None
    #: GRPH-2400. A `--drain` run only: the record's `spend` block as last read (tokens per
    #: scope over a rolling 24 hours, the cap that binds, `reached`, `over_by`), plus `stopped`,
    #: the sentence for whatever stopped minting ("" when nothing did). None on a one-scope run.
    drain_spend: dict | None = None
    #: GRPH-2428. `{count, stalled, reason, stopped}`: passes in a row that spawned children
    #: and moved nothing, whether that reached the limit (with the reason), and the items
    #: the drain no longer spawns for. None when the run ended before a pass could be
    #: counted (a config refusal, a server error).
    no_progress: dict | None = None

    def as_json(self) -> dict:
        payload = {
            # GRPH-1346. A wave whose records were refused is not clean, whatever the loop said.
            "ok": self.ok and not (self.wave.observations_refused if self.wave else 0),
            "reason": self.reason,
            "exit": self.exit,
            "spawned": self.spawned,
            "minted": self.minted,
            "waits": list(self.waits),
            # GRPH-1374. Only when non-empty: they lived on the Wave and reached no summary, so
            # a review row held up by a live child, or a lease that lapsed under a live child,
            # was visible only in a log.
            **({"review_waits": list(self.wave.review_waits)}
               if self.wave and self.wave.review_waits else {}),
            **({"lease_lapsed_live": list(self.wave.lease_lapsed_live)}
               if self.wave and self.wave.lease_lapsed_live else {}),
            "review": list(self.review),
            # GRPH-1188: with `--prd`, items in review that belong to another PRD or to none.
            # Informational only — this run neither spawns for them nor fails on them, since
            # the PRD-scoped seat it would mint cannot claim them. Listed so a person sees
            # they are waiting. Always empty without `--prd`.
            "review_outside_prd": list(self.review_outside_prd),
            # GRPH-1697. A `--line` run only: `[{id, missing}]`; empty means it looked and
            # found none. Absent on a `--prd` run, which has no such notion.
            **({"unready": list(self.unready)} if self.unready is not None else {}),
            # GRPH-1962. Only on a `stuck` exit: each unfinished PRD item and why.
            **({"stuck": list(self.stuck)} if self.stuck is not None else {}),
            # GRPH-2395. Only on a `--drain` run: the record, and the scopes it named last.
            **({"drain": self.drain, "scopes": list(self.scopes or []),
                "drain_reads": self.drain_reads or 0,
                "scopes_left": list(self.scopes_left or [])}
               if self.drain is not None else {}),
            # GRPH-2400. Only on a `--drain` run: which scope used what, against which cap.
            # Beside `spend` below, which is this RUN's own children; this is the drain's
            # rolling 24 hours as the server counts it, across every host and restart.
            **({"drain_spend": dict(self.drain_spend)} if self.drain_spend is not None else {}),
            # GRPH-834. Always present, including when nothing was measured: an absent key
            # reads as "this build has no spend reporting", and a zeroed block with
            # `reported: 0` reads as "nobody told us", which is the true statement.
            "spend": spend_mod.totals(self.wave.spend if self.wave else {}, self.spawned),
            # GRPH-842. Both keys, always, and the second is what makes the first readable:
            # an empty `gated` means "nothing was refused" only when `headroom_bytes` is a
            # number. Null means the host could not be asked and the gate never bound, which
            # is the reading that would otherwise pass for a roomy machine.
            "gated": list(self.wave.gated) if self.wave else [],
            # GRPH-1643. Always present. Empty means no ready item's delegation was
            # refused. A missing key reads the same way, which is how a drain exited
            # `idle` for hours with the refusal only in the observe log.
            "refused": [dict(row) for row in (
                self.wave.delegate_refused if self.wave else [])],
            "headroom_bytes": self.wave.headroom_at_start if self.wave else None,
            # PRD-41 D21 / criterion 24: every stage of every resolution. Always present;
            # empty means this run resolved nothing, not that the record was not kept.
            "resolutions": list(self.wave.resolutions) if self.wave else [],
            # GRPH-867: the diagnostic surface for a wave that hit cap with duplicates.
            # All four are computed on the Wave whether or not the wave ended `cap`; an
            # empty value reads as "nothing of this kind happened", not "we did not look".
            # `collided`: files changed on more than one branch (path → branches).
            "collided": dict(self.wave.collided) if self.wave else {},
            # `give_ups`: children that exited 75 (stuck, evidence written, item released).
            # A slot spent here is a slot that produced nothing a reviewer can read.
            "give_ups": list(self.wave.give_ups) if self.wave else [],
            # `proposed`: branches for which a draft PR was opened (branch → Proposed).
            # A branch that was published but NOT proposed is work nobody has been asked
            # to merge — the state this exists to make visible.
            "proposed": {b: {"url": getattr(p, "url", ""), "ok": getattr(p, "ok", False)}
                         for b, p in (self.wave.proposed.items() if self.wave else {})},
            # `undeclared`: measured paths that no DECLARED touchpoint covers (GRPH-785).
            # The partition's input was wrong; a worker changed a file nobody declared.
            "undeclared": dict(self.wave.undeclared) if self.wave else {},
            # GRPH-1025: branches whose declaration could not be re-read at reap, so the
            # check above used the delegation-time snapshot. Empty: every one was re-read.
            "declared_unread": dict(self.wave.declared_unread) if self.wave else {},
            # GRPH-949: branches pushed but refused a PR (undeclared files / behind trunk),
            # and leases a reaped child no longer held (info, not failures).
            "unproposed": dict(self.wave.unproposed) if self.wave else {},
            "lease_moved": list(self.wave.lease_moved) if self.wave else [],
            # GRPH-987: what this wave pushed while the child was STILL RUNNING because its item
            # had already reached `review`, and the items it saw in review with nothing readable
            # off this machine. Both always present and empty by default, so "no item reached
            # review early" cannot be read as "the check did not run" — and `review_unmeasured`
            # is the third answer, for a ledger that could not be asked at all.
            "published_in_review": dict(self.wave.published_in_review) if self.wave else {},
            "review_unreadable": dict(self.wave.review_unreadable) if self.wave else {},
            "review_unmeasured": self.wave.review_unmeasured if self.wave else "",
            # GRPH-1053. Empty means the landed-commit check ran, or no push needed it.
            # A refused read is this string, not an empty one — "nothing had landed" is
            # the reading that pushed a rework onto a branch the fix already used.
            "landed_unmeasured": self.wave.landed_unmeasured if self.wave else "",
            # GRPH-982: branches whose child ran a model nobody asked for. Always present and
            # empty by default, so "none observed" cannot be read as "not checked".
            "substituted": {k: list(v) for k, v in (self.wave.substituted.items()
                                                    if self.wave else [])},
        }
        # GRPH-1247. Every exhausted entitlement with the vendor's own reset text, quoted.
        # GRPH-1346. Always present: 0 means every record landed, not "not counted".
        refused = self.wave.observations_refused if self.wave else 0
        payload["supervision_unrecorded"] = refused
        payload["exhausted"] = (list(self.wave.exhausted.values()) if self.wave else [])
        # GRPH-1372. Who the wave continued on, and who it did not. A wave that failed over
        # reads as clean unless both are named: the server's reviewer-diversity gate can
        # still fail later for a vendor that never got a child here.
        launched = list(self.wave.vendors_launched) if self.wave else []
        payload["vendors_launched"] = launched
        payload["vendors_not_launched"] = [
            v for v in (self.wave.vendors_tried if self.wave else []) if v not in launched]
        # GRPH-1753. Always present. Empty means no spawn raised. A missing key
        # reads the same way, which is how a process that died on the exception
        # used to leave the summary.
        payload["spawn_failed"] = list(self.wave.spawn_failed) if self.wave else []
        # GRPH-2349. Always present. item -> why a spawn failure that will repeat (a
        # ConfigError, an unrenderable seat) kept it out of later cycles while other work
        # ran. A transient failure (origin unreachable) is retried and is not listed here.
        payload["spawn_left"] = dict(getattr(self.wave, "spawn_left", None) or {})
        # GRPH-2261. Always present. Branch -> why, for each child this run spawned and
        # never reaped. `spawned` above counts processes; this names the ones with no
        # reap line, so a pass cannot end with fewer reaps than spawns and say nothing.
        payload["unreaped"] = unreaped_of(self.wave) if self.wave else {}
        # GRPH-2118. Always present. adapter -> why this run stopped spawning it (the
        # adapter and the last line its child printed). Empty means none was called dead.
        payload["adapters_dead"] = dict(self.wave.adapters.dead) if self.wave else {}
        # GRPH-1024. Always present, zero included. `held_in_base` is how many items
        # this wave refused to rebuild because their work is already in the base;
        # `in_base` names each one and the signal it believed. Zero means it looked
        # and held none. A missing key reads as that zero, which is how a queue of
        # bounced remainders exited idle for weeks.
        held = self.wave.in_base if self.wave else {}
        payload["held_in_base"] = len(held)
        payload["in_base"] = dict(held)
        # GRPH-2428. Only when a pass was counted: absent means this run counted none.
        if self.no_progress is not None:
            payload["no_progress"] = dict(self.no_progress)
        if self.detail:
            payload["detail"] = self.detail
        return payload


def verified_merges_path(repo: Path | str, state: Path | str | None = None) -> Path:
    """Where GRPH-1645's merge receipts persist between `until` processes.

    GRPH-2320: the CLI and the service never pass `state`, and this used to answer None
    for that case — so the receipts lived in memory only, and a line drain restarted every
    poll interval re-emitted `already merged and recorded` for every long-merged item on
    every cycle. With no `state` the file lives in the default state root beside the lock
    and the children roster, keyed per repository like them.
    """
    if state:
        return Path(state) / "verified-merges.json"
    return state_root() / f"{repo_key(repo_root(repo))}.verified-merges.json"


def run(
    repo: Path,
    launch_factory: LaunchFactory,
    planner: Graphban,
    supervisor: Graphban,
    *,
    api_key: str,
    server: str,
    adapter: str,
    seats: list[Seat] | None = None,
    wave_name: str = "wave",
    limits: Limits = Limits(),
    state: Path | None = None,
    workspace: Path | None = None,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    debug: bool = False,
    empty_ticks: int = EMPTY_TICKS,
    mint_tries: int = MINT_TRIES,
    mint_budget: float = MINT_BUDGET_S,
    request: str | None = None,
    prd: str | None = None,
    line: str | None = None,
    budget: int | None = None,
    shared: dict | None = None,
    tiers: TierTable | None = None,
    launch_for: Callable[..., LaunchFactory] | None = None,
    matrix: "matrix_mod.Matrix | None" = None,
    merge: bool = False,
    base_branch: str | None = None,
    entitlements: dict[str, list[str]] | None = None,
    records: "list[ent_mod.Entitlement] | None" = None,
    stall_after: float = watchdog_mod.STALL_AFTER_S,
    clock: Callable[[], float] = time.monotonic,
    acknowledge_reach: set[str] | None = None,
    on_notice: Callable[[dict], None] | None = None,
    drain: str | None = None,
) -> Report:
    """Hold the repo lock and run until idle, a cap, or a config refusal.

    `drain` (GRPH-2395) names a drain RECORD (its id or name) instead of a scope: the loop
    reads it at the start of every cycle and seats ready work across every scope it names
    (`DrainView`, `scheduler`). Exclusive with `prd`, `line` and pre-minted `seats`.

    `merge` (GRPH-846, default OFF) makes the loop finish the merge of each item it sees
    reach `done` — see `supervisor.Merger` for the preconditions, every one of them checked.

    `request` is what every delegation this loop writes will REQUEST (PRD-35 D5). None means
    follow the brief's suggestion — a stated policy of this program, not a server default.
    `tiers` is the operator's tier table (PRD-36 D6): when the requested tier is mapped,
    `launch_for(adapter, model)` builds the child's launch; otherwise `launch_factory` does.

    `base_branch` (GRPH-847) is the operator's `--base`, and cuts children from
    `origin/<branch>` for PRDs whose slices are sequential. Refuses at startup when the
    branch does not exist on the remote — no silent fallback. Without it, the wave takes
    the project's MEASURED `gitops.base_branch` when `get_context` reports one, and the
    remote's own default ref otherwise (GRPH-1012). It never takes this checkout's HEAD:
    a supervisor standing on a feature branch used to build every child on it. The wave
    report says which of the three named the base.
    """
    if planner.allowed & {"mint_enrolment"} and "mint_enrolment" in ALLOWED_TOOLS:
        raise ConfigError("ALLOWED_TOOLS must not include mint_enrolment")
    if planner.allowed == ALLOWED_TOOLS:
        raise ConfigError("until needs a planner client, not the supervisor allowlist")

    repo, workspace = _rooted(repo, workspace)
    pool = list(seats or [])
    minted = 0
    wave = Wave()
    view = DrainView(ref=drain) if drain else None

    def _stamp(report: Report) -> Report:
        """A `--drain` run's report names the record and what it last read (GRPH-2395)."""
        if view is not None:
            report.drain = view.name or view.ref
            report.scopes = [{"scope": s.key, "kind": s.kind, "priority": s.priority,
                              "max_seats": s.max_seats} for s in view.scopes]
            report.drain_reads = view.reads
            report.scopes_left = list(view.watch.left)
            report.drain_spend = view.spend.summary()
        return report

    from . import observe
    observe.configure(state)
    # GRPH-1179. `kill -USR1 <pid>` dumps every thread's stack to the service log, and the
    # watchdog turns a silent stall into a logged one and a non-zero exit (KeepAlive restarts).
    watchdog_mod.install_stack_dump()
    watchdog_mod.current = watchdog_mod.Watchdog(stall_after, clock)
    # GRPH-1786. This thread keeps running when the loop is blocked inside a call, and it
    # still fires when a child is live. `poll` is the interval the loop actually sleeps.
    silence = watchdog_mod.SilenceWatch(poll=poll)
    silence.start()

    try:
        if budget:
            check_budget_can_be_enforced(adapter, budget)
        if prd and line is not None:
            raise ConfigError("--prd and --line cannot be combined: one run drains one scope")
        if view is not None and (prd or line is not None):
            # GRPH-2395. The record is the scope; a flag beside it would be a second answer.
            raise ConfigError("--drain takes its scopes from the drain record; it cannot be "
                              "combined with --prd or --line")
        if view is not None and pool:
            raise ConfigError("--drain cannot be combined with pre-minted seats: a seat from "
                              "--seats carries no scope, so its child could claim past every "
                              "scope in the record")
        if line is not None and pool:
            raise ConfigError("--line cannot be combined with pre-minted seats: a seat from "
                              "--seats carries no line, so those children could claim past it")
        if prd and pool:
            # GRPH-827. A pre-minted seat carries whatever scope it was minted with, and a
            # `--seats` file has none. Mixing them would produce a wave that reports as scoped
            # while the children holding those seats can claim the whole project — the finding
            # this scope exists to close, walked back in through a flag combination.
            #
            # INSIDE the try, so it comes back as the same `{"ok": false, "reason": "config"}`
            # every other refusal does. Raised two lines earlier it escaped `run` entirely and
            # the operator got a traceback, which is a worse answer to a config mistake.
            raise ConfigError(
                f"--prd {prd} cannot be combined with pre-minted seats: a seat from --seats "
                "carries no scope, so those children could claim past the wave. Drop --seats "
                "and let the loop mint scoped seats, or drop --prd and accept an unscoped wave")
        if pool and limits.max_workers <= 0:
            # GRPH-988. `--max-workers 0` pins `need` at 0, so the delegation branch can never
            # fire and the review branch is this supervisor's ONLY spawner — every child it
            # starts is a reviewer, and every one needs a seat that cannot claim build work.
            # A pre-minted seat cannot be that: a `--seats` file carries codes, and only the
            # server can grant the limit. Refused rather than worked around, because the
            # alternative is an operator who typed "build nothing" watching a child build.
            #
            # Inside the try for the same reason as the `--prd` refusal above.
            raise ConfigError(
                "--max-workers 0 cannot be combined with pre-minted seats: every child this "
                "supervisor spawns is a reviewer, and only the server can mint a seat that may "
                "review but not claim. Drop --seats and let the loop mint review-only seats")
        # GRPH-1190. An old key after a retag, a legacy key, or the frozen internal id all
        # name the same PRD to the server, but a review row's `prd_id` is its CURRENT key.
        # Resolved once here and used for every comparison below, so the PRD's own rows are
        # not read as outside it. Inside the try: a refusal is a config error, never a
        # fallback to the raw string.
        if prd:
            prd = resolve_prd(planner, prd)
            observe.emit("prd", detail=prd)
        if line is not None:
            # GRPH-1697. From `get_context.maintenance_line`, never `get_prd`.
            line = resolve_line(planner, line)
            observe.emit("line", detail=line)
        if view is not None:
            # GRPH-2395. The first read, before the lock: a drain this project does not have
            # is a config refusal (raised inside), and a record that cannot be read is said
            # as that. Neither is a drain with no scopes, which would exit `idle`.
            view.refresh(planner)
            if view.error:
                raise CapError("server_error",
                               f"the drain record {view.ref!r} could not be read: {view.error}")
            observe.emit("drain", detail=view.sentence())
            # GRPH-2400. A drain already at its shared cap starts nothing: said here, before
            # the lock, the base and the first mint, with which scope used what.
            _spend_cap_reached(view)
        # GRPH-1012. Resolved ONCE for the wave, before anything is cut from it or
        # published against it: the operator's `--base`, else the project's MEASURED
        # gitops base, else the remote's default ref — fetched, and never this checkout's
        # HEAD. Inside the try, so a base the remote does not have comes back as the same
        # `{"ok": false, "reason": "config"}` every other startup refusal does.
        chosen_base = resolve_wave_base(repo, planner, base_branch=base_branch or "")
        wave.base = chosen_base
        observe.emit("base", detail=chosen_base.note)
        with hold(repo, state) as acquired:
            wave.lock = acquired
            leftover: list[Child] = []
            occupied: set[str] = set()
            # GRPH-2068. Not only on a takeover. A run that exits cleanly leaves running
            # every child that still holds an item (`_stop_children_holding_nothing`), and
            # its last `persist()` names them. The next run takes the lock with no
            # takeover, so gating recovery on one dropped those children from the record at
            # the `persist()` below: never watched, reaped or published again. A roster
            # that names anything, or that cannot be read, is recovered either way.
            if acquired.takeover or adopt_mod.has_records(repo, state):
                recovered = adopt_mod.recover(repo, workspace, state)
                leftover, occupied, notes = recovered
                for note in notes:
                    observe.emit("adopt", detail=note)
                wave.spawned.extend(leftover)
                # GRPH-830: what was salvaged with real work in it gets the same two steps a
                # finished child gets — pushed, and named on the item it belongs to. Before
                # this the commit stayed local and the item was re-delegated and rebuilt from
                # `main`, so the recovery and the loss were the same event.
                #
                # The SAME resolved base, not a second resolution (GRPH-1012): a salvage
                # published against a different ref than the wave's children are cut from
                # is a PR opened against the wrong trunk.
                publish_salvaged(wave, repo, recovered.salvaged, client=planner,
                                 base_branch=chosen_base.ref)

            # GRPH-1011. The same sweep `gc` runs, over EVERY repository this state
            # directory names rather than only this one — the trees that need it belong to
            # the clone nobody starts a supervisor on again. Inside the lock, so this
            # repository answers "held" to the sweep's own try-acquire and is skipped by the
            # rule that protects every other live supervisor.
            for gc_line in adopt_mod.sweep(state).lines:
                observe.emit("gc", detail=gc_line)

            children: list[Child] = list(leftover)
            roster_path = adopt_mod.children_path(repo, state)

            def persist() -> None:
                adopt_mod.persist(roster_path, children)

            persist()
            wave.entitlements = {a: list(ids) for a, ids in (entitlements or {}).items() if ids}
            # GRPH-1372. The accounts this machine can launch, read once. Only read: the
            # exhausted mark lives on `wave`, and nothing this wave learns is written back.
            try:
                wave.records = list(ent_mod.load() if records is None else records)
            except (ent_mod.EntitlementError, ValueError) as exc:
                raise ConfigError(f"the entitlement registry could not be read: {exc}") from exc
            identity = _identify(planner, repo, adapter, wave, prd, line,
                                 drain_record=view.ref if view is not None else None)
            wave.planner_agent_id = str(identity.get("agent_id") or identity.get("id") or "")
            _refresh_entitlement_registry(planner, wave)
            _preflight_observations(supervisor)
            # GRPH-1648. The seats file's seats were minted by somebody else's planner; a
            # key that cannot record them would run the whole wave unrecorded.
            problems = seats_unrecordable(supervisor, pool)
            if problems:
                raise ConfigError(seats_refusal(problems))
            # GRPH-2426. A run of passes whose children never claimed anything waits
            # before starting again, longer each time, instead of repeating at the
            # service's interval. Any claim resets it.
            passes_path = fruitless_path(repo, state)
            fruitless = fruitless_passes(passes_path)
            if fruitless:
                delay = fruitless_backoff(fruitless)
                observe.emit("fruitless_backoff", detail=(
                    f"{fruitless} pass(es) in a row spawned children that claimed nothing; "
                    f"waiting {delay:.0f}s before this one"))
                sleep(delay)
            # GRPH-2428. The backstop for any cause: passes that spawn children and move
            # nothing are counted, and at the limit their items are stopped and a person is
            # told once. A stop a person has lifted is read here, before anything is seated.
            stall_path = no_progress_path(repo, state, scope=drain or line or prd or "")
            stall = _recheck_no_progress_stop(planner, no_progress_record(stall_path),
                                              stall_path)
            progress: dict = {"claimed": False, "items": {},
                              "stopped": outcome_mod.stopped_items(stall)}
            try:
              result = _loop(
                wave, children, occupied, persist,
                repo, workspace, wave_name, api_key, server,
                launch_factory, planner, supervisor, identity, pool,
                limits, poll, sleep, debug,
                empty_ticks=empty_ticks,
                mint_tries=mint_tries,
                mint_budget=mint_budget,
                minted_start=minted,
                request=request,
                prd=prd,
                line=line,
                budget=budget,
                shared=shared or {},
                tiers=tiers or TierTable(),
                launch_for=launch_for,
                matrix=matrix,
                adapter=adapter,
                merge=merge,
                wave_base=chosen_base,
                acknowledge_reach=acknowledge_reach,
                verified_merges=verified_merges_path(repo, state),
                on_notice=on_notice,
                drain=view,
                progress=progress,
              )
            except ToolFailed as exc:
                # GRPH-1669. A roster read (`fleet_status`) answered with a tool error.
                # Stop the children this wave started and reap them — salvage and publish
                # what they did — so nothing is left running with nobody watching it.
                stopped = server_failed(wave, children, exc)
                if stopped:
                    _report_exits(stopped, supervisor, wave, ledger=planner)
                _reap_all(wave, children, client=planner, base_branch=chosen_base.ref)
                persist()
                raise
            except CapError as exc:
                # GRPH-1438. A cap exit stops SPAWNING; it must not abandon a child that is
                # still running. Design chosen: wait here, keep reaping, and exit only after
                # the last live child is reaped and its branch published (not a hand-off to
                # a successor through the children file).
                waited = _drain_live(wave, children, persist, planner, supervisor,
                                     limits, poll, sleep, debug, chosen_base.ref)
                if exc.reason == "cap":
                    # GRPH-2428. A pass that spent every child slot is a pass like any other.
                    _count_pass(planner, wave, stall_path, stall, progress,
                                prd=None if line else prd, on_notice=on_notice)
                if waited:
                    raise CapError(exc.reason,
                                   f"{exc} [waited for {waited} live child(ren) to finish "
                                   "and be reaped before exiting]") from exc
                raise
            result.wave = wave
            record_pass(passes_path, spawned=len(wave.spawned),
                        claimed=bool(progress.get("claimed")))
            stall = _count_pass(planner, wave, stall_path, stall, progress,
                                prd=None if line else prd, on_notice=on_notice)
            result.no_progress = {
                "count": int(stall.get("count") or 0), "stalled": bool(stall.get("stall")),
                "reason": str((stall.get("stall") or {}).get("reason") or ""),
                "stopped": sorted(stall.get("stopped") or {})}
            if wave.observations_refused:
                result.ok = False
            minted = result.minted
            persist()
            return _stamp(result)
    except ConfigError as exc:
        wave.reason = "config"
        return _stamp(Report(ok=False, reason="config", exit=2, detail=str(exc), wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except wt_mod.BaseBranchNotFound as exc:
        wave.reason = "config"
        return _stamp(Report(ok=False, reason="config", exit=2, detail=str(exc), wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except VendorLimit as exc:
        # GRPH-829. Its own reason, because "cap" is what this wave reported before and it is
        # the wrong instruction: `cap` says the operator's own `--max-children` was reached and
        # invites raising it, while this says the vendor account is spent and the only thing
        # that helps is the clock. The wave ended on the wrong reason AND burned three of six
        # child slots getting there.
        wave.reason = "vendor_limit"
        return _stamp(Report(ok=False, reason="vendor_limit", exit=1, detail=str(exc), wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except CapError as exc:
        wave.reason = exc.reason
        if exc.reason == "capacity":
            _report_capacity_utilization(planner, wave)
        detail = str(exc)
        if exc.reason == "spend_cap" and view is not None:
            # GRPH-2400. Running seats finished after the cap was reached and their spend
            # counts, so the drain can end over it. One more read, so the summary says by
            # how much; a read that fails leaves the last value read, said as that.
            detail = _spend_cap_final(view, planner, detail)
        return _stamp(Report(ok=False, reason=exc.reason, exit=1, detail=detail, wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except ToolFailed as exc:
        # GRPH-1669. One FAILED line naming the tool and the server's message, not a
        # traceback. Recorded here too for an error raised before the loop had children.
        record_server_error(wave, exc)
        wave.reason = "server_error"
        return _stamp(Report(ok=False, reason="server_error", exit=1, detail=str(exc), wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except watchdog_mod.Stalled as exc:
        # GRPH-1577. A stall while a signed-off merge is still outstanding is not a
        # drained queue. Name the items; `idle` is how the open PR was left behind.
        if wave.merge_pending:
            lines = list(wave.merge_pending)
            wave.reason = "merge-pending"
            return _stamp(Report(ok=False, reason="merge-pending", exit=0,
                          detail="; ".join(lines), wave=wave,
                          minted=minted, spawned=len(wave.spawned), waits=lines))
        # GRPH-1324. A stall while a dead author's pin is the only ready work is an
        # exit, and an exit must name the pin. `idle` would read as a drained queue.
        reason, pin_lines = _named_pin_exit("stall", [], list(wave.pin_waits))
        wave.reason = reason
        return _stamp(Report(ok=False, reason=reason, exit=1, detail=str(exc), wave=wave,
                      minted=minted, spawned=len(wave.spawned), waits=pin_lines))
    finally:
        silence.stop()


# ---- GRPH-2395: the drain record drives the run (PRD GRPH-P122 "Service reads the record") ----
#
# `until --drain <id>` holds no scope of its own. At the start of every cycle of the loop it
# reads the record (`fleet_status.drains`) and hands the scopes it names to the parallel
# scheduler (`scheduler`, GRPH-2396): one wave, one planner and one supervisor client, so one
# key mints and records every seat of every scope. A scope added with `add_to_drain` while
# the drain runs is in the next cycle's read — no restart, no reinstall, no new key — and a
# scope removed is not seated again (a seat already building it runs to its own end).
#
# A scope's completion and notices are GRPH-2399's (`drain_scope_pass` below): a finished PRD
# scope leaves the record on its own and a notice says so, while the run goes on for the
# rest. A drain run still ends the way an unscoped run does (`idle`, `review-unsigned`, ...)
# once nothing is left to do this run, and a service restarts it on its interval; that start
# reads the record again. A drain is never unloaded: with no scopes it idles until
# `add_to_drain`. The shared spend cap is read in the same call (GRPH-2400,
# `DrainView.spend`): a drain at its cap ends `spend_cap`, and a scope at its own ceiling is
# seated no more. Merger election and review coverage are GRPH-2398's and are
# wired: the run's Merger names the record (`Merger.drain`), and the planner registers with
# `scope: {"drain": <record>}` (`run_scope`), which the review watcher reads the scopes from.


def read_drain(planner: Graphban, ref: str) -> dict:
    """The drain record `ref` names (its id or its name), from `fleet_status` (GRPH-2394).

    Read fresh on every call: the record is the only source of the scopes. A drain the project
    does not have is a ConfigError naming how one is made; an unreachable server or a refused
    read raises as the client raised it, for the caller to report.
    """
    got = planner.call("fleet_status")
    drains = (got or {}).get("drains") if isinstance(got, dict) else None
    if drains is None:
        raise ConfigError(
            "fleet_status carries no `drains`: this server predates the drain record "
            "(GRPH-2394), so --drain has nothing to read; use --prd or --line")
    for row in drains:
        if isinstance(row, dict) and ref in (row.get("id"), row.get("name")):
            return row
    names = ", ".join(sorted(str(r.get("name")) for r in drains if isinstance(r, dict)))
    raise ConfigError(
        f"this project has no drain {ref!r} (drains: {names or 'none'}); a planner makes one "
        "with add_to_drain(drain, scope)")


@dataclass
class DrainView:
    """The drain record as one run holds it, re-read at the start of every cycle (GRPH-2395).

    `scopes` is the last GOOD read, in the record's own order (the order added; the scheduler
    applies priority). `error` says why the latest read failed, and is empty when it did not:
    the loop seats nothing new on a record it could not read, and never reads the failure as
    "no scopes" — the old scopes still say which live work and review rows are this drain's.
    """

    ref: str
    name: str = ""
    scopes: "list[sched.Scope]" = field(default_factory=list)
    error: str = ""
    #: How many reads succeeded. A test (and the log) can tell "read every cycle" from "once".
    reads: int = 0
    #: GRPH-2399. This run's scope checks: what it posted, and which scopes it took out.
    watch: "ScopeWatch" = field(default_factory=lambda: ScopeWatch())
    #: GRPH-2411. Every cluster lease on the record at the last good read, this host's and the
    #: other attached hosts' (`drains[].leases`).
    leases: list = field(default_factory=list)
    #: GRPH-2400. The record's `spend` block, read in the same call as the scopes: the last
    #: good value, and whether the latest read worked (`spend.DrainSpend`). A failed read
    #: keeps the last value and stops minting until a read succeeds.
    spend: "spend_mod.DrainSpend" = field(default_factory=lambda: spend_mod.DrainSpend())

    def refresh(self, planner: Graphban) -> bool:
        """Read the record once. True when the scopes are not what the last read named.

        A drain that is gone, or a server with no drain record, raises ConfigError: that is
        not an outage, and waiting will not bring it back. An unreachable server or a tool
        error is kept in `error`, with the scopes left as they were.
        """
        try:
            record = read_drain(planner, self.ref)
        except (ToolFailed, ServerUnreachable) as exc:
            self.error = str(exc) or type(exc).__name__
            self.spend.read(None, error=self.error)
            return False
        except NotPermitted as exc:
            raise ConfigError(f"this key cannot read the drain record: {exc}") from exc
        if not isinstance(record.get("spend"), dict):
            # GRPH-2400. Limits nobody read are not "no limit", and waiting will not bring
            # them: the server has to be the one that computes the block.
            raise ConfigError(
                f"the drain record {self.ref!r} carries no `spend` block: this server "
                "predates drain spend (GRPH-2400), so the deployment, org and drain limits "
                "cannot be read and --drain mints nothing; use --prd or --line, or upgrade "
                "the server")
        self.spend.read(record)
        self.error = ""
        self.reads += 1
        self.name = str(record.get("name") or self.ref)
        fresh = [sched.Scope.from_record(row) for row in record.get("scopes") or []
                 if isinstance(row, dict) and row.get("scope")]
        changed = fresh != self.scopes
        self.scopes = fresh
        self.leases = [r for r in record.get("leases") or [] if isinstance(r, dict)]
        return changed

    def keys(self, kind: str) -> set[str]:
        return {s.key for s in self.scopes if s.kind == kind}

    def sentence(self) -> str:
        named = ", ".join(s.key for s in self.scopes) or "no scopes"
        return f"drain {self.name or self.ref!r}: {named}"

    def owns(self, row: dict) -> bool:
        """Is this item row one of the drain's? The rule `_split_by_prd` applies to one scope,
        over every scope: a row on a line belongs to that line (so only a line in the record
        makes it ours), and any other row belongs to its PRD."""
        if row.get("line_id"):
            return row.get("line_id") in self.keys("line")
        return bool(row.get("prd_id")) and row.get("prd_id") in self.keys("prd")

    def split(self, rows: list[dict]) -> tuple[list[dict], list[dict]]:
        """(this drain's review rows, everyone else's)."""
        return ([r for r in rows if self.owns(r)], [r for r in rows if not self.owns(r)])

    def widen(self, beyond: list[dict]) -> list[dict]:
        """What `review.staff_every_row` adds (GRPH-1273): other PRDs' rows, as for a `--prd`
        run. Never a row on a line, never a row with neither scope."""
        if not self.keys("prd"):
            return []
        return [r for r in beyond if r.get("prd_id") and not r.get("line_id")]

    def bind(self, row: dict) -> tuple[str | None, str | None]:
        """`(prd, line)` a seat for this row is scoped to: its line when it has one, else its
        PRD. One of the two is always None; both are None for a row the drain does not own."""
        if not self.owns(row):
            return None, None
        if row.get("line_id"):
            return None, str(row["line_id"])
        return str(row["prd_id"]), None


# ---- GRPH-2399: a scope's completion and notices (PRD GRPH-P122 "Completion and notices") ----
#
# A single-PRD drain ends when its PRD has nothing left: it posts `drained` and its service
# unloads. A drain of many scopes must not end for one of them. So, while it runs, the drain
# asks of each PRD scope the question `--prd` asks of its run: nothing ready, nothing unsigned
# and no live lease. A scope whose build items are all done (or whose PRD is closed) leaves the
# record (`remove_from_drain`) and a `drained` notice names the drain it left; the run goes on
# for the others. A scope with open items nobody can move posts `stalled`, item by item, and
# stays: it is not finished, and dropping it would lose it silently once it is unblocked.
#
# A line never leaves. A maintenance line is never "finished", and a `--line` run today posts
# no notice and never unloads; a line in a drain behaves the same. The drain is never
# unloaded either: a record with no scopes idles (`idle`, exit 0, restarted by its service)
# until a planner adds one.

#: How often a running drain re-asks each scope (seconds). A check reads the scope's items,
#: so it is not done every poll; an exit always checks (`force`).
SCOPE_CHECK_SECONDS = 60.0


@dataclass
class ScopeWatch:
    """What one `--drain` run remembers of its scope checks (GRPH-2399).

    `posted` is the last outcome posted per scope this run: `working` is posted only when the
    state changed to it (it clears a stall alert), a stall every check (the server answers
    `changed: false` for the same text). `left` names the scopes this run took out of the
    record, in order. Nothing here outlives the run: the server holds the last notice.
    """

    every: float = SCOPE_CHECK_SECONDS
    last_check: float | None = None
    posted: dict[str, str] = field(default_factory=dict)
    left: list[str] = field(default_factory=list)

    def due(self, now: float) -> bool:
        return self.last_check is None or now - self.last_check >= self.every


def _scope_notice(planner: Graphban, drain: "DrainView", key: str,
                  found: "outcome_mod.Outcome", *,
                  on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """Post one scope's outcome, naming the drain. The notice when the server took it as new."""
    open_items = [{"item": i, "reason": why} for i, why in sorted(found.reasons.items())]
    name = drain.name or drain.ref
    try:
        got = planner.post_drain_notice(prd=key, outcome=found.state, open_items=open_items,
                                        drain=name)
    except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
        observe.emit("drain_notice_failed", detail=f"{key}: {exc}")
        return None
    if not got.get("changed") or found.state == outcome_mod.WORKING:
        return None
    notice = {"prd": key, "drain": name, "outcome": found.state, "open": open_items,
              "sent_at": datetime.now(timezone.utc).isoformat()}
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


def drain_scope_pass(planner: Graphban, drain: "DrainView", wave: Wave, watch: ScopeWatch, *,
                     seated: set[str] | frozenset[str] = frozenset(),
                     merging: set[str] | frozenset[str] = frozenset(),
                     on_notice: Callable[[dict], None] | None = None,
                     now: float | None = None, force: bool = False,
                     agent_id: str = "") -> list[str]:
    """Ask each PRD scope of the record whether it is finished (GRPH-2399). Returns the scopes
    that left the drain on this pass.

    `agent_id`: this run's registered planner id. `remove_from_drain` is planner-gated, and on
    a key that runs a fleet the server refuses a caller that does not say who it is
    (GRPH-2473), so the id rides on the call.

    `seated`: scope keys a live seat of this run is on. `merging`: item ids this run's Merger
    is still landing — a scope with one of them stays until it lands, or the Merger, which
    merges only the record's scopes, would never land it. A scope that cannot be read this
    pass is left as it is: unknown is not finished.
    """
    clock = time.monotonic() if now is None else now
    if not force and not watch.due(clock):
        return []
    watch.last_check = clock
    name = drain.name or drain.ref
    left: list[str] = []
    for scope in list(drain.scopes):
        if scope.kind != "prd":
            continue
        key = scope.key
        holds: list[dict] = []
        try:
            items = _prd_open_items(planner, key, holds)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            observe.emit("drain_scope_unread", detail=f"{key}: {exc}")
            continue
        if not items:
            # A scope joins a drain only with tasks (`add_to_drain` refuses gaps), so a listing
            # with no rows at all is a read that said nothing, not a PRD with everything done.
            observe.emit("drain_scope_unread", detail=f"{key}: its item listing was empty")
            continue
        found = outcome_mod.scope_state(
            items, seated=key in seated, closed=_prd_status(planner, key) == "closed",
            dependency_holds=holds, review_waits=list(wave.review_waits),
            delegate_refused=list(wave.delegate_refused))
        if found.state == outcome_mod.DRAINED:
            landing = sorted(merging & {i.id for i in items})
            if landing:
                observe.emit("drain_scope_merging",
                             detail=f"{key}: finished, stays until {', '.join(landing)} merge")
                continue
            try:
                planner.call("remove_from_drain", drain=name, scope=key,
                             **({"agent_id": agent_id} if agent_id else {}))
            except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
                # Not said as gone: the notice waits for the scope to actually leave.
                observe.emit("drain_scope_leave_failed", detail=f"{key}: {exc}")
                continue
            drain.scopes = [s for s in drain.scopes if s.key != key]
            watch.left.append(key)
            left.append(key)
            observe.emit("drain_scope_left",
                         detail=f"{key} finished and left drain {name!r}; "
                                f"{drain.sentence()}")
            _scope_notice(planner, drain, key, found, on_notice=on_notice)
            watch.posted[key] = found.state
            continue
        if found.state == outcome_mod.WORKING and watch.posted.get(key) == found.state:
            continue
        _scope_notice(planner, drain, key, found, on_notice=on_notice)
        watch.posted[key] = found.state
    return left


def _drain_capacity(room: Headroom, running: int, wave: Wave, adapter: str,
                    tiers: TierTable, matrix) -> "headroom_mod.Capacity":
    """How many MORE seats this host offers a drain this cycle (GRPH-2396's `capacity`).

    The memory gate's count, and adapter availability over every adapter this run could
    launch: the `--adapter`, the `--tier` lanes and the matrix's harnesses. One that is
    installed and not out of quota is enough; none is 0 seats, with the reason.

    The run's own `--adapter` is not looked up on PATH: it was resolved before the loop
    started (that is where its launch factory came from), possibly from `--binary`, which
    PATH knows nothing about. Asking PATH again would call a working adapter "not installed"
    and idle the drain. It still offers nothing once this run has called it dead or its
    vendor out of quota.

    A run whose `adapter` is not a registered one launches through a factory its caller
    handed in, which this module cannot look up at all: only memory is counted there, and
    the per-spawn checks (a dead adapter, a vendor limit) still stand.
    """
    import shutil

    from .adapters import ADAPTERS

    if adapter not in ADAPTERS:
        seats = headroom_mod.room_for(room, running)
        why = ("memory not measurable on this host; gate did not bind" if seats is None
               else "" if seats else "no room for another child")
        return headroom_mod.Capacity(seats, why)
    own = ADAPTERS[adapter].binary
    names = [adapter, *(lane.adapter for lane in tiers.lanes.values()),
             *(row.harness for row in (matrix.rows if matrix is not None else ()))]
    spent = set(wave.vendor_out) | set(wave.adapters.dead)
    return headroom_mod.host_capacity(
        room, running, names, out_of_quota=spent,
        which=lambda binary: binary if binary == own else shutil.which(binary))


def ensure_scope_record(planner: Graphban, *, prd: str | None = None, line: str | None = None,
                        name: str = "") -> str:
    """Create or reuse the one-scope drain record of a `--prd` / `--line` run (GRPH-2395).

    The record is named `name` (the service name), else the scope's own key. Reuse when a
    drain already holds the scope; otherwise `add_to_drain`. Best effort, ALWAYS: an existing
    install keeps working unchanged, so a refusal (unapproved PRD, coverage gaps, an older
    server, a key that may not plan) or any failure to ask is returned as a sentence for the
    log, and the run goes on draining its one scope exactly as before. Returns that sentence.

    A scope held by a drain that is NOT this run's own record is said as what it is: the
    scope was moved into a shared drain and this unit is the old one. The server keeps a
    scope in one drain only, so the move was `remove_from_drain` here and `add_to_drain`
    there; what is left is to uninstall this unit, and the sentence says so. The run still
    drains its scope — refusing would stop an install whose record merely has another name.
    """
    try:
        key = resolve_prd(planner, prd) if prd else resolve_line(planner, line or "")
        own = (name or key).strip()
        try:
            got = planner.call("fleet_status")
        except Exception:  # noqa: BLE001 — reuse is an optimisation; add_to_drain still answers
            got = None
        if isinstance(got, dict) and "drains" not in got:
            # A server from before GRPH-2394 (seen on a live deployment, 2026-12-11): it has
            # no record to write to, so nothing is asked of it.
            return ("no drain record for this run (this server keeps none yet); it drains "
                    "its one scope as before")
        for row in ((got or {}).get("drains") or []) if isinstance(got, dict) else []:
            for scope in (row or {}).get("scopes") or []:
                if not (isinstance(scope, dict) and scope.get("scope") == key):
                    continue
                held = str(row.get("name") or row.get("id") or "")
                if held == own:
                    return f"{key} is recorded as drain {held!r}"
                return (f"{key} is in drain {held!r}, not this run's own record ({own!r}). "
                        f"If `until --drain {held}` runs it, two supervisors now drain {key}: "
                        "uninstall this unit. This run still drains it")
        planner.call("add_to_drain", drain=own, scope=key)
        return f"{key} recorded as drain {own!r}"
    except Exception as exc:  # noqa: BLE001 — a record that cannot be written changes nothing
        return f"no drain record for this run ({exc}); it drains its one scope as before"


#: What removing a `--prd` / `--line` unit may call to release its one-scope record
#: (GRPH-2395). A narrower client than `PLANNER_TOOLS`: an uninstall needs no minting. (The
#: running `--drain` loop also removes a scope — a finished one, GRPH-2399.) `register_agent`
#: is how the release says who is calling (GRPH-2473): `remove_from_drain` is planner-gated,
#: and on a key that runs a fleet the server refuses an unidentified caller.
RECORD_RELEASE_TOOLS: frozenset[str] = frozenset({
    "fleet_status", "get_prd", "get_context", "remove_from_drain", "register_agent",
})


def _release_identity(planner: Graphban) -> str:
    """Register this uninstall as a planner and return its agent_id, or "" (GRPH-2473).

    Asked only when there is a record to release, so an uninstall with nothing to do costs
    no agent row. A server or key that will not register us is not the end: the release is
    still asked without an id, which a key running no fleet accepts, and a refusal then
    lands in `release_scope_record`'s "NOT released" sentence as before.
    """
    try:
        payload = planner.call("register_agent", label="gbfleet service uninstall",
                               role_hint="planner")
    except Exception:  # noqa: BLE001 — see the docstring
        return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("agent_id") or payload.get("id") or "")


def release_scope_record(planner: Graphban, *, prd: str | None = None, line: str | None = None,
                         name: str = "") -> str:
    """Take a removed `--prd` / `--line` unit's scope out of ITS OWN one-scope record.

    The other half of `ensure_scope_record` (GRPH-2395): the record a unit made for itself
    would outlive the unit and keep `add_to_drain` on any other drain refused, since a scope
    is in one drain only. So removing the unit releases it, and moving a single-PRD service
    into a shared drain is "remove the old unit, then one `add_to_drain`".

    Only the record named `name` (the service, else the scope's key), and only this unit's
    scope: a scope a planner already moved into another drain is left there, and a shared
    drain that happens to share a name with a `--drain` unit is never touched (its unit has
    no `--prd` and no `--line`, so this is not called for it). Best effort: the sentence
    returned says what happened, and when the release did not happen it names the call
    that does it by hand.
    """
    own = name
    try:
        key = resolve_prd(planner, prd) if prd else resolve_line(planner, line or "")
        own = (name or key).strip()
        got = planner.call("fleet_status")
        drains = (got or {}).get("drains") if isinstance(got, dict) else None
        if drains is None:
            return "this server keeps no drain records; nothing to release"
        for row in drains:
            for scope in (row or {}).get("scopes") or []:
                if not (isinstance(scope, dict) and scope.get("scope") == key):
                    continue
                held = str(row.get("name") or row.get("id") or "")
                if held != own:
                    return f"{key} is in drain {held!r}, not this unit's record; left there"
                agent_id = _release_identity(planner)
                planner.call("remove_from_drain", drain=own, scope=key,
                             **({"agent_id": agent_id} if agent_id else {}))
                return (f"{key} released from drain {own!r}; `add_to_drain` can now put it "
                        "in another drain")
        return f"{key} is in no drain; nothing to release"
    except Exception as exc:  # noqa: BLE001 — an uninstall is never stopped by its record
        scope = prd or line or "the scope"
        return (f"NOT released ({exc}). Before `add_to_drain` on another drain, call "
                f"remove_from_drain({own or '<this unit>'!r}, {scope!r})")


def _drain_live(wave, children, persist, planner, supervisor, limits, poll, sleep, debug,
                base) -> int:
    """After a cap exit, keep reaping until no spawned child is running (GRPH-1438).

    Returns how many live children it waited for. Reaping publishes each child's branch, the
    same path the main loop uses, so a commit made after the cap was hit still reaches the
    remote. Bounded by `watch_tick`, which stops a child past its wall-clock limit.
    """
    waited = sum(1 for c in children if c.running)
    while any(c.running for c in children):
        try:
            watch_tick(wave, children, limits, planner, debug=debug, persist=persist,
                       base_branch=base)
        except (ToolFailed, ServerUnreachable, NotPermitted) as exc:
            observe.emit("drain_retry", detail=str(exc))
        finished = [c for c in children if not c.running]
        if finished:
            _report_exits(finished, supervisor, wave, ledger=planner)
            _reap_all(wave, finished, client=planner, base_branch=base)
            children[:] = [c for c in children if c.running]
            persist()
        if any(c.running for c in children):
            sleep(poll)
    return waited


#: Set by the service unit (`service.SERVICE_NAME_ENV` / `SERVICE_EVERY_ENV`); named here
#: rather than imported so `until` does not pull the service module in on every run.
_SERVICE_NAME_ENV = "GBFLEET_SERVICE_NAME"
_SERVICE_EVERY_ENV = "GBFLEET_SERVICE_EVERY"


def service_drain(prd: str | None = None, environ=None) -> dict | None:
    """The record this process declares when it runs as an installed service (GRPH-1649).

    `{"service": name, "every": seconds, "prd": key or None}` when the unit set both variables
    and the interval is a positive integer; None otherwise. A one-off `until` declares
    nothing, because nothing restarts it: the server must not tell a person that drain will
    pick their ticket up.
    """
    env = os.environ if environ is None else environ
    name = (env.get(_SERVICE_NAME_ENV) or "").strip()
    raw = (env.get(_SERVICE_EVERY_ENV) or "").strip()
    if not name or not raw.isdigit() or int(raw) <= 0:
        return None
    return {"service": name, "every": int(raw), "prd": prd or None}


def registration_capabilities(drain: dict | None, host: str | None = None,
                              scope: dict | None = None) -> dict:
    """The `capabilities` `until` registers with: this machine's host, and a service's drain.

    GRPH-2223: a run's `machine` is the supervisor's `capabilities.host`, and `until` never
    sent one, so every real run read "not recorded". A one-off run and a service both declare
    it. Self-contained (stdlib only, imported inside) on purpose: the backend's Runs test reads
    this function from source and registers with exactly what it builds.

    GRPH-2238: every start of a service registers a new supervisor, so the server keys a
    service's run on `drain.service` plus `host` — both must stay the same from one start to
    the next, or each restart would open a new run again.
    """
    import socket

    if host is None:
        try:
            host = socket.gethostname()
        except OSError:
            host = ""
    host = (host or "").strip().replace("\n", "").replace("\r", "")[:128]
    caps: dict = {"host": host} if host else {}
    if drain:
        caps["drain"] = drain
    if scope:
        # GRPH-2284. What this run drains, declared by EVERY `until` — a one-off run as
        # well as a service. `drain` above is a service's promise to come back and stays
        # service-only; `scope` is only "I am working this PRD or line right now", which a
        # review-ready watcher reads so it never starts a reviewer that races this run.
        caps["scope"] = scope
    return caps


def run_scope(prd: str | None = None, line: str | None = None,
              drain: str | None = None) -> dict | None:
    """`{"prd": key}` or `{"line": key}` for `registration_capabilities` (GRPH-2284), or
    `{"drain": record}` for a `--drain` run (GRPH-2398).

    `--line` with no value drains the project's one maintenance line, whose key this process
    does not know; it declares `"*"`, which a reader takes as "the line".

    A `--drain` run declares the drain RECORD it serves (its id or name) and no scope list:
    the review watcher reads the record's scopes from `fleet_status.drains` every cycle
    (`watcher.DRAIN_RECORD`), so a PRD added a minute ago is covered with nothing here to
    keep in step. Declaring nothing would leave every scope of the drain uncovered, and the
    watcher would start reviewers that race the drain's own.
    """
    if prd:
        return {"prd": prd}
    if line is not None:
        return {"line": line or "*"}
    if drain:
        return {watcher_mod.DRAIN_RECORD: drain}
    return None


def _identify(planner: Graphban, repo: Path, adapter: str = "",
              wave: Wave | None = None, prd: str | None = None,
              line: str | None = None, drain_record: str | None = None) -> dict:
    """Register this process. A key that cannot mint is refused here, not after a wave.

    When the wave names entitlements the supervisor declares them too (GRPH-1258): the
    ledger accepts an event only from an agent that declared the id. A plan without capacity
    routing refuses the declaration with 402; the wave then registers plain and reports
    nothing, exactly as S1 does.
    """
    label = f"gbfleet until ({adapter})" if adapter else "gbfleet until"
    ids = sorted({i for v in (wave.entitlements if wave else {}).values() for i in v})
    # GRPH-1649: a service says so, with its interval, on the registration the server keeps.
    drain = service_drain(prd)
    caps = registration_capabilities(drain, scope=run_scope(prd, line, drain_record))
    extra = {"capabilities": caps} if caps else {}
    try:
        try:
            payload = planner.call(
                "register_agent",
                label=label,
                role_hint="planner",
                worktree=str(repo),
                **({"entitlements": ids} if ids else {}),
                **extra,
            )
        except ToolFailed as exc:
            if not ids or exc.code != "quota_exceeded":
                raise
            wave.entitlements = {}
            observe.emit("ledger_off", detail=f"capacity routing is not on this plan: {exc}")
            payload = planner.call(
                "register_agent",
                label=label,
                role_hint="planner",
                worktree=str(repo),
                **extra,
            )
    except NotPermitted as exc:
        raise ConfigError(str(exc)) from exc
    except ToolFailed as exc:
        raise ConfigError(f"register_agent: {exc}") from exc
    except ServerUnreachable as exc:
        raise ConfigError(f"server unreachable: {exc}") from exc

    off = set(payload.get("tools_off_limits") or [])
    if "mint_enrolment" in off:
        raise ConfigError("this key cannot mint_enrolment — until needs a planner credential")
    role = payload.get("active_role") or ""
    eligible = set(payload.get("eligible_roles") or [])
    if role != "planner" and "planner" not in eligible:
        raise ConfigError(
            f"this key is {role or 'unscoped'}, not planner — until refuses rather than "
            "widening the supervisor"
        )
    agent_id = payload.get("agent_id") or payload.get("id")
    if not agent_id:
        raise ConfigError("register_agent returned no agent_id")
    return payload


def _preflight_observations(supervisor: Graphban) -> None:
    """Refuse to start on a key the observations route refuses (GRPH-1346).

    A wave on such a key still builds, reviews and merges; it just loses every base, lease
    and PR record, one refusal at a time, and used to report `ok: true`. Checked once, before
    a seat is minted, and named by the conditions the server states.
    """
    # The probe must be a body the route validates (GRPH-1346 bounce): `item_id` is required,
    # and a body without it is 422 before the credential is ever checked. With a real kind and
    # an item no key resolves, 401/403 is the refusal and 404 "no such item" is the pass.
    # 2xx would be a pass too. Anything else means the check did not run, and a check that did
    # not run must not read as passed: refuse, saying so. An unreachable server is the other
    # checks' business, so a transport failure (no status) is left to them.
    try:
        supervisor.post_observation(**OBSERVATION_PROBE)
    except ObservationRefused as exc:
        if exc.status == 404:
            return
        if exc.status in (401, 403):
            raise ConfigError(
                "the supervisor key cannot record observations, so this wave would lose every "
                "base, lease and PR record. Recording needs the planner role among the key's "
                "roles AND either a fleet wave or a project-scoped key; at least one is "
                f"missing. Server said: {exc}"
            ) from exc
        if exc.status is None:
            return
        raise ConfigError(
            "could not tell whether the supervisor key can record observations: the "
            f"observations route answered the start-up probe with HTTP {exc.status}, not "
            f"403 or 404. Server said: {exc}"
        ) from exc


def observations_role_warning(client: Graphban) -> str:
    """A warning when this key cannot POST /api/fleet/observations, else "" (GRPH-1348).

    `until --dry-run` and `service install` print this. A real `until` run still refuses
    through `_preflight_observations` (GRPH-1346) — this does not weaken that. A transport
    failure is not a missing role, so it stays silent: warning on a down server would train
    an operator to ignore the warning that means the key.
    """
    try:
        client.post_observation(timeout=2.0, **OBSERVATION_PROBE)
    except ObservationRefused as exc:
        if exc.status in (401, 403):
            return (
                "the stored key cannot POST /api/fleet/observations, so a drain would lose "
                "every base, lease and PR record. Recording a cut needs the planner role "
                f"among the key's roles. Server said: {exc}"
            )
        return ""
    except (NotPermitted, ServerUnreachable, OSError):
        return ""
    return ""


def _item_brief(client, item_id: str | None) -> dict | None:
    """Capabilities, spend and mix counts for this item, when the planner can read it.

    Failures are silence: resolving without capabilities is the pre-S2 path, not a crash.
    Mix MUST come from this per-spawn read, not from fleet_status at launch: that payload
    is frozen for the process and a 20-child wave would keep picking the same under-target
    harness.
    """
    if not item_id or client is None:
        return None
    try:
        details = client.call("get_item_details", id=item_id)
    except Exception:  # noqa: BLE001
        return None
    brief = details.get("brief") if isinstance(details, dict) else None
    return brief if isinstance(brief, dict) else None


def _skip_exhausted(wave: Wave, check):
    """Wrap an `installed` checker so adapters the wave stopped walking resolve to nothing."""
    def wrapped(row):
        if row.harness in wave.vendor_out:
            return False, f"exhausted: {wave.vendor_out[row.harness]}"[:160]
        if wave.adapters.is_dead(row.harness):
            return False, f"dead: {wave.adapters.dead[row.harness]}"[:160]
        return check(row)
    return wrapped


def _live_lane(wave: Wave, chosen: tuple[str, str], factory, *, adapter: str,
               tiers: TierTable | None, launch_for, launch_factory):
    """`(factory, chosen)` on an adapter this run has not called dead, or None (GRPH-2118).

    `chosen` itself when it is alive. Otherwise the first other configured lane that is:
    the `--tier` lanes in name order, then the run's own `--adapter`. A build child and a
    review child fall back the same way — the other tier's adapter is still an adapter the
    operator configured for this drain, and a worker seat builds and reviews alike.
    """
    if not wave.adapters.is_dead(chosen[0]):
        return factory, chosen
    if tiers is not None and launch_for is not None:
        for _name, lane in sorted(tiers.lanes.items()):
            if lane.adapter and not wave.adapters.is_dead(lane.adapter):
                return (launch_for(lane.adapter, lane.model, **lane.launch_kwargs()),
                        (lane.adapter, lane.model, lane.effort))
    if adapter and not wave.adapters.is_dead(adapter):
        return launch_factory, (adapter, "")
    return None


def _effort_of(chosen: tuple) -> str:
    """The effort a `chosen` cell runs at: `(adapter, model, effort)`, or "" for a 2-tuple
    (GRPH-2338). A cell's effort rides with it so the launch and the attempt record agree."""
    return chosen[2] if len(chosen) > 2 else ""


def _fall_back(wave: Wave, chosen: tuple[str, str], picked: tuple[str, str], item: str) -> None:
    if picked[0] != chosen[0]:
        observe.emit("adapter_fallback", item=item or "", detail=(
            f"{chosen[0]} is dead this run ({wave.adapters.dead.get(chosen[0], '')}); "
            f"spawning on {picked[0]}"))


def notify_adapter_dead(planner: Graphban, wave: Wave, prd: str | None, *,
                        on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """A `stalled` notice naming every adapter this run called dead (GRPH-2118).

    Recorded for `gbfleet service status` whenever this runs as a service — a `--line`
    drain included, which has no PRD to post against — and posted to the server when the
    run has a PRD. Each dead adapter is one open row, reason = the adapter and the last line
    its child printed, so the status reads `adapter: qwen-code: [API Error: 403 ...]`.
    """
    dead = dict(wave.adapters.dead)
    if not dead:
        return None
    open_items = [{"item": "adapter", "reason": why} for _name, why in sorted(dead.items())]
    drain = service_drain(prd)
    if prd:
        # Deduped by the server, as `notify_outcome` is: a service restarts `until` every
        # poll, and a still-dead adapter must not fire the operator's hook every cycle.
        try:
            got = planner.post_drain_notice(prd=prd, outcome=outcome_mod.STALLED,
                                            open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            observe.emit("drain_notice_failed", detail=str(exc))
            return None
        if not got.get("changed"):
            return None
    elif drain is not None:
        # A `--line` drain has no PRD to post against: the service's last recorded notice
        # is the dedupe. The same stall again is not a new notice.
        from . import service as service_mod

        last = service_mod.last_notice(drain["service"]) or {}
        if last.get("outcome") == outcome_mod.STALLED and last.get("open") == open_items:
            return None
    notice = {"prd": prd or None, "outcome": outcome_mod.STALLED, "open": open_items,
              "reason": "; ".join(why for _name, why in sorted(dead.items())),
              "sent_at": datetime.now(timezone.utc).isoformat()}
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


def _records_for(wave: Wave, adapter: str, matrix) -> list:
    """The stored records an adapter can launch: vendor text naming the adapter or its row's vendor."""
    names = {adapter}
    if matrix is not None:
        names |= {r.vendor for r in matrix.rows if r.harness == adapter}
    return [r for r in wave.records if r.vendor in names]


#: Capacity-routing rungs (PRD-62 D6), aligned with `routing.rank` — not the matrix score.
_ENTITLEMENT_LADDER = ("subscription", "api_key", "local")
_ENTITLEMENT_USABLE = frozenset({"available", "unknown"})


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _rung_of(kind: str) -> str:
    return "api_key" if kind == "cloud" else kind


def _adapter_vendors(adapter: str, matrix) -> set[str]:
    names = {adapter}
    if matrix is not None:
        names |= {r.vendor for r in matrix.rows if r.harness == adapter}
    return names


def _refresh_entitlement_registry(planner: Graphban, wave: Wave) -> None:
    """Read org headroom once when the wave declared entitlements (GRPH-1479)."""
    if wave.ledger_off or not wave.entitlements:
        wave.entitlement_registry = {}
        return
    try:
        got = planner.call("list_entitlements")
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        wave.entitlement_registry = {}
        observe.emit("ledger_off", detail=f"entitlement registry unreadable: {exc}")
        return
    rows = got.get("entitlements") if isinstance(got, dict) else None
    wave.entitlement_registry = ({r["id"]: r for r in rows} if isinstance(rows, list) else {})


def _ledger_row_for_record(record, adapter: str, matrix, wave: Wave) -> dict | None:
    """The org entitlement a local record launches on, when the registry can name one."""
    registry = wave.entitlement_registry
    if not registry:
        return None
    declared = set(wave.entitlements.get(adapter, ()))
    vendors = _adapter_vendors(adapter, matrix)
    vendors.add(record.vendor)
    best: tuple[int, str, dict] | None = None
    for eid, row in registry.items():
        if declared and eid not in declared:
            continue
        kind = _rung_of(row.get("kind") or "")
        if kind != record.kind:
            continue
        vendor = row.get("vendor") or ""
        if vendor not in vendors and record.vendor not in (vendor, adapter):
            continue
        if record.kind == "api_key" and row.get("secret_ref") and row["secret_ref"] != record.handle:
            continue
        rank = 0 if eid == record.name else 1
        pick = (rank, eid, row)
        if best is None or pick[:2] < best[:2]:
            best = pick
    return best[2] if best else None


def _budget_spent_row(row: dict) -> bool:
    """An api_key whose stated token_budget is met by spend the registry reports."""
    budget = row.get("token_budget")
    if budget is None or row.get("kind") not in ("api_key", "cloud"):
        return False
    spend = ((row.get("headroom") or {}).get("spend") or {}).get("tokens")
    return isinstance(spend, int) and spend >= budget


def _record_sort_key(record, adapter: str, matrix, wave: Wave, file_index: int):
    """Sort key mirroring `routing.rank` among local records: available, rung, reset, file."""
    row = _ledger_row_for_record(record, adapter, matrix, wave)
    far = datetime.max.replace(tzinfo=timezone.utc)
    if row is None:
        return (1, len(_ENTITLEMENT_LADDER), far, file_index)
    state = (row.get("headroom") or {}).get("state") or "unknown"
    if state not in _ENTITLEMENT_USABLE or _budget_spent_row(row):
        return None
    rung = _rung_of(row.get("kind") or "")
    rung_rank = (_ENTITLEMENT_LADDER.index(rung) if rung in _ENTITLEMENT_LADDER
                 else len(_ENTITLEMENT_LADDER))
    raw = row.get("next_reset_at")
    reset = far
    if raw:
        try:
            reset = _aware(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
        except ValueError:
            reset = far
    return (state != "available", rung_rank, reset, file_index)


def _ordered_records(candidates: list, adapter: str, matrix, wave: Wave) -> list:
    """Records not exhausted this wave, best headroom first; file order when the registry is off."""
    if not wave.entitlement_registry or wave.ledger_off:
        return list(candidates)
    file_at = {rec.name: i for i, rec in enumerate(candidates)}
    keyed = []
    for rec in candidates:
        key = _record_sort_key(rec, adapter, matrix, wave, file_at[rec.name])
        if key is not None:
            keyed.append((key, rec))
    keyed.sort(key=lambda pair: pair[0])
    return [rec for _, rec in keyed]


def _next_record(wave: Wave, adapter: str, matrix):
    """(record, registered): the next record for `adapter` not yet exhausted this wave.

    With capacity routing on, prefers an available entitlement whose stated reset is soonest,
    then unknown, then the next ladder rung (`routing.rank`). Without a registry, file order.

    `registered` False means this machine holds no record for the adapter, and the launch is
    the default login as it always was. True with no record means every one is spent.
    """
    held = _records_for(wave, adapter, matrix)
    candidates = [rec for rec in held if rec.name not in wave.exhausted]
    ordered = _ordered_records(candidates, adapter, matrix, wave)
    if ordered:
        return ordered[0], True
    return None, bool(held)


def _mark_exhausted(wave: Wave, exc: VendorLimit, chosen: str, record=None) -> None:
    adapter = chosen or exc.adapter
    key = record.name if record is not None else adapter
    # The vendor's words exactly as printed. The reset clause is not parsed into a time.
    wave.exhausted.setdefault(key, {
        "entitlement": record.name if record is not None else "",
        "adapter": adapter,
        "vendor": record.vendor if record is not None else adapter,
        "said": exc.said, "seen_at": int(time.time()),
    })


def _selecting(factory, record):
    """A factory whose refusal to select `record` is a launch failure, not a crash.

    `select_entitlement` raises before any process exists. Surfacing it as `LaunchFailed`
    lets `_start` reap the worktree and record the refusal; the default login is never used.
    """
    def wrapped(*args, **kwargs):
        try:
            return factory(*args, **kwargs)
        except AdapterError as exc:
            raise LaunchFailed(f"entitlement {record.name!r} refused at launch: {exc}") from exc
    return wrapped


def _capacity_detail(wave: Wave, last: str) -> str:
    names = ", ".join(sorted(wave.exhausted)) or "none recorded"
    return f"no entitlement with headroom is left (exhausted: {names}). {last}"


def _report_capacity_utilization(planner: Graphban, wave: Wave) -> None:
    """Best-effort planner report when a wave ends on `capacity` (GRPH-1480)."""
    if wave.ledger_off:
        return
    agent_id = getattr(wave, "planner_agent_id", None)
    if not agent_id:
        return
    deferred = list(getattr(wave, "deferred_to_reset", None) or [])
    try:
        planner.call("report_utilization", kind="wave_ended_capacity", count=1,
                     agent_id=agent_id)
        if deferred:
            planner.call("report_utilization", kind="item_deferred_reset",
                         count=len(deferred), agent_id=agent_id)
    except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
        observe.emit("utilization_off", detail=str(exc))


def _loop(
    wave: Wave,
    children: list[Child],
    occupied: set[str],
    persist: Callable[[], None],
    repo: Path,
    workspace: Path,
    wave_name: str,
    api_key: str,
    server: str,
    launch_factory: LaunchFactory,
    planner: Graphban,
    supervisor: Graphban,
    identity: dict,
    pool: list[Seat],
    limits: Limits,
    poll: float,
    sleep: Callable[[float], None],
    debug: bool,
    *,
    empty_ticks: int,
    mint_tries: int,
    mint_budget: float,
    minted_start: int,
    request: str | None = None,
    prd: str | None = None,
    line: str | None = None,
    budget: int | None = None,
    shared: dict | None = None,
    tiers: TierTable | None = None,
    launch_for: Callable[..., LaunchFactory] | None = None,
    matrix: "matrix_mod.Matrix | None" = None,
    adapter: str = "",
    merge: bool = False,
    wave_base: "WaveBase | None" = None,
    acknowledge_reach: set[str] | None = None,
    verified_merges: Path | None = None,
    on_notice: Callable[[dict], None] | None = None,
    drain: "DrainView | None" = None,
    progress: dict | None = None,
) -> Report:
    from .mcp import _runner_up, read_preferences
    profile, policy, pref_note, measured, cap_measured, tier_map = read_preferences(supervisor)
    observe.emit("preferences", detail=pref_note)
    # GRPH-1003: this deployment's tier map layers onto the packaged matrix at WAVE START, on
    # the fleet_status call already made — not per spawn, and not inferred from the wheel. Only
    # when a matrix was handed in: `matrix=None` means "no matrix resolution, --tier only", and
    # loading one here would quietly give this run a resolver its caller did not ask for.
    # An unreachable server is already spelled out in pref_note, and what this wave then routes
    # on is the packaged matrix — reported, not read as "no override".
    if matrix is not None:
        matrix, tier_notes = tier_map.apply(matrix)
        for note in tier_notes:
            observe.emit("preferences", detail=note)
    agent_id = str(identity.get("agent_id") or identity.get("id"))
    empty = 0
    delegated: set[str] = set()
    # GRPH-1753. Items whose spawn raised this pass. Skipped until the pass is
    # exhausted so the next item can start; cleared so the next pass retries.
    # Not `delegated`: marking them delegated hides them until the process
    # restarts, and the restart is what the open row then refuses.
    cooled: set[str] = set()
    # GRPH-2349. The cooled items whose spawn failed on something transient (origin did
    # not answer). Uncooled at the end of the next exhausted pass whether or not a child
    # is live: clearing `cooled` only when nothing was live kept such an item out of a
    # busy drain for the rest of the run, and only a restart offered it again.
    retry: set[str] = set()
    # GRPH-P118: an `s` delegation on a machine with no S cell runs as frontier, said once.
    s_fallback_said = False
    fail_rounds = 0
    # GRPH-1315: which child each delegated item was handed to. `delegated` stops THIS loop
    # offering an item while a child has it; once that child exits the server's state is the
    # answer again. Without this, a bounced item back in `next` was never offered by the
    # running loop — it read idle, and only a restart (a fresh, empty set) re-delegated it.
    owners: dict[str, object] = {}
    # GRPH-2430: the text each refused item had when the server refused it. A refused item
    # is re-read every pass and offered again once that text has changed.
    refused_text: dict[str, str] = {}
    tiers = tiers or TierTable()
    minted = minted_start
    mint_deadline = time.monotonic() + mint_budget
    mint_left = mint_tries
    review_fails = 0
    ci_stuck: list[dict] = []
    ci_logged: set[tuple[str, str, str]] = set()  # GRPH-1392: events already logged
    builder_ci_logged: set[tuple[str, str, str]] = set()  # GRPH-1708
    gone_seen: dict = {}  # GRPH-1010: review branches found gone, and when a head was seen
    review_spawned: list = []  # GRPH-1374: children this loop spawned for review rows
    # GRPH-2426. Review rows the server withholds from every reviewer, by id: (reason, read at).
    review_refused: dict[str, tuple[str, float]] = {}
    # GRPH-2426. Whether any child of this run ever claimed anything: the caller's record of
    # a fruitless pass. Written here, read by `run` once the loop returns.
    progress = progress if progress is not None else {}
    progress.setdefault("claimed", False)
    # GRPH-2428. `stopped`: items the no-progress backstop stopped, each with its wait line;
    # they get no seed and no reviewer. `items`: what this pass spawned a child for, with the
    # status the loop saw then ("" when it did not read one). `run` counts the pass from it.
    stopped: dict[str, str] = progress.setdefault("stopped", {})
    spawned_for: dict[str, str] = progress.setdefault("items", {})
    # GRPH-1919: items an exited child left `in_progress`, until they are settled.
    exited: dict[str, dict] = {}
    # GRPH-842. One gate for the whole run, not one per spawn: a child spawned seconds ago
    # is not in the kernel's numbers yet, and a fresh reading per seat cannot know that. Its
    # charges expire, so an hour-long loop does not slowly refuse everything.
    room = Headroom(limits.child_memory)
    wave.headroom_at_start = room.baseline

    # GRPH-798: the ref children are cut from, resolved once and FETCHED once. A
    # remote-tracking ref is only as fresh as the last fetch, so skipping this would measure
    # every dependency as already merged — the same absence-reads-as-clean failure the stale
    # check in `supervisor` exists to avoid, on the check built to stop it.
    if prd:
        check_scope_is_honoured(planner, prd)
    # GRPH-988: a wave that builds nothing must be able to mint seats that cannot claim.
    if limits.max_workers <= 0:
        check_review_only_is_honoured(planner)
    remote = wt_mod.remote_for(repo)
    # GRPH-847, GRPH-1012. Handed in by `run`, which resolved and FETCHED it once for the
    # whole wave. Deliberately not resolved again here: a second resolution is a second
    # answer waiting to disagree with the first, and the dependency check below, the ref
    # children are cut from, and the base a PR is proposed against at reap all have to be
    # the SAME ref. An explicit `--base` still refuses at startup when the remote does not
    # have it — that refusal now happens in `resolve_wave_base`, before the lock.
    base = wave_base.ref if wave_base is not None else ""

    def _leave(reason: str, code: int, **kw) -> Report:
        # GRPH-1401. The process is exiting, so a child that registered and holds
        # nothing must not be left for the next cycle to adopt. A child that holds
        # an item stays; its lease is the work.
        _stop_children_holding_nothing(wave, children, supervisor, planner, base)
        # GRPH-2261. A child that exited after this pass's reap and before its `live` read
        # is neither finished nor live. Reap it here so its branch is proposed.
        reap_stragglers(wave, supervisor, planner, base_branch=base)
        # GRPH-2118. A failing exit while every configured adapter is dead is the adapter's
        # doing: `review-unsigned` or `spawn_failed` would send the operator to the items.
        if code != 0 and wave.adapters.dead and _live_lane(
                wave, (adapter, ""), launch_factory, adapter=adapter, tiers=tiers,
                launch_for=launch_for, launch_factory=launch_factory) is None:
            reason = outcome_mod.ADAPTER_DEAD
        if drain is not None and reason != "config":
            # GRPH-2399. A run that stops still asks every scope, so a scope that finished
            # during this run leaves the record now, not one service restart later. Not on
            # `config`: that is a record that is gone or cannot be served.
            _scope_pass(force=True)
        return _finish(wave, reason, code, minted, planner, prd=prd, line=line,
                       on_notice=on_notice, **kw)
    # GRPH-846, GRPH-880. Built whether or not `merge` was asked for, and inert when it was not:
    # `enabled` is the flag, read once here, so the loop below has one call site and no
    # branch on it — the branch is inside, where a test can see it stay closed. `prd_id`
    # scopes candidates: an item outside this PRD is not merged unless a GRPH-798 hold
    # names it.
    # GRPH-2398. A `--drain` run names its drain record, so every host serving that record
    # asks for the same merger lease and only the one holding it lands a PR. (A `--prd` /
    # `--line` run names no drain: the server finds its scope's drain.) Without this a
    # `--drain` Merger has neither a drain nor a scope and would merge with nothing elected.
    merger = Merger(repo, planner, enabled=bool(merge), remote=remote, base=base,
                    prd_id=prd or "", line_id=line or "", agent_id=agent_id,
                    verified_path=verified_merges,
                    drain=drain.ref if drain is not None else "")
    # GRPH-2395. A `--drain` run has no `prd` and no `line`: which rows are this run's is the
    # record's answer, re-read every cycle. A one-scope run asks exactly what it asked before.
    #: item -> the scope key its seat was minted under, for the per-scope ceilings.
    seated_under: dict[str, str] = {}

    def _split(found: list[dict]) -> tuple[list[dict], list[dict]]:
        return drain.split(found) if drain is not None else _split_by_prd(found, prd, line)

    def _widened(beyond: list[dict]) -> list[dict]:
        return drain.widen(beyond) if drain is not None else _widen(beyond, prd, line)

    def _drain_args(live_now: list) -> dict:
        """What the scheduler needs from this cycle (GRPH-2396); empty for a one-scope run."""
        if drain is None:
            return {}
        # A live child whose agent id is not known yet may already hold files: until it is
        # known, every soft overlap holds (`ours=None`), never "that seat is somebody else's".
        ids = {str(c.agent_id) for c in live_now if c.agent_id}
        ours = ids if all(c.agent_id for c in live_now) else None
        seats = Counter(seated_under[item] for item, child in owners.items()
                        if item in seated_under and any(child is c for c in live_now))
        cap = _drain_capacity(room, len(live_now), wave, adapter, tiers, matrix)
        leased = host_leases.foreign(drain.leases) if host_leases is not None else None
        # GRPH-2400. This cycle's spend verdict, from the same read as the scopes: a scope
        # at its own ceiling is not seated, and after a failed read nothing is.
        return {"scopes": list(drain.scopes), "ours": ours, "live_scopes": seats,
                "capacity": cap.seats, "owner": cycle_owner,
                "spend": drain.spend.verdict(), "leased": leased}

    def _keep_host(live_now: list) -> None:
        """GRPH-2411. Declare this host on its drain and renew what its live seats build."""
        if host_leases is None:
            return
        cap = _drain_capacity(room, len(live_now), wave, adapter, tiers, matrix)
        host_leases.keep(live_now, owners, capacity=cap.seats,
                         adapters=cap.adapters or (adapter,))

    #: GRPH-2410. The scheduler's owner map for THIS cycle, made fresh after each record read:
    #: the seat count, its re-read before a mint and the delegation share one sweep.
    cycle_owner: sched.CycleOwners | None = None

    def _scope_pass(*, force: bool = False) -> list[str]:
        """GRPH-2399. Each PRD scope asked whether it is finished; the finished ones leave."""
        nonlocal cycle_owner
        if drain is None or drain.error:
            return []
        live_now = [c for c in children if c.running]
        seated = {seated_under[item] for item, child in owners.items()
                  if item in seated_under and any(child is c for c in live_now)}
        merging = set(getattr(merger, "watching", {}) or {}) if merger.enabled else set()
        left = drain_scope_pass(planner, drain, wave, drain.watch, seated=seated,
                                merging=merging, on_notice=on_notice, force=force,
                                agent_id=agent_id)
        if left:
            merger.scopes = (drain.keys("prd"), drain.keys("line"))
            # The cycle's owner map (GRPH-2410) was made for the scopes the record had when
            # this cycle read it. One that just left is seated no more, in this cycle too: a
            # map still naming its items would hand one to `_delegate_next` as a member of
            # a cluster it shares with a scope that stays.
            cycle_owner = sched.CycleOwners(drain.scopes)
        return left

    if drain is not None:
        merger.scopes = (drain.keys("prd"), drain.keys("line"))
    # GRPH-2411 (P122 "Outposts"). A `--drain` run is one of possibly several hosts attached to
    # its record: it leases each cluster from the server before it seats it, and declares its
    # capacity, adapters and seats every cycle, renewing the leases its live seats still build.
    host_leases = (heartbeat_mod.DrainLeases(
        planner, drain=drain.ref, agent_id=agent_id,
        host=str(registration_capabilities(None).get("host") or ""),
        tip=heartbeat_mod.remote_tip(repo))
        # A stand-in client with no REST surface (the in-process test fakes) has nothing to
        # lease from; every real `Graphban` has the method, so a real drain never skips it.
        if drain is not None and callable(getattr(planner, "post_cluster_lease", None))
        else None)
    # Items the GRPH-798 check HELD, with the finished dependencies they wait on. A merge
    # changes the answer, so these are lifted out of `delegated` when one lands.
    held: dict[str, list[str]] = {}
    # GRPH-950: holds are blockers on the server, so they outlive the wave that wrote them.
    _resume_holds(planner, held, delegated, repo, base, prd=prd)
    quiet = _quiet_prd(planner, prd, merger, wave, _leave)
    if quiet is not None:
        return quiet
    rechecked = time.monotonic()

    def next_candidate(seed: str, want: str):
        """The next matrix winner for `want`, exhausted adapters skipped; None when none is left."""
        if not (want and want not in tiers.lanes and launch_for is not None
                and matrix is not None):
            return None
        brief = _item_brief(planner, seed)
        res = matrix.resolve(tier=want, profile=profile, policy=policy,
                             measured=measured,
                             installed=_skip_exhausted(wave, matrix_mod.installed_checker()),
                             capabilities=(brief or {}).get("capabilities"),
                             cap_measured=cap_measured,
                             spend=(brief or {}).get("spend"),
                             mix=(brief or {}).get("mix"))
        if res.winner is None:
            observe.emit("resolve_refused", item=seed, detail=res.refused)
            return None
        explained = res.explain()
        observe.emit("resolved", item=seed, **{k: v for k, v in explained.items() if k in ("winner", "dropped", "eligible", "profile", "stages", "capabilities")})
        wave.resolutions.append({"item": seed, **{k: explained[k] for k in
                                                  ("winner", "dropped", "stages",
                                                   "capabilities", "profile")
                                                  if k in explained}})
        return (launch_for(res.winner.harness, res.winner.model,
                           **matrix_mod.cell_launch(res.winner.effort)),
                (res.winner.harness, res.winner.model, res.winner.effort))

    def _record_spawn_failed(seed: str, exc: BaseException) -> None:
        """One spawn exception, class and message, on the summary and the log."""
        text = str(exc).strip()
        # ConfigError is how `_spawn_one` re-raises a failure `_start` already
        # named (`UnrenderableSeat: ...`). Prefixing ConfigError would hide that.
        if not isinstance(exc, ConfigError) and type(exc).__name__ not in text:
            text = f"{type(exc).__name__}: {text}"
        line = f"{seed}: {text}" if seed else text
        wave.spawn_failed.append(line)
        observe.emit("spawn_failed", item=seed or "", detail=line,
                     error=type(exc).__name__)

    def _note_left(seed: str, exc: BaseException) -> None:
        """GRPH-2349. A failure that will repeat, said once per item per run."""
        left = getattr(wave, "spawn_left", None)
        if left is None:
            left = {}
            wave.spawn_left = left
        if not seed or seed in left:
            return
        why = str(exc).strip() or type(exc).__name__
        left[seed] = why
        observe.emit("spawn_left", item=seed,
                     detail=f"{seed}: not retried while other work runs: {why}")

    def _withdraw_spawn(seed: str, tier: str) -> None:
        """Close the delegation this pass opened. A failure here must not kill the run."""
        if not seed:
            return
        try:
            planner.call(
                "delegate", id=seed, lane="backend", tier=tier or "cheap",
                agent_id=agent_id, withdraw=True,
            )
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("withdraw_failed", item=seed, detail=str(exc))

    def failover(seat, seed, want, factory, chosen):
        """GRPH-1247, GRPH-1372. Spawn; on a vendor limit, take the next record or vendor.

        The retry is a new process on the SAME seat — the child never registered, so the
        enrolment was not consumed and no second one is minted. The failed process and its
        worktree are reaped by `_start`. The first limit on a vendor may try one other record
        on it; the second stops the walk, the vendor is excluded and the matrix resolves again.
        Ends the wave with `capacity` (not `cap`, not `vendor_limit`) when nothing is left.
        """
        while True:
            mark = (len(wave.failures), len(wave.unredeemed), wave.unused_seats)
            exc: VendorLimit | None = None
            seat = replace(seat, entitlements=tuple(wave.entitlements.get(chosen[0], ())))
            record, registered = _next_record(wave, chosen[0], matrix)
            if chosen[0] and chosen[0] not in wave.vendors_tried:
                wave.vendors_tried.append(chosen[0])
            if chosen[0] in wave.vendor_out or (registered and record is None):
                said = wave.vendor_out.get(chosen[0]) or next(
                    (e["said"] for e in wave.exhausted.values() if e["adapter"] == chosen[0]), "")
                wave.vendor_out.setdefault(chosen[0], said)
                exc = VendorLimit(f"adapter {chosen[0]!r} is exhausted this wave: {said}",
                                  adapter=chosen[0], said=said)
            else:
                launching = factory
                if record is not None and launch_for is None:
                    raise ConfigError(
                        f"entitlement {record.name!r} is registered for {chosen[0]!r}, and this "
                        "wave has no adapter factory to select its handle; refusing rather "
                        "than starting the default login")
                if record is not None:
                    # The record's handle is selected, or the launch is refused. A record
                    # never launches as the default login.
                    launching = _selecting(
                        launch_for(chosen[0], chosen[1], entitlement=record,
                                   **matrix_mod.cell_launch(_effort_of(chosen))), record)
                try:
                    before = len(children)
                    _spawn_one(
                        wave, children, occupied, persist, seat, launching,
                        repo, workspace, wave_name, supervisor, limits, planner, debug,
                        base=base, ledger=planner,
                    )
                    if seed and len(children) > before:
                        child = children[-1]
                        detail = _bound_claim_detail(child, seed, seat)
                        if detail:
                            # GRPH-1292. Delegate succeeded and the child registered, but
                            # the seat did not claim the item (pin, hold, scope). Logging
                            # it as delegated left the item next with nobody on it.
                            observe.emit("bound_claim_refused", item=seed, detail=detail)
                            _note_refused(wave, seed, detail)
                            _remember_refused(wave, seed, detail, "bound_claim_refused")
                            stop(child, Reason.ASKED)
                            _withdraw_spawn(seed, want or "cheap")
                            if _bound_refusal_retries(child.assigned):
                                delegated.discard(seed)
                            return "unstaffed"
                        owners[seed] = child
                        _forget_refused(wave, seed)
                        # GRPH-1849. Present only when this seed jumped a backlog member.
                        # An absent reason is the old walk: first ready member by id.
                        jumped = flags.get("delegated_reason")
                        observe.emit(
                            "delegated", item=seed, tier=want or "",
                            bound=bool(seat.item),
                            **({"reason": jumped} if jumped else {}),
                        )
                    if chosen[0] and chosen[0] not in wave.vendors_launched:
                        wave.vendors_launched.append(chosen[0])
                    return "spawned"
                except VendorLimit as caught:
                    exc = caught
                    _mark_exhausted(wave, caught, chosen[0], record)
                    hits = wave.vendor_limits.get(chosen[0], 0) + 1
                    wave.vendor_limits[chosen[0]] = hits
                    left, _ = _next_record(wave, chosen[0], matrix)
                    if hits >= 2 or left is None:
                        # The second limit means it is still in force for a new process —
                        # including when the second handle is the same login.
                        wave.vendor_out[chosen[0]] = caught.said
                    else:
                        del wave.failures[mark[0]:]
                        del wave.unredeemed[mark[1]:]
                        wave.unused_seats = mark[2]
                        observe.emit("failover", item=seed,
                                     detail=f"{record.name if record else chosen[0]} exhausted; "
                                            f"continuing on {left.name} ({chosen[0]})")
                        continue
                except (ToolFailed, ServerUnreachable, NotPermitted):
                    # A server error stops the wave (`server_error`, one FAILED line).
                    # Cooling the item would hide that and keep spawning.
                    raise
                except ResumeBlocked as blocked:
                    # GRPH-1785. The item's branch is held by a worktree this drain
                    # will not take, and the child was not started on any other
                    # branch. Withdraw the delegation opened this pass so the item
                    # stays claimable. Cooling only skips it for this pass, so the
                    # loop does not spin on the same checkout.
                    observe.emit(
                        "resume_blocked",
                        item=blocked.item or seed,
                        worktree=blocked.worktree,
                        branch=blocked.branch,
                    )
                    # GRPH-2031. On the spawn_failed record too, so a cycle that ends
                    # on it names the item and the holder, not a bare "spawn_failed".
                    blocked_line = (
                        f"{blocked.item or seed}: resume_blocked: {blocked.branch} is held "
                        f"by {blocked.worktree or 'an unknown checkout'}"
                    )
                    if blocked_line in wave.spawn_failed:
                        wave.spawn_failed.remove(blocked_line)
                    wave.spawn_failed.append(blocked_line)
                    if seed:
                        _withdraw_spawn(seed, want or "cheap")
                        cooled.add(seed)
                        delegated.discard(seed)
                    return "failed"
                except SlotStall as stall:
                    # GRPH-2234. Said once per process, with the counts, not as a
                    # ConfigError on every cycle. The delegation is withdrawn and the
                    # item cooled exactly as for any failed spawn.
                    _note_slot_stall(wave, stall)
                    if seed:
                        _withdraw_spawn(seed, want or "cheap")
                        cooled.add(seed)
                        delegated.discard(seed)
                    return "failed"
                except Exception as exc:
                    # GRPH-1753. One item's spawn failure is not the wave's death.
                    # Withdraw the delegation this pass opened and cool the item so
                    # the next one can start. The same failure on every pass is what
                    # ends the run, as `spawn_failed`, not an unhandled traceback.
                    _record_spawn_failed(seed, exc)
                    if seed:
                        _withdraw_spawn(seed, want or "cheap")
                        cooled.add(seed)
                        delegated.discard(seed)
                        if isinstance(exc, SpawnTransient):
                            retry.add(seed)
                        else:
                            retry.discard(seed)
                            _note_left(seed, exc)
                    return "failed"
            nxt = next_candidate(seed, want)
            if nxt is None:
                wave.reason = "capacity"
                bucket = getattr(wave, "deferred_to_reset", None)
                if bucket is None:
                    wave.deferred_to_reset = []
                    bucket = wave.deferred_to_reset
                if seed not in bucket:
                    bucket.append(seed)
                raise CapError("capacity", _capacity_detail(wave, str(exc))) from exc
            # The failed attempt is superseded by the retry, not a second failure.
            del wave.failures[mark[0]:]
            del wave.unredeemed[mark[1]:]
            wave.unused_seats = mark[2]
            prev = chosen[0]
            factory, chosen = nxt
            seat = replace(seat, declare=matrix_mod.declaration(
                chosen[0], chosen[1], want or None, matrix, effort=_effort_of(chosen)))
            observe.emit("failover", item=seed,
                         detail=f"{prev} exhausted; continuing on {chosen[0]}")

    # GRPH-2263: why the bench is still closed, logged once per distinct reason this run.
    bench_wait = _BenchWait()
    prune_state: dict = {}
    while True:
        # GRPH-1786. A pass that is still running is not a silence, even when it has
        # nothing new to log. A pass blocked inside the next call never reaches here.
        observe.touch_loop()
        if drain is not None:
            # GRPH-2395. The record is read at the START of every cycle, before anything is
            # reaped, classified or seated against it: a scope a planner added since the
            # last cycle is seated in this one, and a removed scope is seated no more.
            try:
                changed = drain.refresh(planner)
            except ConfigError as exc:
                # The drain was deleted, or the server stopped serving the record. Not an
                # outage: stop, saying so, with the children handled as on any exit.
                wave.reason = "config"
                gone = _leave("config", 2)
                gone.ok, gone.reason, gone.exit, gone.detail = False, "config", 2, str(exc)
                return gone
            if changed:
                observe.emit("drain", detail=drain.sentence())
            merger.scopes = (drain.keys("prd"), drain.keys("line"))
            # GRPH-2410. Never carried from the last cycle: a moved item or an added scope
            # is read afresh here, once.
            cycle_owner = sched.CycleOwners(drain.scopes)
        # GRPH-2234. Before anything this cycle can spawn, so the slot search counts
        # only branches that are still live.
        _prune_wave_slots(wave, repo, wave_name, base, prune_state)
        # GRPH-1056. This loop IS the supervisor working. An `mcp` that merely stays
        # up does not touch, and past the idle threshold the next `hold` stops it.
        # Touching here is what keeps a long drain from being read as that.
        if wave.lock is not None:
            wave.lock.touch()
        # GRPH-869: planner, not supervisor. `watch_tick` → `_reap_exited` → `_publish`
        # → `propose_branch` → `update_item`. The supervisor allowlist is two reads;
        # `update_item` is on the planner. Passing supervisor here opened the PR and
        # then logged "PR opened but not recorded" on every item.
        watch_tick(wave, children, limits, planner, debug=debug, persist=persist,
                   base_branch=base, scope_prd=prd)
        # GRPH-834: checked HERE, right after the tick that reads the exit records, and before
        # anything else this pass can spawn. `_cap_children` guards `--max-children` at the
        # spawn site, and that is the wrong shape for a budget: a wave whose last child has
        # already blown the cap should stop even if this pass was never going to spawn.
        #
        # The wave FINISHES rather than aborting — running children are left to their own
        # ends. Killing them would spend the tokens and throw away the work, which is the one
        # outcome worse than going over.
        if (crossed := spend_mod.over(wave.spend, budget)):
            observe.emit("budget", detail=crossed)
            raise CapError("budget", crossed)
        if drain is not None and not drain.error:
            # GRPH-2400. The shared cap, read at the top of this cycle with the record. Every
            # scope stops, the ones under their own ceiling included, and a reviewer's seat is
            # a seat: nothing more is minted. Like `--budget`, the drain FINISHES — the
            # CapError path waits for the running seats, whose spend still counts. (A failed
            # read is `drain.error`'s branch below: it waits and reads again.)
            _spend_cap_reached(drain)
        if not progress["claimed"] and any(
                _has_claimed(c) or getattr(c, "ever_held", None) for c in children):
            progress["claimed"] = True
        finished = [c for c in children if not c.running]
        if finished:
            # S6 (PRD-39 D-i): re-keyed off the fact it measures — a child exited
            # and there are still unheld review rows. Not off a role.
            try:
                rows_for_reap, beyond = _split(_review_rows(planner))
                if _staff_every_row(planner):
                    rows_for_reap = rows_for_reap + _widened(beyond)
            except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
                watchdog_mod.current.retry("review_rows(reap)", exc)
                rows_for_reap = []
            unheld_at_reap = [r for r in rows_for_reap
                              if not review_held(r) and not review_hold_withheld(r)
                              and str(r.get("id")) not in stopped]
            for child in finished:
                if child.agent_id is None and wave.adapters.is_dead(child.adapter):
                    # GRPH-2118. Its adapter is dead, not the review: the streak that killed
                    # it is not reviewers failing. The next reviewer starts on a fallback
                    # lane, or `_leave` exits naming the adapter.
                    review_fails = 0
                elif unheld_at_reap and not child.held_items:
                    review_fails += 1
                elif child.held_items:
                    review_fails = 0
            # READ THE EXIT RECORD BEFORE DROPPING THE CHILD (GRPH-834). `watch_tick` reports
            # exits, but it ran a few lines up — a child that exited in between is in
            # `finished` and was never reported, and the line below removes it from `children`
            # so no later pass can ever see it. Found by the spend summary coming back empty on
            # a wave that plainly spent something; the same window was silently losing the
            # PRD-38 attempt row for that child, which is the more expensive half.
            #
            # Idempotent: `child.reported` makes a second pass a no-op, so the common case
            # where `watch_tick` already reported the child costs nothing.
            _report_exits(finished, supervisor, wave, ledger=planner)
            _reap_all(wave, finished, client=planner, base_branch=base)
            _track_exits(exited, finished)
            _release_delegated(delegated, owners, finished, held)
            children[:] = [c for c in children if c.running]
            persist()
            if any("handoff-failed" in f for f in wave.failures):
                wave.reason = "handoff-failed"
                reap_stragglers(wave, supervisor, planner, base_branch=base)
                return _finish(wave, "handoff-failed", 1, minted, planner, prd=prd, line=line)

        live = [c for c in children if c.running]
        wd = watchdog_mod.current
        wd.check(bool(live))
        # GRPH-1401. A running process is not a lease. `busy` is a non-stale build
        # lease, or a live child that currently holds an item. The unreachable
        # branch below still treats any live process as "not empty": a missed read
        # must not look like a clear backlog.
        busy = _idle_blocked(supervisor, live)
        if drain is not None and drain.error:
            # GRPH-2395. This cycle's read of the record failed. Nothing new is seated on
            # scopes nobody confirmed, and an unread record is not an empty one: with work
            # in flight the loop waits and reads again; with none it exits saying what it
            # could not read, never `idle`.
            wd.retry("drain record", ServerUnreachable(drain.error))
            if live or busy:
                sleep(poll)
                continue
            raise CapError(
                "server_unreachable",
                f"the drain record {drain.ref!r} could not be read: {drain.error}")
        if drain is not None:
            # GRPH-2399. A finished scope leaves while the run goes on for the others.
            _scope_pass()
        try:
            # GRPH-1188: with `--prd`, only this PRD's review rows can trigger a spawn or fail
            # the run. The reviewer seat minted below is PRD-scoped and cannot claim any other
            # row, so a project-wide trigger spawned children that could only exit, and ended
            # the run `review-unsigned` over an item it was never able to review.
            staff_all = _staff_every_row(planner)
            rows, rows_outside = _split(_review_rows(planner))
            if staff_all:
                # GRPH-1273, narrowed by GRPH-1697: other PRDs' rows are this run's to staff;
                # line rows and rows with neither scope never are, and a line run never widens.
                extra = _widened(rows_outside)
                rows = rows + extra
                rows_outside = [r for r in rows_outside if r not in extra]
                staff_all = staff_all and not line
            # GRPH-1843. An empty branch cannot open a PR. Release it before this
            # cycle reads collision again, so its areas are not held for the poll.
            rows = _release_empty_branches(planner, rows, repo, base, agent_id)
            # GRPH-1010. A merged PR's branch is deleted, and a reviewer handed it can only
            # report it unreadable. Taken out of what can spawn a reviewer unless its merge
            # commit is in the base, in which case that commit is what gets reviewed.
            rows, gone_waits = _gone_branches(planner, rows, repo, base, gone_seen, agent_id)
            # GRPH-1830. A blocker on a review row, or NOT YET twice on an unchanged head: the
            # server withholds it from `claim_review`, so a reviewer spawned for it can only
            # exit holding nothing. It waits on a person and starts no review child.
            needs_person = [r for r in rows if review_needs_person(r)]
            # GRPH-2423. NOT YETs that only waited on CI hold the row too, but for CI: it
            # starts no reviewer, is not reported as a person's, and gets one again when
            # `suite_green` lands on its head and the server releases it.
            ci_held = [r for r in rows if review_held_for_ci(r)]
            rows = [r for r in rows if not review_hold_withheld(r)]
            # A person's hold names a head; a line left from an earlier head, or from a hold
            # since released, is not reported as this one's.
            held_now = {needs_person_line(r) for r in needs_person}
            wave.review_waits[:] = [w for w in wave.review_waits
                                    if not w.startswith(outcome_mod.NEEDS_PERSON)
                                    or w in held_now]
            # GRPH-2428. A row the no-progress backstop stopped waits on a person too. Its
            # blocker says so on the server; this holds when that write did not land.
            stopped_rows = [r for r in rows if str(r["id"]) in stopped]
            rows = [r for r in rows if str(r["id"]) not in stopped]
            # GRPH-2426. A row `claim_review` withholds from every reviewer for a stated
            # reason (an unfinished dependency) gets no reviewer until that reason changes.
            # It waits, named with the reason, and is not unsigned work a reviewer can move.
            withheld = _review_refused_rows(planner, rows, review_refused)
            rows = [r for r in rows if str(r["id"]) not in withheld]
            # GRPH-1409: a row whose newest refusal is a post-cooldown `pr_ci_not_green` cannot
            # be cleared by another reviewer, so it is taken out of what can spawn one.
            ci_stuck = [r for r in rows if ci_unattestable(r)]
            rows = [r for r in rows if not ci_unattestable(r)]
            # GRPH-1417: silence from a run that is still going is not "unattestable": its
            # attestation will arrive. Those rows wait; only the rest can end the wave.
            ci_pending: dict[str, str] = {}
            for r in list(ci_stuck):
                running = ci_run_in_progress(repo, r, ci_logged)
                if running:
                    ci_pending[str(r["id"])] = running
                    ci_stuck.remove(r)
            reviews = ([str(r["id"]) for r in rows + ci_stuck] + sorted(withheld)
                       + [str(r["id"]) for r in stopped_rows])
            outside = [str(r["id"]) for r in rows_outside]
            waits = _wait_ids(planner)
            for wait_line in (gone_waits + [needs_person_line(r) for r in needs_person]
                              + [withheld_line(rid, why)
                                 for rid, why in sorted(withheld.items())]
                              + [stopped[str(r["id"])] for r in stopped_rows]):
                if wait_line not in waits:
                    waits.append(wait_line)
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
            for wait_line in stopped.values():
                # A stopped build item is a wait as well: the exit is not a bare `idle`.
                if wait_line not in waits:
                    waits.append(wait_line)
            builder_ci_pending = False
            try:
                misblocked = _builder_ci_misblocked_rows(
                    planner, prd, line, inside=drain.owns if drain is not None else None)
            except ToolFailed as exc:
                raise ConfigError(f"cannot list builder CI blockers: {exc}") from exc
            waits, builder_ci_pending, _ = _apply_builder_ci_blockers(
                planner, misblocked, repo, waits, builder_ci_logged, agent_id=agent_id)
            # Listed as a wait, not as `ci_pending`: nothing here watches that CI run, so the
            # drain still ends `idle-with-waits` and the next cycle reads the released row.
            ci_held_now = {ci_held_line(r) for r in ci_held}
            wave.review_waits[:] = [w for w in wave.review_waits
                                    if CI_HELD_MARK not in w or w in ci_held_now]
            for wait_line in sorted(ci_held_now):
                if wait_line not in waits:
                    waits.append(wait_line)
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
                    observe.emit("review_waits_on_ci", detail=wait_line)
            for rid, running in ci_pending.items():
                wait_line = f"{rid}: review_waits_on_ci ({running})"
                if wait_line not in waits:
                    waits.append(wait_line)
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
                    observe.emit("review_waits_on_ci", review=rid, run=running)
        except NotPermitted as exc:
            raise ConfigError(f"cannot classify review/waits: {exc}") from exc
        except ToolFailed as exc:
            raise ConfigError(f"cannot classify review/waits: {exc}") from exc
        except ServerUnreachable as exc:
            # Unknown is not empty: leftover review must not look like idle.
            wd.retry("review/waits", exc)
            if live or busy:
                sleep(poll)
                continue
            raise CapError(
                "cap",
                f"search_items unreachable; leftover review is unknown, not empty ({exc})",
            ) from exc
        wd.progress("review/waits read")
        # GRPH-1919. An item its child left in_progress is not an empty board: it is
        # handed to review once its head is green, or named under the gate holding it.
        exit_lines, exit_ci_pending = _settle_exited(planner, exited, wave, repo, agent_id)
        for wait_line in exit_lines:
            if wait_line not in waits:
                waits.append(wait_line)

        # GRPH-846, GRPH-880. The merger discovers candidates from the attestation, not from
        # observing departures. An item already `done` with a sign_off attestation is a
        # candidate on the first tick.
        if merger.tick(wave):
            # The base moved. A hold whose dependency is done is offered again — the
            # check re-runs against the freshly fetched ref and either lets it through
            # or holds it on whatever is still missing. A dependency that is not done
            # stays held (GRPH-1605): reopen_on_red is not a merge.
            for item_id in list(held):
                rework = _dependencies_not_done(planner, item_id)
                if rework:
                    _keep_for_rework(planner, item_id, rework)
                    held[item_id] = [str(r.get("id") or "") for r in rework]
                    continue
                # The blocker goes too (GRPH-950), or the server keeps refusing an item this
                # loop has stopped refusing. The re-check below writes it back if still missing.
                _lift(planner, item_id)
                held.pop(item_id, None)
                delegated.discard(item_id)
                observe.emit("hold_lifted", item=item_id,
                             detail=f"{item_id}: a merge landed; re-checking its dependencies")
        elif held and time.monotonic() - rechecked >= HOLD_RECHECK_SECONDS:
            # Merged by somebody other than this loop — a person, or a wave without `--merge`.
            rechecked = time.monotonic()
            _recheck_holds(planner, held, delegated, repo, base)

        if wave.receipts_blocked:
            # GRPH-1648. The route refused this key outright mid-wave; every child spawned
            # from here would run unrecorded. The CapError path waits for the live ones.
            raise CapError("receipts", wave.receipts_blocked)
        _keep_host(live)
        try:
            need = _wanted_workers(planner, supervisor, live_n=len(live),
                                   max_workers=limits.max_workers, prd=prd, line=line,
                                   **_drain_args(live))
        except (ServerUnreachable, ToolFailed) as exc:
            # D-i: no new spawns while unreachable. Live children run to their lease.
            # GRPH-1813: with nobody live this is not the spawn cap. A fleet_status
            # timeout (or a tool error after the read's retries) used to exit `cap`
            # with spawned 0, which reads as the operator's own limit. Name the
            # unread roster and keep the error text. `cap` stays the exit where
            # spawned reached `--max-children`.
            wd.retry("wanted_workers", exc)
            if not live and _roster_read_failed(exc):
                wave.reason = "roster_unreadable"
                raise CapError(
                    "roster_unreadable",
                    f"fleet_status unreadable in wanted_workers: {exc}",
                )
            if not live and isinstance(exc, ServerUnreachable):
                # collision_clusters runs before fleet_status. Its timeout is the
                # same lie as the roster one: spawned is still 0, so this is not
                # `--max-children`. Name the call and keep the error.
                tool = getattr(exc, "tool", "") or "wanted_workers"
                wave.reason = "server_unreachable"
                raise CapError(
                    "server_unreachable",
                    f"{tool} unreachable in wanted_workers: {exc}",
                )
            if isinstance(exc, ToolFailed):
                raise
            sleep(poll)
            continue

        if line is not None and not prd:
            # GRPH-2263. Here, before the spawn and busy branches `continue`: a pass that skips
            # the bench for a child or a build never reaches the tick below.
            bench_wait.check(
                planner, rows=rows, live=live, need=need,
                need_past=lambda n=need: _need_past_refusals(planner, n, prd=prd, line=line,
                                                             refused=wave.delegate_refused))

        if need > 0:
            # Re-read before minting into a cluster that just filled (allocation race).
            try:
                need = _wanted_workers(planner, supervisor, live_n=len(live),
                                       max_workers=limits.max_workers, prd=prd, line=line,
                                       **_drain_args(live))
            except ServerUnreachable as exc:
                wd.retry("wanted_workers(recheck)", exc)
                sleep(poll)
                continue
            if need <= 0:
                sleep(poll)
                continue
            # Before the mint, not after it. A seat minted into a machine with no room is a
            # consumed enrolment nothing registers on, and `--mint-tries` is finite.
            if _no_room(wave, room, len(live)):
                sleep(poll)
                continue
            # PRD-36 D9: the delegation mints the BOUND seat the child will register on, so
            # the child claims the seed rather than whatever the divvy hands it. When the
            # server refused a bound seat (areas held) the delegation stands without one
            # and the seat is minted as before; when nothing was delegable, likewise.
            # GRPH-885: when _delegate_next returns None for seed, there is no delegable work
            # (all clusters are held or refused). Do NOT spawn an unbound child — that would
            # tell the child to `claim_cluster` on a neighborhood whose seed is pinned, which
            # skip-aheads the DAG. Do NOT reset `empty` either: `_wanted_workers` still
            # counts those free file-clusters, so zeroing here spun the loop forever
            # (CI cancelled the fleet suite after 6h). Count toward idle like a no-work tick.
            flags: dict = {}
            seed, code, want = _delegate_next(planner, agent_id, wave_name, delegated,
                                              request, prd, repo, base, line=line, held=held,
                                              merger=merger, bound_out=flags,
                                              live=live, owners=owners,
                                              skip=cooled | set(stopped),
                                              in_base=wave.in_base,
                                              acknowledge_reach=acknowledge_reach,
                                              leases=host_leases,
                                              refused_text=refused_text,
                                              **{k: v for k, v in _drain_args(live).items()
                                                 if k != "capacity"})
            # GRPH-2395. The scope this seed was seated under: `(prd, line)` of its seat,
            # and the key the scope's ceiling counts it against. The wave's own on a
            # one-scope run.
            seat_prd, seat_line = flags.get("bind") or (prd, line)
            if drain is not None and seed is not None:
                seated_under[seed] = str(seat_line or seat_prd or "")
            for refused_item, why in flags.get("refused", ()):
                _note_refused(wave, refused_item, why)
                _remember_refused(wave, refused_item, why, "bound_seat_refused")
            for pin_line in flags.get("pin_waits") or []:
                if pin_line not in wave.pin_waits:
                    wave.pin_waits.append(pin_line)
            if seed is not None:
                # The server accepted this item. Its pin, if any, is over.
                prefix = f"{seed}: "
                wave.pin_waits = [w for w in wave.pin_waits if not w.startswith(prefix)]
                # GRPH-P118. The delegation records `s` as asked; the child runs at the tier
                # this machine can staff. No S cell: frontier, and the drain says so once.
                want, s_notice = matrix_mod.launch_tier(want, tiers, matrix)
                if s_notice and not s_fallback_said:
                    s_fallback_said = True
                    observe.emit("s_tier_fallback", item=seed, detail=s_notice)
            if (seed is None and (cooled or flags.get("refused") or stopped)
                    and not flags.get("pinned_until")
                    and any(not review_held(r) for r in rows)
                    and not _review_busy(live, review_spawned)):
                # GRPH-2031. Every build candidate failed this pass (a resume held by
                # another checkout, say), and an unheld review row is waiting. The
                # seat the build could not use goes to that review in this cycle:
                # `need` stays above zero while the blocked item is still ready, and
                # the review branch below only spawns at `need <= 0`. Skipping to it
                # here is how one unresumable item stopped every other review.
                #
                # GRPH-2260. A row the server refused (reach, `bound_seat_refused`) is
                # the same case: it stays ready, so `_wanted_workers` keeps counting it,
                # but no seat can ever be minted for it. Counting it toward `need` here
                # left a line drain exiting `review-unsigned` every cycle over a green
                # review row it never once spawned a reviewer for.
                need = 0
            elif seed is None and cooled and not flags.get("pinned_until"):
                # Every remaining candidate already failed this pass. A live child
                # is not a failing pass — it may be the item we moved on to.
                if retry:
                    # GRPH-2349. A transient failure is offered again next cycle, live
                    # child or not, as a fresh process would. A ConfigError stays
                    # cooled while children run; the idle branch below still retries it.
                    observe.emit("spawn_retry", detail=", ".join(sorted(retry)))
                    cooled.difference_update(retry)
                    retry.clear()
                if not live:
                    fail_rounds += 1
                    if fail_rounds >= empty_ticks:
                        wave.reason = "spawn_failed"
                        report = _leave(
                            "spawn_failed", 1, review=reviews, waits=waits,
                            outside=outside)
                        report.detail = (
                            wave.spawn_failed[-1] if wave.spawn_failed else "spawn_failed")
                        return report
                    cooled.clear()
                sleep(poll)
                continue
            if seed is None and flags.get("pinned_until"):
                # GRPH-1332, GRPH-1324. A bounced item reserved for its author is a wait,
                # not idle — including when that author's child has already exited and
                # nobody can retry inside the pin. The pin ends when the server stops
                # reporting it (expiry, or the author going offline). Not marked
                # delegated, so the next tick offers it again. Progress, not a stall:
                # waiting out the pin is the work of this tick.
                empty = 0
                wd.progress("pinned")
                sleep(poll)
                continue
            if seed is not None:
                # GRPH-1458: a reopen_on_red item reaches its next child with the failing
                # tests named, not just the failing jobs.
                name_red_tests(planner, repo, seed, agent_id)
            if seed is None:
                # No takeable work this tick. Fall through to the idle counter below.
                pass
            elif code:
                empty = 0
                seat = Seat(shared=dict(shared or {}),
                            code=code, server_url=server, api_key=api_key, role="worker",
                            item=seed, bound_only=bool(flags.get("bound_only")))
                minted += 1
                factory = launch_factory
                chosen = (adapter, "")
                if want and want in tiers.lanes and launch_for is not None:
                    lane = tiers.resolve(want)
                    factory = launch_for(lane.adapter, lane.model, **lane.launch_kwargs())
                    chosen = (lane.adapter, lane.model, lane.effort)
                elif want and launch_for is not None and matrix is not None:
                    # PRD-37: no flag for this tier — the matrix resolves under the profile and
                    # policy read at launch, and the log says how.
                    brief = _item_brief(planner, seed)
                    res = matrix.resolve(tier=want, profile=profile, policy=policy,
                                         measured=measured, installed=_skip_exhausted(wave, matrix_mod.installed_checker()),
                                         capabilities=(brief or {}).get("capabilities"),
                                         cap_measured=cap_measured,
                                         spend=(brief or {}).get("spend"),
                                         mix=(brief or {}).get("mix"))
                    if res.winner is not None:
                        factory = launch_for(res.winner.harness, res.winner.model,
                                             **matrix_mod.cell_launch(res.winner.effort))
                        chosen = (res.winner.harness, res.winner.model, res.winner.effort)
                        explained = res.explain()
                        observe.emit("resolved", item=seed, **{k: v for k, v in explained.items() if k in ("winner", "dropped", "eligible", "profile", "stages", "capabilities")})
                        wave.resolutions.append({"item": seed, **{k: explained[k] for k in
                                                                  ("winner", "dropped", "stages",
                                                                   "capabilities", "profile")
                                                                  if k in explained}})
                        # PRD-41 D21 / criterion 24: the same object spawn already posts
                        # (PRD-38 D3). until is the fleet's primary path; without this,
                        # attempt_telemetry has no stages and replay/R6 cannot see what
                        # was resolved. Fire-and-forget inside the client.
                        declare = matrix_mod.declaration(
                            res.winner.harness, res.winner.model, want or None, matrix)
                        planner.post_attempt(
                            enrolment_code=seat.code,
                            adapter=res.winner.harness,
                            winner=f"{declare.get('vendor', '')}:{declare.get('model', '')}",
                            runner_up=_runner_up(explained, matrix),
                            source=explained.get("source") or "matrix",
                            resolution=explained,
                        )
                    else:
                        observe.emit("resolve_refused", item=seed, detail=res.refused)
                # GRPH-2118. Never spawn on an adapter this run called dead.
                live_lane = _live_lane(wave, chosen, factory, adapter=adapter, tiers=tiers,
                                       launch_for=launch_for, launch_factory=launch_factory)
                if live_lane is None:
                    _withdraw_spawn(seed, want or "cheap")
                    return _leave(outcome_mod.ADAPTER_DEAD, 1, waits=waits)
                _fall_back(wave, chosen, live_lane[1], seed)
                factory, chosen = live_lane
                # GRPH-2281. A row the box knows its harness no longer offers is refused here,
                # before any spawn, with the reason. No other model is tried in its place.
                gone = _unavailable_reason(planner, chosen)
                if gone:
                    observe.emit("delegate_refused", item=seed, detail=gone)
                    _remember_refused(wave, seed, gone, "unavailable")
                    _note_refused(wave, seed, gone)
                    _record_spawn_failed(seed, ConfigError(gone))
                    _withdraw_spawn(seed, want or "cheap")
                    cooled.add(seed)
                    delegated.discard(seed)
                    continue
                # GRPH-732: the child is told what it is, because only this side knows.
                if chosen[0]:
                    seat = replace(seat, declare=matrix_mod.declaration(
                        chosen[0], chosen[1], want or None, matrix, effort=_effort_of(chosen)))
                _cap_children(wave, limits, item=seed)
                spawned_for.setdefault(seed, "")
                if failover(seat, seed, want, factory, chosen) in ("failed", "unstaffed"):
                    continue
                fail_rounds = 0
                wd.progress(f"spawned for {seed}")
                continue
            else:
                empty = 0
                seat, minted_one = _take_seat(
                    pool, planner, agent_id, wave_name, server, api_key,
                    mint_left=mint_left, mint_deadline=mint_deadline, sleep=sleep,
                    role="worker", prd=seat_prd, line=seat_line,
                )
                if minted_one:
                    minted += 1
                    mint_left -= 1
                factory = launch_factory
                chosen = (adapter, "")
                if want and want in tiers.lanes and launch_for is not None:
                    lane = tiers.resolve(want)
                    factory = launch_for(lane.adapter, lane.model, **lane.launch_kwargs())
                    chosen = (lane.adapter, lane.model, lane.effort)
                elif want and launch_for is not None and matrix is not None:
                    # PRD-37: no flag for this tier — the matrix resolves under the profile and
                    # policy read at launch, and the log says how.
                    brief = _item_brief(planner, seed)
                    res = matrix.resolve(tier=want, profile=profile, policy=policy,
                                         measured=measured, installed=_skip_exhausted(wave, matrix_mod.installed_checker()),
                                         capabilities=(brief or {}).get("capabilities"),
                                         cap_measured=cap_measured,
                                         spend=(brief or {}).get("spend"),
                                         mix=(brief or {}).get("mix"))
                    if res.winner is not None:
                        factory = launch_for(res.winner.harness, res.winner.model,
                                             **matrix_mod.cell_launch(res.winner.effort))
                        chosen = (res.winner.harness, res.winner.model, res.winner.effort)
                        explained = res.explain()
                        observe.emit("resolved", item=seed, **{k: v for k, v in explained.items() if k in ("winner", "dropped", "eligible", "profile", "stages", "capabilities")})
                        wave.resolutions.append({"item": seed, **{k: explained[k] for k in
                                                                  ("winner", "dropped", "stages",
                                                                   "capabilities", "profile")
                                                                  if k in explained}})
                        # PRD-41 D21 / criterion 24: the same object spawn already posts
                        # (PRD-38 D3). until is the fleet's primary path; without this,
                        # attempt_telemetry has no stages and replay/R6 cannot see what
                        # was resolved. Fire-and-forget inside the client.
                        declare = matrix_mod.declaration(
                            res.winner.harness, res.winner.model, want or None, matrix)
                        planner.post_attempt(
                            enrolment_code=seat.code,
                            adapter=res.winner.harness,
                            winner=f"{declare.get('vendor', '')}:{declare.get('model', '')}",
                            runner_up=_runner_up(explained, matrix),
                            source=explained.get("source") or "matrix",
                            resolution=explained,
                        )
                    else:
                        observe.emit("resolve_refused", item=seed, detail=res.refused)
                # GRPH-2118. Never spawn on an adapter this run called dead.
                live_lane = _live_lane(wave, chosen, factory, adapter=adapter, tiers=tiers,
                                       launch_for=launch_for, launch_factory=launch_factory)
                if live_lane is None:
                    _withdraw_spawn(seed, want or "cheap")
                    return _leave(outcome_mod.ADAPTER_DEAD, 1, waits=waits)
                _fall_back(wave, chosen, live_lane[1], seed)
                factory, chosen = live_lane
                # GRPH-732: the child is told what it is, because only this side knows.
                if chosen[0]:
                    seat = replace(seat, declare=matrix_mod.declaration(
                        chosen[0], chosen[1], want or None, matrix, effort=_effort_of(chosen)))
                _cap_children(wave, limits, item=seed)
                spawned_for.setdefault(seed, "")
                if failover(seat, seed, want, factory, chosen) in ("failed", "unstaffed"):
                    continue
                fail_rounds = 0
                wd.progress(f"spawned for {seed}")
                continue

        # S6 (PRD-39 D-i): unheld review rows need a merged worker. Re-keyed off the
        # fact it measures — a child was spawned against unheld review rows, exited,
        # and the rows are still unheld — not off a role that no longer exists.
        # A live child blocks a second spawn (just as live_reviewers did before).
        #
        # GRPH-988: the ROLE stays `worker` — `reviewer` merged into it in S3, and a worker
        # builds and reviews — but the SEAT is review-only, because the child this branch
        # spawns was never meant to build. Minting a plain worker seat here meant a supervisor
        # started with `--max-workers 0` (need pinned at 0, so this branch is its ONLY
        # spawner) still put a child on the board that could `claim_next`: one claimed
        # GRPH-965 and built it on the reviewer's branch while the child actually assigned to
        # that item produced nothing. The authority is the seat, not the prompt, so the gate is
        # server-side (`items.review_only_seat`) and this is only the mint that asks for it.
        # No memory gate on this branch, deliberately (GRPH-842): `not live` means nothing
        # is running, and the gate never refuses the first child — so a check here could
        # only ever cost a `vm_stat` per poll and answer yes. **If that guard goes, this
        # needs `_no_room` like the worker branch above.**
        #
        # GRPH-1374. A live BUILDER no longer blocks it: a reviewer for item B has nothing to do
        # with the child building item A, and waiting on that child held a review row for the
        # whole build (GRPH-1342). What still blocks is a live REVIEW spawn of this branch —
        # it has not claimed yet, so a second would stack reviewers on the same rows — and,
        # when anything is live, the memory gate and child cap like every other spawn.
        review_busy = _review_busy(live, review_spawned)
        # GRPH-1392: CI is read only when this branch would spawn — one `gh pr view` per row,
        # not paid on a poll where `need` or a live review spawn decides nothing spawns.
        unheld_review = [r for r in rows if not review_held(r)]
        if drain is not None:
            # GRPH-2400. A scope at its own spend ceiling gets no new seat, and a reviewer's
            # seat is one: its review rows wait for the window, named, and the other scopes'
            # rows are staffed as before. The wait keeps an exit from reading `idle` while
            # that scope's ready work is what the ceiling is holding.
            ceilinged = _ceilinged(drain)
            for why in ceilinged.values():
                if why not in waits:
                    waits.append(why)
            unheld_review = [r for r in unheld_review
                             if _scope_of(drain.bind(r)) not in ceilinged]
        ci_waiting: list[dict] = []
        pr_waiting: list[dict] = []
        # GRPH-1730: a pushed review row with no linked PR is opened here, before a
        # reviewer is spawned. `gh pr create` dying on a rate limit used to be the last
        # try, and every later reviewer was refused `pr_missing` for the same head.
        #
        # Not gated on `review_busy`. A second ready row spawns a reviewer, and that
        # seat used to be handed the unlinked row by `claim_review` (it orders by
        # sort_order). Holding it dropped the row from `unheld_review`, and gating this
        # call on `not review_busy` then skipped the retry for the whole lease. The
        # open is retried while that other reviewer is live. `claim_review` withholds
        # the row (`pr_unlinked`) until the PR is linked, so the spawned seat cannot
        # take it; the skip on the seat names the same ids.
        if unheld_review and need <= 0:
            unheld_review, pr_waiting = _pr_opened(
                unheld_review, repo, base, ci_logged, planner=planner,
                agent_id=agent_id)
        for row in pr_waiting:
            wait_line = f"{row.get('id')}: review waits on its PR being opened"
            if wait_line not in waits:
                waits.append(wait_line)
            if wait_line not in wave.review_waits:
                wave.review_waits.append(wait_line)
        if unheld_review and need <= 0 and not review_busy:
            unheld_review, ci_waiting, ci_blocked = _ci_attested(
                unheld_review, repo, ci_logged, planner=planner, agent_id=agent_id)
            if ci_blocked:
                rows = [r for r in rows if r not in ci_blocked]
                reviews = [str(r["id"]) for r in rows + ci_stuck]
        # GRPH-1387: the gate's reason is kept so the wait below names it, read once per poll
        # and only when this branch would otherwise spawn.
        review_gate = None
        if unheld_review and need <= 0 and not review_busy and live:
            review_gate = _room_refusal(wave, room, len(live))
        if unheld_review and need <= 0 and not review_busy and review_gate is None:
            empty = 0
            if review_fails >= REVIEWER_FAILS:
                wave.reason = "review-unsigned"
                return _name_ci_stuck(
                    _leave("review-unsigned", 1, review=reviews, waits=waits,
                           outside=outside), ci_stuck)
            if review_fails:
                # GRPH-2426. The last reviewer exited holding nothing: the next one waits,
                # longer each time, instead of starting at the poll interval.
                backoff = review_retry_backoff(review_fails)
                observe.emit("review_retry_backoff", detail=(
                    f"{review_fails} reviewer(s) exited holding nothing; next reviewer in "
                    f"{backoff:.0f}s"))
                sleep(backoff)
            review_prd, review_line = prd, line
            if drain is not None:
                # GRPH-2395. A drain's reviewer is scoped to the scope of the row that asked
                # for it, so the seat can review that PRD's (or line's) rows and nothing past
                # the record. The next scope's rows get the next reviewer.
                review_prd, review_line = drain.bind(unheld_review[0])
            seat, minted_one = _take_seat(
                pool, planner, agent_id, wave_name, server, api_key,
                mint_left=mint_left, mint_deadline=mint_deadline, sleep=sleep,
                role="worker", prd=None if staff_all else review_prd, review_only=True,
                line=review_line,
            )
            if minted_one:
                minted += 1
                mint_left -= 1
            # GRPH-2118. A dead review adapter falls back to another configured lane.
            review_lane = _live_lane(wave, (adapter, ""), launch_factory, adapter=adapter,
                                     tiers=tiers, launch_for=launch_for,
                                     launch_factory=launch_factory)
            if review_lane is None:
                return _leave(outcome_mod.ADAPTER_DEAD, 1, review=reviews, waits=waits,
                              outside=outside)
            _fall_back(wave, (adapter, ""), review_lane[1], "")
            review_factory, review_chosen = review_lane
            if review_chosen[0]:
                seat = replace(seat, declare=matrix_mod.declaration(
                    review_chosen[0], review_chosen[1], None, matrix,
                    effort=_effort_of(review_chosen)))
            _cap_children(wave, limits)
            before = len(wave.spawned)
            kids = len(children)
            # The empty item is deliberate: the seat reviews whatever claim_review
            # hands it. The unlinked rows are not among those. The skip is the same
            # list, named in the instruction; the withhold is what enforces it.
            waiting_ids = tuple(str(r.get("id")) for r in pr_waiting if r.get("id"))
            if waiting_ids:
                seat = replace(seat, review_skip=waiting_ids)
            for row in unheld_review:
                spawned_for.setdefault(str(row["id"]), "review")
            failover(seat, "", "", review_factory, review_chosen)
            if len(children) > kids:
                review_spawned.append(children[-1])
            if len(wave.spawned) == before:
                review_fails += 1
            continue

        if busy:
            if unheld_review and live:
                for wait_line in _review_waits_on_live(
                        wave, unheld_review, live, review_spawned=review_spawned,
                        gate=review_gate):
                    if wait_line not in waits:
                        waits.append(wait_line)
            empty = 0
            sleep(poll)
            continue

        if ci_waiting or pr_waiting:
            # GRPH-1392: CI is still running at these heads. That is a wait, not unsigned
            # work: keep polling until it settles, then the branch above spawns (green) or
            # blocks (red). CI finishes on its own, so this is bounded.
            # GRPH-1730: a row with no PR is the same shape. The next poll opens it again.
            for row in pr_waiting:
                wait_line = f"{row.get('id')}: review waits on its PR being opened"
                if wait_line not in waits:
                    waits.append(wait_line)
            for row in ci_waiting:
                wait_line = f"{row.get('id')}: review waits on CI"
                if wait_line not in waits:
                    waits.append(wait_line)
            empty = 0
            sleep(poll)
            continue

        if builder_ci_pending:
            # GRPH-1708: a builder blocked on missing local CI while CI is still running — not
            # a typed human wait and not idle.
            empty = 0
            sleep(poll)
            continue

        # Nothing running: an unheld review row is unsigned now. A child spawned on
        # an earlier poll that has not claimed yet is `busy` above (`CLAIM_WINDOW`),
        # so it is not reached here; one past that window still holding nothing
        # gets `empty_ticks` and is then stopped by `_leave`.
        if not live:
            unheld = [r for r in rows if not review_held(r)]
            if unheld:
                wave.reason = "review-unsigned"
                return _name_ci_stuck(
                    _leave("review-unsigned", 1, review=reviews, waits=waits,
                           outside=outside), ci_stuck)

        if ci_pending or exit_ci_pending:
            # GRPH-1417: CI is still running for the head; no reviewer, no exit.
            # GRPH-1919: the same for an exited child's PR, which is handed off once green.
            empty = 0
            sleep(poll)
            continue

        pending_merges = _merge_pending(merger, wave)
        if pending_merges:
            # GRPH-1577. A signed-off item whose merge can still clear is not an empty
            # board. Counting these polls toward idle is how the drain exited `idle`
            # and left the PR open when CI attested a few minutes later.
            wave.merge_pending = pending_merges
            empty = 0
            wd.progress("merge-pending")
            sleep(poll)
            continue
        wave.merge_pending = []

        # GRPH-2090 (GRPH-P108 D2). An idle `--line` drain takes the box's bench request.
        # GRPH-2263: an item the server refuses to delegate is waiting on a person, not work
        # that can go first. It stays ready, so `need` still counts it; the bench does not.
        bench_need = _need_past_refusals(planner, need, prd=prd, line=line,
                                         refused=wave.delegate_refused)
        if (_line_idle_for_bench(line=line, prd=prd, need=bench_need, live=live, rows=rows)
                and _bench_request_tick(planner, agent_id=agent_id, line_id=line or "",
                                        matrix=matrix, server=server, api_key=api_key,
                                        repo=repo)):
            empty = 0
            # Sleep even after a bench tick: a request the box hands back to this same agent
            # must not turn the drain into a hot loop of claim calls (GRPH-2090 bounce).
            sleep(poll)
            continue

        empty += 1
        if empty >= empty_ticks:
            if ci_stuck and not rows:
                wave.reason = "review-ci-unattestable"
                reap_stragglers(wave, supervisor, planner, base_branch=base)
                report = _finish(wave, "review-ci-unattestable", 1, minted, planner,
                                 review=reviews, waits=waits, outside=outside)
                report.detail = "; ".join(ci_stuck_detail(r) for r in ci_stuck)
                return report
            if (needs_person or stopped_rows) and not rows:
                # GRPH-1830. Not `review-unsigned`: no reviewer can sign these, and a restart
                # that spawns reviewers for them is how GRPH-1825 was handed out 52 times.
                # GRPH-2428. A row stopped for no progress is the same wait on a person.
                wave.reason = "review-needs-person"
                report = _leave("review-needs-person", 0, review=reviews, waits=waits,
                                outside=outside)
                report.detail = "; ".join(
                    [needs_person_line(r) for r in needs_person]
                    + [stopped[str(r["id"])] for r in stopped_rows])
                return report
            # GRPH-1356: a row still in review is unsigned work, held or not. A hold with no
            # live child of ours is a reviewer that may have exited between polls; after the
            # polls above it is still not "nothing unsigned", so it must not read as idle.
            if rows:
                wave.reason = "review-unsigned"
                return _name_ci_stuck(
                    _leave("review-unsigned", 1, review=reviews, waits=waits,
                           outside=outside), ci_stuck)
            if line is not None and not waits and not live:
                # GRPH-1697. Nothing claimable and nothing in flight, but unready line items
                # exist: the run did not drain the line, it ran out of claimable work.
                unready_now = _unready(planner, line)
                if unready_now:
                    wave.reason = "unready"
                    done = _leave("unready", 0, review=reviews, outside=outside)
                    done.ok = False
                    return done
            if waits:
                wave.reason = "idle-with-waits"
                return _leave("idle-with-waits", 0, waits=waits, review=reviews,
                              outside=outside)
            wave.reason = "idle"
            return _leave("idle", 0, review=reviews, outside=outside)
        sleep(poll)


def _line_idle_for_bench(*, line: str | None, prd: str | None, need: int, live,
                         rows) -> bool:
    """GRPH-P108 D2: maintenance work always goes first (G3).

    Only a `--line` drain (never `--prd`), and only when nothing is ready to build (`need`),
    nothing waits for review (`rows`) and no child is live.

    GRPH-2263: a refused delegation is not a clause here. The caller takes items the server
    refuses out of `need` (`_need_past_refusals`): a refusal repeats identically on every
    cycle until a person edits the item or acknowledges reach, and holding the bench on it
    starved a queued request for hours.
    """
    return line is not None and not prd and need <= 0 and not live and not rows


def _need_past_refusals(planner: Graphban, need: int, *, prd: str | None, line: str | None,
                        refused) -> int:
    """`need` without the free clusters whose every item the server refused to delegate.

    GRPH-2263. `_wanted_workers` counts a refused item's cluster on every pass, because the
    item stays ready. A cluster holding anything else is still counted: in doubt, the line
    goes first. An unreadable divvy leaves `need` as it was.
    """
    ids = {str(row.get("item")) for row in refused or () if isinstance(row, dict)}
    if need <= 0 or not ids:
        return need
    try:
        free, _blocked = _free_and_blocked(_clusters(planner, prd, line))
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return need
    buildable = 0
    for cluster in free:
        items = {i for i in (cluster.get("items") or []) if isinstance(i, str) and i}
        if not items or not items <= ids:
            buildable += 1
    return min(need, buildable)


def _bench_wait_reason(*, need: int, live, rows) -> str | None:
    """Why a `--line` drain keeps the bench closed this pass, or None when it does not.

    GRPH-2263. `need` is the count past refusals (`_need_past_refusals`)."""
    if rows:
        return "review row"
    if need > 0:
        return "ready work"
    if live:
        return "live child"
    return None


#: How long one read of the box's bench request stands for the `bench_waiting` log (GRPH-2263).
BENCH_READ_SECONDS = 60.0


class _BenchWait:
    """One `bench_waiting` event per distinct reason, and only while a request is open.

    GRPH-2263. The request panel said "waiting for an idle drain" and the drain log never
    said what it was waiting on. A read of the request is throttled to one per
    `BENCH_READ_SECONDS`: the drain polls every second.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.logged: set[str] = set()
        self.clock = clock
        self.read_at: float | None = None
        self.request: dict | None = None

    def _open_request(self, planner: Graphban) -> dict | None:
        now = self.clock()
        if self.read_at is None or now - self.read_at >= BENCH_READ_SECONDS:
            self.read_at = now
            try:
                self.request = planner.read_bench_request(planner.project_id)
            except (ObservationRefused, NotPermitted, AttributeError):
                self.request = None
        req = self.request
        return req if req and req.get("status") in ("queued", "running") else None

    def check(self, planner: Graphban, *, rows, live, need: int,
              need_past: Callable[[], int]) -> None:
        """Log why this pass keeps the bench closed. `need_past` is read only when it decides."""
        if not rows and need > 0 and "ready work" not in self.logged:
            need = need_past()
        reason = _bench_wait_reason(need=need, live=live, rows=rows)
        if reason is not None:
            self.note(planner, reason)

    def note(self, planner: Graphban, reason: str) -> None:
        if reason in self.logged:
            return
        req = self._open_request(planner)
        if req is None:
            return
        self.logged.add(reason)
        observe.emit("bench_waiting",
                     detail=f"bench request {req.get('id') or '?'} waits on this line: {reason}")


#: Claim refusals already logged by this process (GRPH-2227). A refusal that cannot clear
#: (a 403 on the drain's identity) repeats on every idle cycle; it is logged once per
#: distinct detail, not 2141 times.
_BENCH_REFUSALS_LOGGED: set[str] = set()


def _bench_request_tick(planner: Graphban, *, agent_id: str, matrix, server: str,
                        api_key: str, repo: Path, line_id: str = "", available=None,
                        run_pair=None) -> bool:
    """Claim and run one task of the project's open bench request, if there is one (GRPH-2090, 2248).

    True when a request was claimed and worked, so the caller does not count the tick as empty.
    A 409 (another drain holds it), a refusal or an unreachable box is False: the drain carries
    on with its own cycle and tries again on the next idle one.
    """
    from .bench import request as request_mod

    mat = matrix if matrix is not None else matrix_mod.load()
    if available is None:
        from .adapters import resolve as resolve_adapter

        def available(harness: str) -> str | None:
            try:
                resolve_adapter(harness)
            except AdapterError as exc:
                return str(exc)
            return None
    if run_pair is None:
        run_pair = request_mod.make_task_runner(
            server=server, project=planner.project_id, api_key=api_key, repo=str(repo),
            list_results=lambda: planner.list_bench_results(planner.project_id))

    def beat(rid: str, vendor: str, model: str, task_id: str) -> None:
        try:
            planner.bench_task_heartbeat(rid, agent_id, vendor, model, task_id,
                                         lease_seconds=request_mod.LEASE_SECONDS)
        except ObservationRefused as exc:
            observe.emit("bench-request", detail=f"heartbeat refused: {exc}"[:200])

    try:
        # One task per tick: the line gets its turn back before the next bench child (G1).
        return request_mod.run_next_task(
            agent_id=agent_id, client=planner, matrix=mat, line_id=line_id,
            available=available, run_task=run_pair, heartbeat=beat,
            listing_for=request_mod.default_listing,
            task_ids=lambda quick: request_mod.suite_task_ids(
                planner, planner.project_id, quick=quick))
    except (ObservationRefused, NotPermitted) as exc:
        detail = f"not run: {exc}"[:200]
        if detail not in _BENCH_REFUSALS_LOGGED:
            _BENCH_REFUSALS_LOGGED.add(detail)
            observe.emit("bench-request", detail=detail)
        return False


def _merge_pending(merger, wave: Wave) -> list[str]:
    """Signed-off items this drain is still trying to merge (GRPH-1577).

    A refusal that can clear — CI not yet attested, a cooldown, auto-merge armed —
    stays in `watching`. A skip and a bounce have already left it. One line per item,
    so a stop can name them. Empty means nothing is waiting on a merge.
    """
    if not getattr(merger, "enabled", False):
        return []
    lines: list[str] = []
    for item_id in list(getattr(merger, "watching", {}) or {}):
        got = wave.merged.get(item_id)
        reason = (got.reason if got is not None else "") or "merge not finished"
        lines.append(f"{item_id}: {reason}")
    return lines


def _stamp_service_exit(planner: Graphban, wave: Wave) -> None:
    """A service's last word this cycle: one call carrying its agent id (GRPH-1649).

    The server stamps presence on any call that names the caller, and a service drain's
    record counts from that stamp until `every` plus a margin has passed. Registration alone
    would date it from the START of a cycle that may have run for hours. Best effort: a
    lost stamp makes the drain read stopped sooner, never live when it is not.
    """
    agent_id = getattr(wave, "planner_agent_id", "") or ""
    if not agent_id or service_drain() is None:
        return
    try:
        planner.call("fleet_status", agent_id=agent_id)
    except (NotPermitted, ToolFailed, ServerUnreachable):
        pass


def _prd_open_items(planner: Graphban, prd: str, holds: list[dict] | None = None,
                    ) -> list[outcome_mod.OpenItem]:
    got = planner.call("search_items", prd_id=prd, fields="full", limit=10_000)
    rows = got.get("results") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        raise ToolFailed("search_items", "error", "PRD listing carried no results list")
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "")
        tags = set(row.get("tags") or [])
        item_id = str(row.get("id") or "")
        ready = status == "next" and not row.get("blocker")
        if ready and item_id:
            # GRPH-1942. `blocker` is free text; a dependency link never sets it. An item
            # whose dependency is not done is held, as the server's clusters hold it.
            waiting = _dependencies_not_done(planner, item_id)
            if waiting:
                ready = False
                if holds is not None:
                    holds.append({"item": item_id, "waiting_on": ", ".join(
                        f"{w['id']} ({w['status']})" for w in waiting)})
        holder = str(row.get("claimed_by") or row.get("review_claimed_by") or "")
        items.append(outcome_mod.OpenItem(
            id=item_id, status=status,
            walk=bool(tags & {"walk", "planner-only"}),
            ready=ready,
            live=bool(holder),
            blocker=str(row.get("blocker") or ""),
            parked=bool(tags & PERSON_WAIT_TAGS),
            missing=_missing_for_build(row) if status != "done" else (),
            held_by=holder,
            ci_red=outcome_mod.ci_red_on_head(row) if status == "review" else ""))
    return items


#: Typed waits on a person (GRPH-1962). An item carrying one is deliberately parked, so
#: it does not keep a `--prd` drain from exiting `idle`. `wait:merge` waits on a merge,
#: not a person, and is not here.
PERSON_WAIT_TAGS = frozenset(
    f"wait:{kind}" for kind in wait_mod.WAIT_KINDS if kind != "merge")


def _missing_for_build(row: dict) -> tuple[str, ...]:
    """What the server row says a build lacks. A field the row does not carry is not
    missing: absence is unreported, not empty."""
    missing: list[str] = []
    if "description" in row and "## Acceptance" not in str(row.get("description") or ""):
        missing.append("acceptance")
    if "touchpoints" in row and not row.get("touchpoints"):
        missing.append("touchpoints")
    return tuple(missing)


def _prd_stuck(planner: Graphban, prd: str, wave: Wave, waits: list[str],
               ) -> tuple[dict[str, str], list, list[dict]] | None:
    """`(unfinished, items, holds)` for `prd`, or None when the PRD could not be read.

    `unfinished` maps each build item that is neither done nor parked to why it is not
    moving (GRPH-1962). None is not empty: the exit keeps the reason it had.
    """
    holds: list[dict] = []
    try:
        items = _prd_open_items(planner, prd, holds)
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return None
    stuck = outcome_mod.unfinished(
        items, dependency_holds=holds,
        review_waits=list(wave.review_waits) + list(waits),
        delegate_refused=list(wave.delegate_refused))
    return stuck, items, holds


def notify_outcome(planner: Graphban, wave: Wave, reason: str, prd: str, *,
                   on_notice: Callable[[dict], None] | None = None,
                   read: tuple[list, list[dict]] | None = None) -> dict | None:
    """Post this cycle's drain outcome (GRPH-1912). Returns the notice when one was written.

    Stateless: the server holds the last notice and answers `changed: false` for a post
    identical to it, so a service that restarts `until` every poll writes one notice per
    change of state, and a restart resends nothing. A failed post is dropped; the next cycle
    re-classifies from live state and posts again. `working` is posted too, to reset the
    state. `on_notice` runs only when the server says the notice changed something.
    """
    try:
        if read is not None:
            # `_finish` already read the PRD this exit (GRPH-1962): one read, one answer.
            items, holds = read
        else:
            holds = []
            items = _prd_open_items(planner, prd, holds)
        found = outcome_mod.classify(
            reason, items, spawned=len(wave.spawned),
            dependency_holds=holds,
            review_waits=list(wave.review_waits), delegate_refused=list(wave.delegate_refused))
        open_items = [{"item": i, "reason": why} for i, why in sorted(found.reasons.items())]
        got = planner.post_drain_notice(prd=prd, outcome=found.state, open_items=open_items)
    except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
        observe.emit("drain_notice_failed", detail=str(exc))
        return None
    if not got.get("changed"):
        return None
    notice = {"prd": prd, "outcome": found.state, "open": open_items,
              "sent_at": datetime.now(timezone.utc).isoformat()}
    drain = service_drain(prd)
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)  # `working` too: it supersedes
    if found.state == outcome_mod.WORKING:
        return None
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


def _finish(
    wave: Wave, reason: str, exit_code: int, minted: int, planner: Graphban,
    *, review: list[str] | None = None, waits: list[str] | None = None,
    outside: list[str] | None = None, prd: str | None = None, line: str | None = None,
    on_notice: Callable[[dict], None] | None = None,
) -> Report:
    _stamp_service_exit(planner, wave)
    if waits is None:
        try:
            waits = _wait_ids(planner)
        except (NotPermitted, ToolFailed, ServerUnreachable):
            waits = []
    # GRPH-1324. An exit while a bounce pin is still the only ready work must not
    # read as idle, and the summary names the item and its pinned_until.
    reason, waits = _named_pin_exit(reason, list(waits), list(wave.pin_waits))
    # GRPH-1643. A ready item whose delegation stayed refused is a stall. `idle`
    # (and `idle-with-waits`, which is still exit 0) is how that item sat unseen
    # for hours. Any other reason was already not idle, so it is kept.
    if reason in ("idle", "idle-with-waits") and wave.delegate_refused:
        reason = "stalled"
        exit_code = 1
    # GRPH-1962. With `--prd`, `idle` means every build item is done or parked on a
    # person. Two backlog items with stale blocker text exited `idle` every cycle for
    # hours; that exit is `stuck`, and it names each item and why.
    stuck: list[dict] | None = None
    read = None
    if prd and not line and reason in ("idle", "idle-with-waits"):
        got = _prd_stuck(planner, prd, wave, list(waits))
        if got is not None:
            unfinished, items, holds = got
            read = (items, holds)
            if unfinished:
                reason = outcome_mod.STUCK
                exit_code = 1
                stuck = [{"item": i, "reason": why} for i, why in sorted(unfinished.items())]
    wave.reason = reason
    if review is None:
        try:
            inside, beyond = _split_by_prd(_review_rows(planner), prd, line)
            review = [str(r["id"]) for r in inside]
            outside = [str(r["id"]) for r in beyond]
        except (NotPermitted, ToolFailed, ServerUnreachable):
            review = []
    if reason == outcome_mod.ADAPTER_DEAD:
        # GRPH-2118. The dead adapter is the notice, on a `--line` drain too: an outcome
        # classified from the items alone read `review-unsigned` for three hours. Only when
        # no lane was left: a run that fell back to a live adapter reports its real outcome.
        notify_adapter_dead(planner, wave, None if line else prd, on_notice=on_notice)
    elif prd and not line:
        notify_outcome(planner, wave, reason, prd, on_notice=on_notice, read=read)
    return Report(
        ok=exit_code == 0,
        reason=reason,
        exit=exit_code,
        spawned=len(wave.spawned),
        minted=minted,
        waits=waits,
        review=review,
        review_outside_prd=list(outside or []),
        unready=_unready(planner, line) if line is not None else None,
        stuck=stuck,
        wave=wave,
    )


def _spawn_one(
    wave: Wave,
    children: list[Child],
    occupied: set[str],
    persist: Callable[[], None],
    seat: Seat,
    launch_factory: LaunchFactory,
    repo: Path,
    workspace: Path,
    wave_name: str,
    supervisor: Graphban,
    limits: Limits,
    planner: Graphban,
    debug: bool,
    base: str = "",
    ledger: Graphban | None = None,
) -> None:
    before = len(wave.spawned)
    blocked_before = len(wave.resume_blocked)
    wave.slots_exhausted = {}
    # No `room=` on purpose (GRPH-842). `_start`'s own gate is for `up`, which decides how
    # many seats to run in one go; this loop asks `_no_room` BEFORE minting, because a seat
    # minted into a full machine is a consumed enrolment nothing registers on. Passing one
    # here would gate the same spawn twice and count the refusal as a reviewer failure.
    _start(
        wave, [seat], launch_factory, repo, workspace, wave_name, supervisor,
        limits, debug=debug, occupied=occupied, items=_declared_into(wave,
                                                                     item_status(planner)),
        into=children, persist=persist, base=base, ledger=ledger,
    )
    occupied.update(c.branch for c in children)
    persist()
    if len(wave.spawned) == before and len(wave.resume_blocked) > blocked_before:
        # GRPH-1785. `_start` refused to put this seat on any other branch.
        # Raised here so the drain — not the worktree call — emits the event
        # and withdraws the delegation. The item stays claimable.
        last = wave.resume_blocked[-1]
        raise ResumeBlocked(
            str(last.get("item") or seat.item or ""),
            str(last.get("branch") or ""),
            str(last.get("worktree") or ""),
        )
    if len(wave.spawned) == before and wave.slots_exhausted:
        stalled = dict(wave.slots_exhausted)
        pruned = wave.last_prune
        stalled["kept_unique"] = pruned.kept_unique() if pruned is not None else None
        raise SlotStall(str(stalled.get("detail") or "no free slot"), stalled)
    if len(wave.spawned) == before and wave.failures:
        last = wave.failures[-1]
        if transient_spawn_failure(last):
            # GRPH-2349. Retried on the next cycle; a ConfigError is left for the run.
            raise SpawnTransient(last)
        raise ConfigError(last)


#: How long an unchanged set of local wave branches is trusted before the prune asks again.
#: The answer only moves when a branch moves or a PR changes state; this bounds the second.
PRUNE_RECHECK_SECONDS = 600.0
#: How many PRs the prune reads. Older merged heads are kept as unique, never deleted.
PRUNE_PR_LIMIT = 1000


def _wave_prs(repo: Path) -> list[dict] | None:
    """Every PR's state and head, or None when `gh` cannot answer (GRPH-2234).

    None is "unknown", and the prune then deletes nothing: an unread listing is not
    "no open PR".
    """
    try:
        done = subprocess.run(
            ["gh", "pr", "list", "--state", "all", "--limit", str(PRUNE_PR_LIMIT),
             "--json", "state,headRefName,headRefOid"],
            cwd=str(repo), capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict)]


def _prune_wave_slots(wave, repo: Path, wave_name: str, base: str, state: dict,
                      *, prs: Callable[[Path], list[dict] | None] = _wave_prs,
                      clock: Callable[[], float] = time.monotonic):
    """Delete this wave's spent local branches at the start of a cycle (GRPH-2234).

    The rules are `wt_mod.prune_wave_branches`. Here is only when to ask: not when the
    wave has no local slot branch, and not again while the set of branches and tips is
    unchanged and was asked about less than PRUNE_RECHECK_SECONDS ago. One `branch_prune` event per run,
    with the count removed and each kept branch's reason. A failure is logged, never
    raised: a prune that cannot run must not stop the drain.
    """
    try:
        branches = wt_mod.wave_branches(repo, wave_name)
        if not branches:
            return None
        fingerprint = tuple(sorted(branches.items()))
        now = clock()
        if (state.get("fingerprint") == fingerprint
                and now - state.get("at", float("-inf")) < PRUNE_RECHECK_SECONDS):
            return None
        pruned = wt_mod.prune_wave_branches(repo, wave_name, base, prs(repo))
    except Exception as exc:  # noqa: BLE001 — best effort, said once per cycle it fails
        observe.emit("branch_prune_failed", wave=wave_name,
                     detail=f"{type(exc).__name__}: {exc}")
        return None
    state["fingerprint"] = tuple(sorted(wt_mod.wave_branches(repo, wave_name).items()))
    state["at"] = now
    wave.last_prune = pruned
    observe.emit(
        "branch_prune", wave=wave_name, removed=len(pruned.removed),
        kept=dict(pruned.kept), skipped=pruned.skipped,
    )
    return pruned


def _note_slot_stall(wave, stall: SlotStall) -> None:
    """One `slot_stall` event and one summary line per process (GRPH-2234)."""
    if wave.slot_stall_said:
        return
    wave.slot_stall_said = True
    counts = stall.counts
    line = (f"slot_stall: {counts.get('detail') or stall}; "
            f"kept_unique {counts.get('kept_unique')}")
    wave.spawn_failed.append(line)
    observe.emit(
        "slot_stall", wave=str(counts.get("wave") or ""),
        local=counts.get("local"), remote=counts.get("remote"),
        kept_unique=counts.get("kept_unique"), detail=str(stall),
    )


#: A PRD id no deployment will ever hold, used to ask the server whether it filters at all.
PROBE_PRD = "__gbfleet_probe_no_such_prd__"


def check_scope_is_honoured(planner: Graphban, prd: str) -> None:
    """Refuse `--prd` when the server ignores it (GRPH-800).

    An MCP server that has never heard of `prd_id` does not refuse it — it drops the
    unrecognised argument and answers the unfiltered question. Measured against the deployed
    2026.09.16, which predates the filter: scoped and unscoped both returned the same four
    clusters, no error. So `--prd SA-P11` against such a server would drain the whole project
    WHILE THE OPERATOR BELIEVED IT WAS SCOPED — the bug the flag exists to fix, wearing the
    fix's clothes, which is strictly worse than not having the flag.

    The probe is a question the answer to which cannot be ambiguous: ask for a PRD that cannot
    exist. A server that filters returns nothing; one that ignores the argument returns the
    project. The filtering side is pinned by a backend test that asserts an unknown PRD scopes
    to nothing rather than to everything, so the two halves cannot drift apart.

    One case it cannot distinguish, stated because silence is what this is about: a project
    with no ready clusters answers zero either way. Then the probe reads "supported" on a
    server that is not — and it does not matter, because there is nothing to delegate.
    """
    try:
        got = planner.call("collision_clusters", prd_id=PROBE_PRD)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        # Could not ask. Not evidence either way, and refusing the wave over an unreachable
        # server here would duplicate the loop's own handling of that.
        observe.emit("scope_unverified", detail=f"could not probe prd_id support: {exc}")
        return
    if int(got.get("total") or 0) > 0:
        raise ConfigError(
            f"--prd {prd} was given, but this server ignores prd_id: asked for a PRD that "
            f"cannot exist and it returned {got.get('total')} clusters. It would delegate "
            "every ready item in the project while reporting the wave as scoped. Upgrade the "
            "server, or run without --prd and accept that it drains the project"
        )
    check_seat_scope_is_honoured(planner, prd)


def check_budget_can_be_enforced(adapter: str, budget: int) -> None:
    """Refuse `--budget` when the adapter reports no token usage (GRPH-834).

    The same argument as `check_scope_is_honoured` one flag over, and it is the argument that
    matters most for a budget: a cap over a vendor that prints no result record is not a loose
    cap, it is one that can never be exceeded and therefore never fires. The operator would
    watch a wave run to completion believing it was bounded.

    Refused before the lock and before any worktree, naming the adapter, because the remedy is
    a different adapter or no flag — neither of which is discovered usefully an hour in.

    Only `gbagent` reports today. That is a fact about the vendors rather than a limitation
    chosen here: a vendor joins `result_facts` after its record has been measured, never on
    the strength of its documentation.
    """
    from .adapters import ADAPTERS, reports_tokens

    if reports_tokens(adapter):
        return
    able = sorted(name for name in ADAPTERS if reports_tokens(name))
    raise ConfigError(
        f"--budget {budget} was given, and the {adapter!r} adapter reports no token usage: "
        "nothing would ever be counted against it, so the cap could not end a wave and this "
        "run would look bounded while being unbounded. "
        + (f"Adapters that report: {', '.join(able)}. " if able else "")
        + "Run without --budget, or use an adapter that reports")


def check_seat_scope_is_honoured(planner: Graphban, prd: str) -> None:
    """Refuse `--prd` when the server takes the scope but does not put it on the SEAT.

    The same argument as the probe above, one layer down, and it needs its own check because
    the two halves shipped in different releases. A server that filters `collision_clusters`
    but drops `delegate`'s `scope` passes the first probe completely: the wave delegates
    inside the PRD and every child then holds an unscoped credential, which is exactly the
    measured behaviour this flag was extended to fix — three delegated items inside the scope,
    six self-claimed outside it.

    **Read from the manifest rather than probed by minting.** `tools/list` is a question with
    no side effects; the alternative was to mint a seat with an impossible scope and see
    whether it was refused, which leaves a real credential lying around on every server that
    passes. A seat is the thing this is trying to bound — spraying them to find out is the
    wrong instrument.
    """
    try:
        tools = planner.list_tools()
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("scope_unverified", detail=f"could not read the tool manifest: {exc}")
        return
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("name") != "delegate":
            continue
        props = ((tool.get("inputSchema") or {}).get("properties") or {})
        if "scope" in props:
            return
        raise ConfigError(
            f"--prd {prd} was given, but this server's `delegate` takes no `scope`: it would "
            "bound what this loop hands out and mint children that can claim the whole "
            "project anyway. Upgrade the server, or run without --prd")
    # `delegate` absent from the manifest entirely is a different problem, and the loop's own
    # handling of a missing tool reports it better than a guess here would.
    observe.emit("scope_unverified", detail="delegate is not in the tool manifest")


def check_review_only_is_honoured(planner: Graphban) -> None:
    """Refuse `--max-workers 0` when the server cannot mint a review-only seat (GRPH-988).

    The same argument as the two probes above and the same instrument as the second: read
    `tools/list`, do not mint a seat to find out. A server that has never heard of
    `review_only` does not refuse it — `_validate_args` ignores an unknown extra — so it
    answers with a plain worker seat and nothing downstream can tell. That is the defect this
    exists to close, reintroduced silently against an older server, while the operator reads
    the flag they typed as a promise.

    Probed only at `--max-workers 0`, and the narrowing is the point rather than an
    optimisation. At any other value the review branch is one spawner among several and a
    reviewer child that can also claim is today's behaviour — unfixed, not newly broken. At
    zero it is the whole wave: `need` is pinned at 0, the delegation branch cannot fire, and
    every child this supervisor starts comes from the review branch.
    """
    try:
        tools = planner.list_tools()
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_only_unverified",
                     detail=f"could not read the tool manifest: {exc}")
        return
    for tool in tools:
        if not isinstance(tool, dict) or tool.get("name") != "mint_enrolment":
            continue
        props = ((tool.get("inputSchema") or {}).get("properties") or {})
        if "review_only" in props:
            return
        raise ConfigError(
            "--max-workers 0 was given, but this server's `mint_enrolment` takes no "
            "`review_only`: every child this supervisor spawns is a reviewer, and a seat the "
            "server cannot limit is a seat that can claim build work — so this wave would "
            "build while reporting that it builds nothing. Upgrade the server, or raise "
            "--max-workers and accept that its children can claim")
    observe.emit("review_only_unverified",
                 detail="mint_enrolment is not in the tool manifest")


class _Repeats:
    """Says whether a recurring line is worth printing again (GRPH-817).

    NEW, or OLD ENOUGH. A holder set that has not changed says nothing new; the same holder an
    hour later says the wave is still waiting, which is different information from silence.
    `_HEARTBEAT` is the floor, so a long wait is visible without being a transcript.

    Cleared when the condition lifts, so the next occurrence reports immediately rather than
    inheriting the last one's timer.
    """

    def __init__(self) -> None:
        self.last: str = ""
        self.at: float = 0.0
        #: How many times this same condition has been reported. Lets the caller say "still",
        #: which is the difference between a heartbeat and a line that looks like a hang.
        self.repeats: int = 0

    def changed(self, key: str, *, now: Callable[[], float] = time.monotonic) -> bool:
        stamp = now()
        if key != self.last:
            self.last, self.at, self.repeats = key, stamp, 0
            return True
        if (stamp - self.at) >= _HEARTBEAT:
            self.at, self.repeats = stamp, self.repeats + 1
            return True
        return False

    def clear(self) -> None:
        self.last, self.at, self.repeats = "", 0.0, 0


#: How long the same contention line waits before repeating. Long enough that a wave which
#: waits ten minutes prints twice rather than six hundred times.
_HEARTBEAT = 300.0

_contention = _Repeats()
#: The same, for clusters spawned into ALONGSIDE another drain's soft lease (GRPH-1389).
_sharing = _Repeats()


def _free_and_blocked(clusters: dict) -> tuple[list[dict], list[dict]]:
    """Split the divvy into what can be claimed now and what is held (GRPH-803).

    `held_by` is set by the server when a cluster's AREAS are reserved. `_delegate_next` has
    always skipped clusters carrying it — and nothing ever set it, so that guard never once
    fired. It fires now, and this is the other half: a wave should not size itself off work it
    cannot take.
    """
    free, blocked = [], []
    for cluster in clusters.get("clusters") or []:
        if not isinstance(cluster, dict):
            continue
        (blocked if cluster.get("held_by") else free).append(cluster)
    return free, blocked


def _holders_key(blocked: list[dict]) -> str:
    """What makes a contention report NEW: who holds it and how much. Deliberately excludes
    the countdown, which changes every second and would defeat the deduplication."""
    holders = sorted({h for c in blocked for h in (c.get("held_by") or [])})
    return f"{len(blocked)}:{','.join(holders)}"


def _waiting(blocked: list[dict], *, repeat: int = 0) -> str:
    """What a person needs to decide whether to wait: who holds it, and for how long."""
    holders = sorted({h for c in blocked for h in (c.get("held_by") or [])})
    waits = [c.get("free_in") for c in blocked if isinstance(c.get("free_in"), int)]
    soonest = min(waits) if waits else None
    # A REPEAT SAYS IT IS ONE. The countdown resets whenever a holder renews its lease, which
    # is what a working agent does — so a bare number that jumps back up reads as a hang. On
    # a repeat the line says the wait is still live rather than leaving the reader to infer
    # it from a figure that went the wrong way.
    still = " — still held, the lease was renewed" if repeat else ""
    review = _review_hold_clause(blocked)
    # A review occupation is not a reservation, so `free_in` is empty and the old line
    # said "no expiry reported" about a claim that has a clock (GRPH-1290). When the
    # cluster is held only by review, that clause IS the clock. A reservation hold
    # keeps "no expiry reported": silence there would read as "never frees".
    if soonest is not None:
        clock = f"; the earliest frees in {soonest}s"
    elif review and set(holders) <= {"review"}:
        clock = ""
    else:
        clock = "; no expiry reported"
    return (f"{len(blocked)} cluster(s) held by {', '.join(holders) or 'another agent'}{still}"
            + clock
            + review
            + _merged_on(blocked)
            + "".join(f"; {h}" for c in blocked for h in _held_files(c))
            + ". Not spawning into work that cannot be claimed")


def _review_hold_clause(blocked: list[dict]) -> str:
    """Whether a live reviewer holds a review cluster, and when that hold lapses (GRPH-1290).

    The server writes `live_holder`, `lapse` and `lapses_in` on each review `held_because`
    row (`review_hold_read`). A cluster that only says `held_by: ["review"]` — an older
    server — is named as unreported, not as a wait with no end.
    """
    bits: list[str] = []
    saw_review = False
    for cluster in blocked:
        if "review" in (cluster.get("held_by") or []):
            saw_review = True
        for h in cluster.get("held_because") or []:
            if not isinstance(h, dict) or h.get("reserved") != "review":
                continue
            saw_review = True
            who = str(h.get("by") or "an item")
            live = h.get("live_holder")
            lapse = h.get("lapse")
            left = h.get("lapses_in")
            if live:
                when = (f", lapses in {left}s" if isinstance(left, int)
                        else ", lapse time unreported")
                bits.append(f"{who} held by live reviewer {live}{when}")
            elif lapse:
                bits.append(f"{who} held by no live reviewer, lapsed ({lapse})")
            elif "live_holder" in h or "lapse" in h:
                bits.append(f"{who} held by no live reviewer")
    if not saw_review:
        return ""
    if not bits:
        return "; no live reviewer reported"
    return "; " + "; ".join(bits)


def _soft_key(free: list[dict]) -> str:
    """What makes a soft-overlap report NEW: which clusters overlap whom."""
    rows = sorted(f"{(c.get('items') or ['?'])[0]}<{o.get('by')}" for c in free
                  for o in (c.get("soft_overlap") or []) if isinstance(o, dict))
    return ",".join(rows)


def _overlapping(free: list[dict]) -> str:
    """A free cluster that overlaps another drain's SOFT lease (GRPH-1389), said once.

    Soft is the default: git reports a real conflict at merge time, and a conflict there
    bounces the item naming the files, so the drain spawns rather than idling. Said, so the
    log shows two waves sharing a file on purpose rather than a lock that failed to hold.
    """
    shared = [c for c in free if c.get("soft_overlap")]
    holders = sorted({str(o.get("by")) for c in shared for o in c["soft_overlap"]
                      if isinstance(o, dict)})
    pairs = [f"{o.get('reserved')} vs {o.get('area')}" for c in shared
             for o in c["soft_overlap"] if isinstance(o, dict)][:3]
    return (f"{len(shared)} cluster(s) overlap soft leases held by "
            f"{', '.join(holders) or 'another agent'} ({', '.join(pairs)}). Spawning anyway: "
            "git reports a real conflict at merge, and a conflict bounces the item")


def _merged_on(blocked: list[dict]) -> str:
    """Why those clusters are clusters at all (GRPH-810).

    A wait is easier to judge when you know what you are waiting for. "Held by SA-A2" says an
    agent has it; "and these items are one cluster because they are files in the same
    directory" says whether the queue is real work or an artefact of the grouping rule.

    Named only when EVERY reason is the directory rule. A mixture is a genuine overlap with
    some directory noise in it, and reporting that as "just the directory rule" would talk an
    operator out of a wait they should take seriously.
    """
    rules = {r.get("rule") for c in blocked
             for m in (c.get("because") or []) for r in (m.get("on") or [])}
    if rules == {"directory"}:
        return (", and they are one cluster only because their files share a directory "
                "(GRPH-810)")
    return ""


def _held_files(cluster: dict) -> list[str]:
    """The files a held cluster's review members keep out of reach, one sentence each
    (GRPH-951). The server writes `holds` on each review hold; a reservation hold names its
    area already."""
    out = []
    for h in cluster.get("held_because") or []:
        if isinstance(h, dict) and "holds" in h:
            out.append(_holds_sentence(str(h.get("by") or "?"), list(h.get("holds") or [])))
    return out


def _joined(cluster: dict) -> list[str]:
    """Which rule joined which two items (GRPH-951): "A + B: directory (svc/a.py ~ svc/b)"."""
    out = []
    for m in cluster.get("because") or []:
        if not isinstance(m, dict):
            continue
        pair = " + ".join(str(i) for i in m.get("items") or [])
        on = ", ".join(f"{r.get('rule')} ({r.get('a')} ~ {r.get('b')})"
                       for r in m.get("on") or [] if isinstance(r, dict))
        out.append(f"{pair}: {on}")
    return out


def plan(planner: Graphban, prd: str | None, max_workers: int,
         repo: Path | None = None, base: str = "", line: str | None = None,
         acknowledge_reach: set[str] | None = None) -> dict:
    """What this wave WOULD delegate, without delegating it (GRPH-819).

    Reported after a real wave: "you cannot ask what a wave would delegate before it does —
    and the scoping bug existed for exactly as long as nobody could see the plan." `--prd`
    bounds the damage; this is what lets you check the bound before spending anything.

    READS ONLY. It calls the same `collision_clusters` the loop calls and applies the same
    split, so what it prints is what the loop would take rather than a second implementation
    that can disagree with it — a dry run that models the wave instead of asking it is a dry
    run that reassures you about the wrong plan.
    """
    # GRPH-1710: `--line` resolves through the same `resolve_line` the real run uses (so a PRD
    # id or a project with no line is refused identically) and filters through `_clusters`.
    if line is not None:
        line = resolve_line(planner, line)
    clusters = _clusters(planner, prd, line or None, holds=True)
    free, blocked = _free_and_blocked(clusters)
    would = [c for c in free[:max_workers]]
    return {
        "prd": prd or None,
        "line": line or None,
        # GRPH-827: a dry run that showed only what would be HANDED OUT answered half the
        # question. The other half is what the children could then take on their own, and for
        # a scoped wave that is now the same set. Said explicitly, because the previous answer
        # to it was a README paragraph that turned out to be false.
        "seats_scoped": bool(prd or line),
        "would_delegate": [(c.get("items") or [None])[0] for c in would],
        "clusters_free": len(free),
        "clusters_held": len(blocked),
        # Named, because "10 free" and "10 free, and here they are" are different amounts of
        # help when the question is whether the scope is right.
        "free": [{"seed": (c.get("items") or [None])[0], "items": c.get("items") or [],
                  "areas": c.get("areas") or [],
                  # GRPH-951: the rule that joined each pair, so "one cluster" can be judged.
                  "joined": _joined(c)} for c in free],
        "held": [{"items": c.get("items") or [], "held_by": c.get("held_by") or [],
                  "free_in": c.get("free_in"),
                  # WHICH area the hold covers and by which rule (GRPH-833). "Held by SA-A39"
                  # sends the reader looking for SA-A39; this says what the collision actually
                  # is, which is the half an operator was left to infer — and inferred wrong.
                  "because": c.get("held_because") or [],
                  # GRPH-951: "SA-576 holds CueQueue.tsx, styles/queue.css".
                  "holds": _held_files(c),
                  "joined": _joined(c)} for c in blocked],
        # The reservation table itself, keyed on the HOLD rather than on the cluster. A
        # cluster leaves the partition the moment its item is claimed, taking its reservation
        # off every read while that reservation goes on blocking everyone — so a wave with no
        # free clusters and no `held` rows had nothing to show for itself at all.
        "holds": clusters.get("holds") or [],
        # GRPH-950: what the loop would hold on an unmerged dependency — "SA-556 waiting on
        # #397 to merge" — and what an earlier wave already holds. Empty without a repository
        # and a base to measure against, which is the one case the check cannot run.
        "dependency_holds": _dependency_holds(planner, free, repo, base, prd=prd),
        # GRPH-2254: ready members the loop would skip because none of their touchpoints is
        # in the base tree — another repo's work filed on this scope. Empty without a base.
        "outside_repo": _outside_repo_rows(planner, free, repo, base),
        "capped_by_max_workers": len(free) > max_workers,
        # GRPH-1311. Absent when the flag was not passed, so a dry run without it
        # prints the same plan it printed before. Present, it is the operator's list
        # — including a name no cluster has — so a typo is not an empty acknowledgement.
        **({} if acknowledge_reach is None else {
            "acknowledge_reach": sorted(
                {str(i).strip() for i in acknowledge_reach if str(i).strip()}),
        }),
    }


def _outside_repo_rows(planner: Graphban, free: list[dict], repo: Path | None,
                       base: str) -> list[dict]:
    """The GRPH-2254 skips a wave would make now. READS ONLY; emits nothing."""
    tree = _base_tree(repo, base)
    if tree is None:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for cluster in free:
        for item_id in cluster.get("items") or []:
            if not isinstance(item_id, str) or item_id in seen:
                continue
            seen.add(item_id)
            try:
                details = planner.call("get_item_details", id=item_id) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable):
                continue
            if not isinstance(details, dict) or not _seed_ready(details):
                continue
            missing = _outside_repo(details, tree)
            if missing:
                out.append({"item": item_id, "missing": missing})
    return out


def _dependency_holds(planner: Graphban, free: list[dict], repo: Path | None,
                      base: str, *, prd: str | None = None) -> list[dict]:
    """The GRPH-950 holds a wave would write now, and the ones already written. READS ONLY."""
    out: list[dict] = []
    seen: set[str] = set()
    for item_id, blocker in _held_on_server(planner, prd=prd):
        seen.add(item_id)
        out.append({"item": item_id, "waiting_on": blocker, "already_held": True})
    if repo is None or not base:
        return out
    for cluster in free:
        for item_id in cluster.get("items") or []:
            if not isinstance(item_id, str) or item_id in seen:
                continue
            seen.add(item_id)
            try:
                details = planner.call("get_item_details", id=item_id) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable):
                continue
            if not isinstance(details, dict) or not _seed_ready(details):
                continue
            absent, _ = deps.check(planner, item_id, repo, base)
            if absent:
                out.append({"item": item_id, "waiting_on": deps.waiting_on(absent, base),
                            "already_held": False})
    return out


def _scope(prd: str | None, line: str | None = None) -> dict:
    """The wave's work filter, as `collision_clusters` arguments (GRPH-797).

    One function rather than an inline dict at each call site, because the two sites decide
    DIFFERENT things — what to delegate, and how many workers are wanted — and a filter applied
    to one and not the other would size the fleet for work it then refuses to hand out.

    Empty when unscoped, so an unfiltered run sends exactly what it sent before.
    """
    return {"prd_id": prd} if prd else {}


def _clusters(planner: Graphban, prd: str | None, line: str | None = None, *,
              scopes: "list[sched.Scope] | None" = None, ours: set[str] | None = None,
              owner: "sched.CycleOwners | None" = None,
              leased: dict | None = None, **kw) -> dict:
    """`collision_clusters` for this wave's scope (GRPH-797, GRPH-1697).

    A `--line` wave cannot ask the server to filter: `collision_clusters` takes `prd_id` and
    no `line_id`, and an argument it does not know is dropped, so the reply would be the whole
    project's clusters. The line filter is applied here instead, to each cluster's members,
    from the items' own `line_id`. A cluster left with no members is dropped. A `--prd` or
    unscoped wave sends exactly what it sent before.

    GRPH-2396. A multi-scope drain passes `scopes` (and `ours`, its live seats' agent ids):
    the divvy is read ONCE, unscoped, so the partition spans the whole project, then
    restricted to the drain's scopes, held where its own seats already are, and put in the
    drain's order (`scheduler`). `prd` and `line` are ignored then — the scopes are the filter.
    `owner` is the cycle's owner map (GRPH-2410): every call in one cycle shares its one read.
    """
    if scopes is not None:
        got = _lift_stale_review_holds(planner, planner.call("collision_clusters", **kw))
        return sched.arrange(planner, got, scopes, ours=ours, owner=owner, leased=leased)
    got = _lift_stale_review_holds(planner, planner.call("collision_clusters", **_scope(prd), **kw))
    if not line:
        return got
    keys = _line_keys(planner, line)
    out = []
    for c in (got or {}).get("clusters") or []:
        if not isinstance(c, dict):
            continue
        members = [i for i in (c.get("items") or []) if i in keys]
        if members:
            out.append({**c, "items": members})
    return {**(got or {}), "clusters": out, "total": len(out)}


#: A review hold whose item has left `review` (a bounce sends it to `next`): it holds nothing.
HOLD_GONE = "gone"
#: A review hold whose item is in review with no live reviewer and no review claim. Its areas
#: stay occupied, but nobody is working it: the wait is for a reviewer the review branch
#: staffs, not contention on another agent.
HOLD_UNSTAFFED = "unstaffed"
#: A review hold whose item the server withholds from EVERY reviewer for a stated reason (an
#: unfinished dependency, GRPH-2426). No reviewer can move it until that reason changes, so
#: its occupation is lifted for builders: on GBC-P24 the held row's dependency was itself
#: work its hold kept from being built.
HOLD_WITHHELD = "withheld"

#: Reported once per change, not every poll (the GRPH-817 rule).
_stale_holds = _Repeats()


def _stale_review_hold(planner: Graphban, hold: dict) -> tuple[str, str]:
    """(kind, why) for a review hold no live agent owns, or ("", "") when it is held (GRPH-1832).

    A hold the server names a live reviewer for is held. Otherwise the holding item is read
    again — the hold is the server's answer about a row that may have moved since. One that
    has left `review` is HOLD_GONE; one still in review that nobody has claimed is
    HOLD_UNSTAFFED. A hold that names no item, or whose item cannot be read, stays held:
    unknown is not free.
    """
    if hold.get("live_holder"):
        return "", ""
    item = str(hold.get("by") or "").strip()
    if not item:
        return "", ""
    try:
        row = planner.call("get_item_details", id=item)
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return "", ""
    if not isinstance(row, dict) or not row.get("status"):
        return "", ""
    status = str(row.get("status"))
    if status != "review":
        return HOLD_GONE, f"{item} is {status}, no longer in review"
    why = review_refusal(row)
    if why:
        return HOLD_WITHHELD, f"{item} is withheld from every reviewer ({why})"
    if not review_held(row):
        return HOLD_UNSTAFFED, f"{item} is in review with no live reviewer and no review claim"
    return "", ""


def _lift_stale_review_holds(planner: Graphban, got):
    """Re-read every review hold no live agent owns, each cycle (GRPH-1832).

    The supervisor sized its wave off the server's `held_by: ["review"]` and never asked
    whether the review was still there. A reviewer bounced GRPH-1828 to `next`, the cluster
    kept reading `held by no live reviewer`, and 49 cycles logged contention without
    delegating the rebuild. A hold no live agent owns is not a hold:

    - every review hold on a review-only cluster GONE: the cluster is offered like any
      other, with the holder and the siblings its hold stripped back in `items`.
      `_delegate_next` reads each member's own status, so it seeds from fresh rows.
    - every one gone or UNSTAFFED, at least one unstaffed: still held (the review row
      occupies its areas, and the review branch staffs it), but flagged
      `review_unstaffed` so `_wanted_workers` does not report it as contention.

    A cluster held by any reservation other than review is left as the server sent it.
    """
    if not isinstance(got, dict):
        return got
    out: list = []
    changed = False
    notes: list[str] = []
    for cluster in got.get("clusters") or []:
        holders = cluster.get("held_by") if isinstance(cluster, dict) else None
        if not holders or set(holders) != {"review"}:
            out.append(cluster)
            continue
        reviews = [h for h in cluster.get("held_because") or []
                   if isinstance(h, dict) and h.get("reserved") == "review"]
        read = [_stale_review_hold(planner, h) for h in reviews]
        kinds = {k for k, _ in read}
        if not reviews or "" in kinds:
            out.append(cluster)
            continue
        notes.extend(w for _, w in read)
        changed = True
        if not kinds <= {HOLD_GONE, HOLD_WITHHELD}:
            out.append({**cluster, "review_unstaffed": True})
            continue
        # GRPH-2426. A WITHHELD holder is still in review: it is not build work, so it leaves
        # `items` and only the siblings its hold stripped come back.
        withheld_ids = {str(h.get("by")) for h, (k, _) in zip(reviews, read)
                        if k == HOLD_WITHHELD}
        items = [i for i in cluster.get("items") or [] if str(i) not in withheld_ids]
        for h, (kind, _) in zip(reviews, read):
            keys = [*(h.get("held") or [])]
            if kind == HOLD_GONE:
                keys.insert(0, h.get("by"))
            for key in keys:
                if key and str(key) not in items and str(key) not in withheld_ids:
                    items.append(str(key))
        if not items:
            # Only the withheld row was in it: nothing to build, and nothing held.
            continue
        freed = {k: v for k, v in cluster.items() if k not in ("held_by", "free_in")}
        freed["items"] = items
        freed["held_because"] = [h for h in cluster.get("held_because") or []
                                 if h not in reviews]
        out.append(freed)
    if notes and _stale_holds.changed("; ".join(sorted(notes))):
        observe.emit("review_hold_stale", detail="review hold not held: " + "; ".join(notes))
    elif not notes:
        _stale_holds.clear()
    return {**got, "clusters": out} if changed else got


#: Statuses a collision cluster can hold a member in: the claim pool plus `review`, which
#: occupies its areas (GRPH-886), and `in_progress`, which a stale lease puts back in it.
_CLUSTER_STATUSES = ("next", "backlog", "in_progress", "review")


def _line_keys(planner: Graphban, line: str) -> set[str]:
    """The ids of this line's items in any status a cluster can hold (GRPH-1697)."""
    keys: set[str] = set()
    for status in _CLUSTER_STATUSES:
        got = planner.call("search_items", status=status, fields="full", limit=10_000)
        for r in (got or {}).get("results") or []:
            if isinstance(r, dict) and r.get("id") and r.get("line_id") == line:
                keys.add(str(r["id"]))
    return keys


def _seat_scope(prd: str | None, line: str | None = None) -> dict:
    """The wave's scope, as the arguments that put it on the CREDENTIAL (GRPH-827).

    Separate from `_scope` above and deliberately so: that one filters what this loop offers,
    this one binds what the child may take on its own. They carry the same value and answer
    different questions, and the gap between them is the whole finding — one measured wave
    delegated three items inside its PRD while its children self-claimed six outside it,
    including an ops item whose checklist mutates production.

    Empty when unscoped, so an unfiltered wave mints exactly the seat it minted before. A
    server that has never heard of `scope` drops it silently, which is why `until` refuses to
    run scoped against a server that ignores the filter (`check_scope_is_honoured`).
    """
    if line:
        # `mint_enrolment` takes `line`; `delegate` does not and drops it, which is why a line
        # wave binds its delegated seats `bound_only` instead (see `_delegate_next`).
        return {"line": line}
    return {"scope": prd} if prd else {}


def _delegate_scope(prd: str | None, line: str | None = None) -> dict:
    """What bounds a seat `delegate(seat=True)` mints (GRPH-827, GRPH-1697).

    `delegate` reads `scope` (a PRD) and nothing else, so a line cannot be put on its seat.
    A line wave's delegated child is bound to its line item instead, `bound_only`: once that
    item leaves `in_progress` the server refuses it every further claim, review included, so
    it cannot claim or review past the line. The line's reviews are staffed by review-only
    seats from `mint_enrolment`, which does carry the line.
    """
    if line:
        return {"bound_only": True}
    return {"scope": prd} if prd else {}


def _seed_ready(details: dict) -> bool:
    """Startable the way `get_backlog` means ready: next/backlog, no unfinished blocker.

    A file-cluster's `items[0]` is not that. Review, done, blocked, and an item whose brief
    still names an unfinished dependency are not seeds (GRPH-886). Status `blocked` is
    named first so a "Do not launch" row cannot be seeded even when a supervisor asks
    (GRPH-1032).
    """
    status = str(details.get("status") or "")
    if status == "blocked":
        return False
    if status not in ("next", "backlog"):
        return False
    brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
    if brief.get("blocked_by"):
        return False
    if str(details.get("blocker") or "").strip():
        return False
    return True


def _ready_rank(details: dict) -> int:
    """`next` before `backlog` among clean seeds (GRPH-1849).

    Anything else sorts after both. Clean candidates are only those two — `_seed_ready`
    already refused the rest — so a bounce remainder (GRPH-1024) keeps the treatment it
    had when it entered the candidate list. Ranking reorders that list; it does not
    decide who is on it.
    """
    status = str(details.get("status") or "")
    if status == "next":
        return 0
    if status == "backlog":
        return 1
    return 2


#: Named on the `delegated` event when a `next` seed was offered ahead of a `backlog` one.
NEXT_BEFORE_BACKLOG = "next before backlog"


def _attested_here(entry: dict, branch: str) -> bool:
    """Is this evidence entry about `branch`? (GRPH-983, reading 2)

    A CI attestation records the ref it ran on in its predicate detail — `CI passed on <branch>
    at <sha>` — so an attestation naming a DIFFERENT branch is about a different PR and says
    nothing about this item. An entry that names no branch is believed: receipts written before
    the ref was recorded are still good evidence, and refusing them would trade one false
    reading for another.
    """
    if not branch:
        return True
    named = str(entry.get("branch") or "").strip()
    if not named:
        # Receipts written before the field existed carry the ref only in the predicate prose.
        # Read as a fallback, never as the primary: a consumer that depended on this regex
        # would read every receipt as unnamed after a wording change, and unnamed is the
        # BELIEVED case — the guard would switch itself off silently.
        for pred in entry.get("predicates") or []:
            if not isinstance(pred, dict):
                continue
            found = re.search(r"CI passed on (\S+) at ", str(pred.get("detail") or ""))
            if found:
                named = found.group(1)
                break
    return not named or named == branch


def _tip(repo: Path, ref: str) -> str:
    """The commit `ref` names in this clone, or "" when git cannot say."""
    if not ref:
        return ""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=str(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _names_token(text: str, token: str) -> bool:
    """True when `token` appears as its own token, not as a prefix of a longer key."""
    if not token:
        return False
    return re.search(rf"(?<![\w/.-]){re.escape(token)}(?![\w/.-])", text) is not None


def _url_text_names_item(entry: dict, details: dict, propose_mod) -> bool:
    """Does this url receipt's own text say it is about this item?

    The supervisor writes "draft PR opened by gbfleet for <branch>". A receipt that
    names another item's key — "opened PR #803 for GRPH-891" on GRPH-890 — does not.
    """
    detail = str(entry.get("detail") or "")
    branch = str(details.get("branch") or "").strip()
    key = str(details.get("id") or "").strip()
    if branch and propose_mod._receipt_branch(detail) == branch:
        return True
    return _names_token(detail, key) or _names_token(detail, branch)


def _pr_text_names_item(pr: dict, item_id: str) -> bool:
    """Does the forge's title or body name this item, as its own token?

    A branch lookup returns the PR whose head is that branch. On a shared branch
    that PR is another item's merge: GRPH-890's branch `gb/p45-followups` resolves
    to PR #920, which names GRPH-990/995/996 and not GRPH-890. The head equalling
    the branch is how the forge found the PR, not proof it is this item's. An
    empty title and body names nothing, and that is not a match.
    """
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    return _names_token(text, item_id)


def _pr_label(pr: dict, selector: str) -> str:
    number = pr.get("number")
    if isinstance(number, int) or (isinstance(number, str) and str(number).isdigit()):
        return f"#{int(number)}"
    found = re.search(r"/pull/(\d+)", selector or str(pr.get("url") or ""))
    return f"#{found.group(1)}" if found else (selector or "PR")


def _merge_sha(pr: dict) -> str:
    got = pr.get("mergeCommit")
    if isinstance(got, dict) and str(got.get("oid") or "").strip():
        return str(got["oid"]).strip()
    return str(pr.get("headRefOid") or "").strip()


def _merged_line(pr: dict, selector: str, carrier: str) -> str:
    """"PR #900 (a url receipt) is MERGED at c0ffee000000" — carrier and sha, named."""
    sha = _merge_sha(pr)
    at = f" at {sha}" if sha else ""
    return f"PR {_pr_label(pr, selector)} ({carrier}) is MERGED{at}"


def _merged_pr_of(details: dict, repo: Path) -> str:
    """Why this item's own PR is MERGED, or "".

    Candidates, in order: the item's `pr` field (its own, by declaration), every
    `/pull/` url receipt, then the item's branch. A url receipt is believed only
    when its text names this item's key or its branch, or the forge reports
    `headRefName` equal to that branch. A PR found by the branch name is believed
    only when its title or body names this item — the head match is the lookup.
    A MERGED PR that fails its check gets `in_base_ignored` and is skipped, so a
    sibling receipt, or a sibling PR that shares the branch, cannot hide this
    item's own PR and cannot hold the item.

    The receipt stays. Evidence only appends, so an item already poisoned this way
    (GRPH-890, and any sibling of it) becomes delegable by not believing the
    receipt — there is nothing to retract.

    A declared `pr` is the only candidate when it is set. That is the PR the item
    named, and a url beside it is not a second opinion, the same rule `pr_selector`
    already uses. Only a definitive MERGED counts; an open PR or an unreachable
    forge is "".
    """
    from . import propose as propose_mod

    branch = str(details.get("branch") or "").strip()
    declared = str(details.get("pr") or "").strip()
    candidates: list[tuple[str, str, dict | None]] = []
    if declared:
        candidates.append((declared, "the item's pr", None))
    else:
        for entry in details.get("evidence") or []:
            if not isinstance(entry, dict) or entry.get("kind") != "url":
                continue
            url = str(entry.get("url") or "").strip()
            if "/pull/" not in url:
                continue
            candidates.append((url, "a url receipt", entry))
        if branch:
            candidates.append((branch, "the item's branch", None))

    item_id = str(details.get("id") or "")
    for selector, carrier, entry in candidates:
        pr, _err = propose_mod.view(repo, selector)
        if not isinstance(pr, dict):
            continue
        merged = str(pr.get("state") or "").upper() == "MERGED"
        if entry is not None:
            ours = _url_text_names_item(entry, details, propose_mod)
            head = str(pr.get("headRefName") or "").strip()
            # About this item only. `if False` here believes every url receipt.
            if not ours and not (branch and head == branch):
                if merged:
                    observe.emit(
                        "in_base_ignored", item=item_id,
                        detail=_merged_line(pr, selector, carrier),
                    )
                continue
        # About this item only. `if False` here believes every PR the branch names.
        # The head equalling the branch is how the forge found the PR, not proof.
        if carrier == "the item's branch" and not _pr_text_names_item(pr, item_id):
            if merged:
                observe.emit(
                    "in_base_ignored", item=item_id,
                    detail=_merged_line(pr, selector, carrier),
                )
            continue
        if merged:
            return _merged_line(pr, selector, carrier)
        if entry is None and carrier == "the item's pr":
            return ""
    return ""


def _in_base_reason(details: dict, repo: Path | None, base: str) -> str:
    """Why this item's work is already in `base`, or "" when it is not.

    The string names the signal that matched and what it believed (GRPH-1024), and
    for a forge match the carrier and the sha (GRPH-1023), so a hold can be read
    without the source. "" is "not in the base". No repo or no base is also "", and
    that is not a hold: a clone that cannot look must not read as merged. Empty also
    covers "this clone cannot tell" (`reaches` is None). `_already_in_base` is this
    answer as a bool.

    A git-merged item still `next` (waiting on sign-off) is not a new build.

    GRPH-930: a squash merge rewrites the SHA, so `reaches` returns False for a commit
    whose work IS in the base via the squash. When the forge says the PR is MERGED, the
    work is carried by the squash SHA — same fallback as `deps.check` (GRPH-868). Without
    it, a squash-merged item still `next` would be re-delegated and rebuilt for nothing.

    GRPH-983 closes two ways this said "delivered" about work that did not exist. Both cost
    real items, and both presented as a supervisor exiting `idle, spawned 0` with ready work
    on the board — the failure looking exactly like having nothing to do.

    1. **An empty branch.** A branch cut from the base and never committed to still points AT
       the base, so it is trivially an ancestor and `reaches` says True. A child that produced
       nothing marked its item delivered. Counting the branch's own commits does NOT separate
       the two — once a branch merges, `rev-list base..branch` is 0 for the same reason — so
       the branch's ancestry is treated as necessary and never sufficient: it needs a receipt
       that work existed. Wave p48a left GRPH-982/983/984/985 undelegable this way in one wave.

    2. **A sibling PR's attestation.** An attestation says CI ran green on a sha, not that the
       sha implements this item, and CI attaches receipts by scanning a PR body for item keys —
       so a PR that merely MENTIONS an id, including to say "this is not that item", leaves a
       merged sha here. GRPH-955 was made permanently undelegable by two of my own PRs that
       way, and evidence only appends, so it could not be undone: the work had to be re-filed
       as GRPH-981 and the item's bounce history was lost. An attestation that NAMES a branch
       is therefore only believed about that branch. One with no branch recorded is still
       believed, because refusing it would drop the receipts written before that was recorded.

    3. **A sibling PR's url, and a sibling PR that shares the branch (GRPH-1023).**
       GRPH-983 hardened the attestation. The url carrier was the same hole, and so is
       the branch lookup behind it: `gh pr view <branch>` returns whichever PR has that
       head. GRPH-890 carried one url whose text says it belongs to GRPH-891 (PR #803,
       head `fix/release-notes-squash`). Ignoring that url still left the branch
       `gb/p45-followups`, whose merged PR #920 names GRPH-990/995/996 and not GRPH-890.
       Believing it held the item and the wave exited idle. `_merged_pr_of` believes a
       url about this item only, and a branch-found PR only when its title or body names
       this item. The poisoned receipt stays and is not believed.
    """
    if not base or repo is None:
        return ""
    from .worktree import reaches as wt_reaches

    branch = str(details.get("branch") or "").strip()
    # COMMIT-BEARING only. A plain `note`, or a `test` receipt with no commit, says nothing
    # about whether a revision exists — and an item accumulates notes as a matter of course, so
    # "has evidence" was satisfied by any item anyone had written on. GRPH-983 itself carries
    # two notes, which would have held its own empty branch gb/p48a-1 under the first version
    # of this fix.
    usable = [e for e in (details.get("evidence") or [])
              if isinstance(e, dict) and str(e.get("commit") or "").strip()
              and _attested_here(e, branch)]

    # Ancestry is necessary, not sufficient (1): an empty branch is an ancestor too. A receipt
    # that work existed — a commit recorded for this branch, or this item's PR — is the second
    # signal, and git cannot supply it. The sentence names what was believed (GRPH-1024) and,
    # when this clone can name it, the tip sha (GRPH-1023).
    if branch and wt_reaches(repo, base, branch) is True:
        commits: list[str] = []
        for entry in usable:
            commit = str(entry.get("commit") or "").strip()
            if commit and commit not in commits:
                commits.append(commit)
        pr = str(details.get("pr") or "").strip()
        if commits or pr:
            believed: list[str] = []
            if commits:
                shown = ", ".join(commits[:3])
                if len(commits) > 3:
                    shown += f" (+{len(commits) - 3} more)"
                believed.append(f"commit receipt {shown}")
            if pr:
                believed.append(f"pr {pr}")
            sha = _tip(repo, branch)
            at = f" at {sha}" if sha else ""
            return (f"branch {branch} reaches {base}{at}; "
                    f"believed {' and '.join(believed)} says work existed")
    seen: list[str] = []
    for entry in usable:
        commit = str(entry.get("commit") or "").strip()
        if not commit or commit in seen:
            continue
        seen.append(commit)
        if wt_reaches(repo, base, commit) is True:
            kind = str(entry.get("kind") or "receipt")
            about = f" about {branch}" if branch else ""
            return (f"commit {commit} reaches {base}; "
                    f"believed a {kind} receipt{about}")
    # GRPH-930 / GRPH-1023. SHA ancestry says "not in base", but a squash merge rewrites
    # the SHA. Ask the forge about this item's own PR only — a sibling url, and a merged
    # PR found by the branch name that does not name this item, are not it. The carrier
    # and the sha come from `_merged_pr_of`; "believed the forge" names the signal
    # (GRPH-1024) so an operator can tell it from an ancestry hold.
    merged_line = _merged_pr_of(details, repo)
    if merged_line:
        return (f"{merged_line}; believed the forge, "
                f"because ancestry did not find the work in {base}")
    return ""


def _already_in_base(details: dict, repo: Path | None, base: str) -> bool:
    """True when `_in_base_reason` names a signal. The reason names the carrier."""
    return bool(_in_base_reason(details, repo, base))


def _hold(planner: Graphban, item_id: str, details: dict, absent: list[dict], base: str) -> bool:
    """Write the GRPH-950 hold onto the item: a blocker every claim path refuses.

    `delegated` only stops THIS loop offering the item. A child that `claim_cluster`s or
    `claim_next`s asks the server, and the server calls a done dependency met — so without a
    blocker the item this loop just held is the item a sibling child takes (SA-556). A blocker
    somebody else wrote is left alone: it already keeps the item out of reach, and it is theirs.
    """
    current = str(details.get("blocker") or "")
    if current and not deps.is_hold(current):
        return False
    text = deps.hold_text(item_id, absent, base)
    if current == text:
        return True
    try:
        planner.call("update_item", id=item_id, blocker=text)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unrecorded", item=item_id, detail=str(exc))
        return False
    return True


def _lift(planner: Graphban, item_id: str) -> None:
    """Clear a GRPH-950 hold. Only ever called for items this module held."""
    try:
        got = planner.call("get_item_details", id=item_id) or {}
        if isinstance(got, dict) and deps.is_hold(str(got.get("blocker") or "")):
            args: dict = {"id": item_id, "blocker": ""}
            # GRPH-2351: writing the hold moved the item to `blocked`; clearing the text alone
            # left it there, and the drain read it as not ready and exited stuck.
            if str(got.get("status") or "") == "blocked":
                args["status"] = "next"
            planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unlifted", item=item_id, detail=str(exc))


def _review_waits_on_live(wave: Wave, unheld: list, live: list, *,
                          review_spawned: list | tuple = (), gate: str | None = None) -> list[str]:
    """Name what an unheld review row is waiting on (GRPH-1349, GRPH-1387). Logged once per
    row and reason, so a ten-minute wait is one line.

    Since GRPH-1374 a live builder does not hold a review spawn, so only two things do, and
    only those are named: a review spawn of ours that has not claimed yet ("reviewer pid N
    not yet claimed"), and the memory gate (`gate`, its reason). A child that is reviewing
    the row, or that built it and is still finishing, is never what the row waits on.
    """
    out: list[str] = []

    def _say(rid: str, line: str, pid, item: str) -> None:
        out.append(line)
        if line not in wave.review_waits:
            wave.review_waits.append(line)
            observe.emit("review_waits_on_live_child", review=rid,
                         pid=pid, item=item, gate=gate or "")

    for row in unheld:
        rid = str(row["id"])
        named = False
        for child in live:
            if child not in review_spawned or _child_touches(child, rid):
                continue
            if _has_claimed(child):
                continue
            pid = getattr(getattr(child, "process", None), "pid", None)
            _say(rid, f"{rid}: review waits on reviewer pid {pid} not yet claimed",
                 pid, "no item yet")
            named = True
        if gate and not named:
            _say(rid, f"{rid}: review waits on the memory gate ({gate})", None, "")
    return out


def _review_busy(live: list, review_spawned: list | tuple) -> bool:
    """A review spawn of ours that has not claimed yet blocks another (GRPH-1374): it has
    not said which rows it is taking, so a second would stack reviewers on the same rows.

    One that HAS claimed does not (GRPH-1413). It holds its rows, `review_held` keeps them
    out of the next spawn's reach, and the rows nobody holds should not wait the 15-30
    minutes its review takes. The memory gate and child cap still apply to every spawn.
    """
    return any(c in review_spawned and not _has_claimed(c) for c in live)


def _has_claimed(child) -> bool:
    """A reviewer's claims are `review_items`; `held_items` is build leases only, which a
    review-only seat never has (GRPH-1413 bounce). A builder's `held_items` still counts."""
    return any(i for i in (list(getattr(child, "review_items", None) or [])
                           + list(getattr(child, "held_items", None) or [])))


def _child_touches(child, item_id: str) -> bool:
    """Whether `child` holds, held, or was bound to `item_id`: its reviewer or its builder."""
    seen = list(getattr(child, "held_items", None) or [])
    seen += list(getattr(child, "ever_held", None) or [])
    got = getattr(child, "assigned", None)
    if isinstance(got, dict) and got.get("item"):
        seen.append(got["item"])
    return item_id in {str(i) for i in seen if i}


def _release_delegated(delegated: set[str], owners: dict[str, object], finished: list,
                       held: dict[str, list[str]]) -> None:
    """GRPH-1315. Let the server decide again about items whose child has exited.

    Released: an item handed to a child in `finished`, and an item marked without a child
    (a refused bound seat, a spawn that failed) that no GRPH-798 hold explains — the exit
    is the moment the server's answer may have changed. Kept: an item a still-running child
    has, and a held item, which a merge lifts instead. A released item that is in review or
    done is not delegable; `_delegate_next` reads it and counts it as an occupier, which is
    what it is.
    """
    gone = {id(c) for c in finished}
    for item_id in list(delegated):
        owner = owners.get(item_id)
        if owner is not None and id(owner) not in gone:
            continue
        if owner is None and item_id in held:
            continue
        delegated.discard(item_id)
        owners.pop(item_id, None)
        observe.emit("delegation_released", item=item_id,
                     detail=f"{item_id}: its child exited; the server decides whether it is offered again")


def _adopt_holds(planner: Graphban, held: dict[str, list[str]], delegated: set[str],
                 *, prd: str | None = None) -> None:
    """Holds an earlier wave wrote, taken over so this wave lifts them when their PR merges.

    A blocker nobody re-checks strands its item after the merge it waits on — worse than the
    duplicate it prevented, because it looks deliberate.
    """
    for item_id, _blocker in _held_on_server(planner, prd=prd):
        if item_id not in held:
            held[item_id] = []
            delegated.add(item_id)


def _resume_holds(planner: Graphban, held: dict[str, list[str]], delegated: set[str],
                  repo: Path | None, base: str, *, prd: str | None = None) -> None:
    """Adopt the holds earlier runs wrote and re-check them NOW, before the first tick.

    GRPH-1182: not a recheck period later. Under `gbfleet service` every run is a fresh
    process that may exit idle well inside that period, so a hold whose dependency an
    earlier run merged was lifted by nobody.
    """
    _adopt_holds(planner, held, delegated, prd=prd)
    _recheck_holds(planner, held, delegated, repo, base)


def _prd_arg_refused(exc: BaseException) -> bool:
    text = f"{exc} {getattr(exc, 'hint', '')}".lower()
    return "prd_id" in text or "does not take" in text


def _held_on_server(planner: Graphban, *, prd: str | None = None) -> list[tuple[str, str]]:
    """Every GRPH-950 hold the server carries, as (item, blocker). Empty when unreadable.

    The search matches on blocker text, but a row that does not carry `blocker` says nothing
    about it (GRPH-1182): `search_items` full rows omitted the field, so every hit read as
    unheld and no later run ever adopted, re-checked or lifted a hold. Such a row is confirmed
    against `get_item_details`, the read that does carry it, never dropped as clean.

    When the wave names a PRD the search is scoped to it (GRPH-1645). An old server
    that refuses `prd_id` is retried without it and the rows are filtered here.
    """
    args: dict = {"query": deps.HOLD_MARK, "limit": 200, "fields": "full"}
    if prd:
        args["prd_id"] = prd
    try:
        got = planner.call("search_items", **args) or {}
    except ToolFailed as exc:
        if not (prd and _prd_arg_refused(exc)):
            return []
        try:
            got = planner.call(
                "search_items", query=deps.HOLD_MARK, limit=200, fields="full") or {}
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return []
    except (NotPermitted, ServerUnreachable):
        return []
    out: list[tuple[str, str]] = []
    for row in (got.get("results") if isinstance(got, dict) else None) or []:
        item_id = str(row.get("id") or "") if isinstance(row, dict) else ""
        if not item_id:
            continue
        named = row.get("prd_id") if isinstance(row, dict) else None
        if prd and named is not None and str(named) != prd:
            continue
        if "blocker" in row:
            blocker = str(row["blocker"] or "")
        else:
            try:
                details = planner.call("get_item_details", id=item_id) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable):
                continue
            blocker = str(details.get("blocker") or "") if isinstance(details, dict) else ""
        if deps.is_hold(blocker):
            out.append((item_id, blocker))
    return out


def _prd_status(planner: Graphban, prd: str) -> str | None:
    """The PRD's status, or None when this read did not say. Missing is not closed."""
    try:
        got = planner.call("get_prd", prd_id=prd) or {}
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None
    if not isinstance(got, dict):
        return None
    status = got.get("status")
    return status if isinstance(status, str) and status else None


def _open_in_prd(planner: Graphban, prd: str) -> int | None:
    """How many items in `prd` are still open, or None when the server did not say.

    Trusts `total` only. A page without an int total, a row that names another
    PRD, or a server that refuses `prd_id` is unknown — the caller keeps the
    ordinary loop. Unknown is not zero: zero is what stops a service.
    """
    total = 0
    for status in _OPEN_STATUSES:
        try:
            got = planner.call(
                "search_items", status=status, prd_id=prd, fields="full", limit=1,
            ) or {}
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return None
        if not isinstance(got, dict) or not isinstance(got.get("total"), int):
            return None
        for row in got.get("results") or []:
            if not isinstance(row, dict):
                continue
            named = row.get("prd_id")
            if named is not None and str(named) != prd:
                return None
        total += got["total"]
    return total


def _quiet_prd(planner: Graphban, prd: str | None, merger, wave: Wave,
               leave: Callable[..., Report]) -> Report | None:
    """A PRD with nothing open exits without the history scan (GRPH-1645).

    None means the ordinary loop still has to run: the server did not say, the
    PRD still has an open item, or a merge is still in flight. A closed PRD
    stops on this cycle. An empty one stops only after `QUIET_CYCLES` service
    restarts. A one-off `until` reports idle and unloads nothing. A blocked-only
    PRD has an open count above zero and is not this path.
    """
    if not prd:
        return None
    status = _prd_status(planner, prd)
    opened = _open_in_prd(planner, prd)
    if opened is None:
        return None
    from . import service as service_mod

    drain = service_drain(prd)
    if opened > 0:
        if drain is not None:
            service_mod.reset_quiet_cycle(drain["service"])
        return None
    if merger.enabled:
        merger.tick(wave)
        if _merge_pending(merger, wave):
            return None
    if status == "closed":
        if drain is not None:
            service_mod.stop_restarting(drain["service"])
        return leave(service_mod.REASON_PRD_CLOSED, 0, review=[], waits=[])
    if drain is None:
        return leave("idle", 0, review=[], waits=[])
    cycles = service_mod.note_quiet_cycle(drain["service"], prd)
    if cycles >= service_mod.QUIET_CYCLES:
        service_mod.stop_restarting(drain["service"])
        return leave(service_mod.REASON_NO_OPEN, 0, review=[], waits=[])
    return leave("idle", 0, review=[], waits=[])


def _dependencies_not_done(planner: Graphban, item_id: str) -> list[dict]:
    """Dependency rows whose status is not `done`.

    `deps.check` only sees done rows: a done-but-unmerged dependency is the gap
    `blocked_by` cannot see. When `merge.reopen_on_red` moves that row back to next,
    in_progress or review, it drops out of `deps.check`, and an empty absent list is
    not "in base" (GRPH-1605). A failed read is empty — not evidence the work is
    unfinished. A row that does not say its status is not counted: absence is not
    "not done".
    """
    try:
        got = planner.call("get_item_details", id=item_id) or {}
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return []
    # A dependency link reads `a` depends on `b`. `related_work` returns both
    # directions with no direction field, so it would count an item's dependents as
    # its dependencies (GRPH-1866): only links where this item is `a` count.
    out: list[dict] = []
    seen: set[str] = set()
    for link in (got.get("links") if isinstance(got, dict) else None) or []:
        if not isinstance(link, dict) or link.get("type") != "dependency":
            continue
        if str(link.get("a") or "") != item_id:
            continue
        dep_id = str(link.get("b") or "")
        if not dep_id or dep_id in seen:
            continue
        seen.add(dep_id)
        try:
            row = planner.call("get_item_details", id=dep_id) or {}
        except (ToolFailed, NotPermitted, ServerUnreachable):
            continue
        status = row.get("status") if isinstance(row, dict) else None
        if not isinstance(status, str) or not status or status == "done":
            continue
        out.append({"id": dep_id, "status": status})
    return out


def _rework_line(item_id: str, rows: list[dict]) -> str:
    ids = [str(r.get("id") or "") for r in rows if r.get("id")]
    if len(ids) == 1:
        who = f"{ids[0]}'s rework"
    else:
        who = " and ".join(f"{i}'s rework" for i in ids)
    return f"{item_id}: waiting on {who}"


def _keep_for_rework(planner: Graphban, item_id: str, rows: list[dict]) -> None:
    """Keep a hold whose dependency left `done`, and say it is waiting on rework.

    A blocker somebody else wrote is left alone. The text still carries the hold
    mark, so a later merge can lift it and a person's blocker cannot be cleared
    by mistake.
    """
    line = _rework_line(item_id, rows)
    observe.emit("delegate_held", item=item_id, detail=line)
    text = f"{line}. Do not copy that work in. {deps.HOLD_MARK}"
    try:
        got = planner.call("get_item_details", id=item_id) or {}
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unrecorded", item=item_id, detail=str(exc))
        return
    current = str(got.get("blocker") or "") if isinstance(got, dict) else ""
    if current and not deps.is_hold(current):
        return
    if current == text:
        return
    try:
        planner.call("update_item", id=item_id, blocker=text)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unrecorded", item=item_id, detail=str(exc))


def _recheck_holds(planner: Graphban, held: dict[str, list[str]], delegated: set[str],
                   repo: Path | None, base: str) -> None:
    """Lift a hold only when every dependency is done and in `base`.

    Merged by `--merge`, by a person, or by a squash the forge reports (GRPH-950).
    Still missing stays held. A dependency that is not done stays held too
    (GRPH-1605): reopen_on_red drops it out of the done-but-unmerged set, and that
    absence used to read as "in origin/main".
    """
    if not base or repo is None:
        return
    for item_id in list(held):
        rework = _dependencies_not_done(planner, item_id)
        if rework:
            _keep_for_rework(planner, item_id, rework)
            held[item_id] = [str(r.get("id") or "") for r in rework]
            continue
        absent, _ = deps.check(planner, item_id, repo, base)
        if absent:
            continue
        _lift(planner, item_id)
        held.pop(item_id, None)
        delegated.discard(item_id)
        observe.emit("hold_lifted", item=item_id,
                     detail=f"{item_id}: its dependencies are in {base}; offered again")


#: How often a running wave re-asks whether a held item's dependency has merged. The check is
#: a `related_work` read and, for an unmerged commit, one `gh pr view` per held item.
HOLD_RECHECK_SECONDS = 60


def _touchpoints_of(details: dict) -> list[str]:
    return [str(t) for t in (details.get("touchpoints") or []) if str(t).strip()]


#: GRPH-2254. One `_Repeats` per item: the same item outside this repo, with the same missing
#: paths, is said once and then on the heartbeat, not on every tick of a drain that runs all day.
_outside: dict[str, "_Repeats"] = {}
#: Sentinel: the base tree has not been read on this pass yet.
_UNREAD = object()


def _base_tree(repo: Path | None, base: str) -> tuple[set[str], set[str]] | None:
    """Every file in `base`, and every directory holding one. None when git cannot say.

    The tree is the one a child's branch is cut from, so it is the repo the child would
    build in — not the working tree, which can carry untracked files the branch never sees.
    """
    if repo is None or not base:
        return None
    try:
        proc = subprocess.run(["git", "ls-tree", "-r", "--name-only", "-z", base],
                              cwd=str(repo), capture_output=True, text=True)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    files = {f for f in proc.stdout.split("\0") if f}
    dirs: set[str] = {""}
    for f in files:
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    return files, dirs


def _touchpoint_present(tp: str, files: set[str], dirs: set[str]) -> bool:
    """Does this touchpoint belong to the tree: the path, a glob match, or its parent dir."""
    path = tp.strip()
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/").rstrip("/")
    if path in ("", "."):
        return True
    if path in files or path in dirs:
        return True
    if any(ch in path for ch in "*?["):
        if any(fnmatch.fnmatchcase(f, path) for f in files):
            return True
        if any(fnmatch.fnmatchcase(d, path) for d in dirs if d):
            return True
        # A glob whose literal directory exists (`routers/*.py` with nothing matching yet)
        # still names a place in this repo.
        literal = path.split("/")
        head = []
        for part in literal[:-1]:
            if any(ch in part for ch in "*?["):
                break
            head.append(part)
        else:
            return "/".join(head) in dirs
        return False
    # A new file in a directory that exists.
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    return parent in dirs


def _outside_repo(details: dict, tree: tuple[set[str], set[str]] | None) -> list[str]:
    """The item's touchpoints when not one of them belongs to `tree`, else [] (GRPH-2254).

    An item with no touchpoints, or a tree git could not read, is never outside: "cannot
    tell" must not stop a drain, and the item would be delegated exactly as before.
    """
    if tree is None:
        return []
    tps = _touchpoints_of(details)
    if not tps:
        return []
    files, dirs = tree
    if any(_touchpoint_present(tp, files, dirs) for tp in tps):
        return []
    return tps


def _note_outside(item_id: str, missing: list[str], base: str) -> None:
    """One `outside_repo` event per change for this item (the `_Repeats` rule)."""
    key = "\n".join(sorted(missing))
    if _outside.setdefault(item_id, _Repeats()).changed(key):
        observe.emit("outside_repo", item=item_id,
                     detail=(f"{item_id}: none of its touchpoints is in {base} "
                             f"({', '.join(missing)}); not delegated — it belongs to another "
                             "repo, and is left as it is for a drain there"))


def _settle_outside(item_id: str) -> None:
    """The item is in this repo now: its next skip reports at once."""
    rep = _outside.pop(item_id, None)
    if rep is not None:
        rep.clear()


def _offer_merged_for_review(planner: Graphban, item_id: str, details: dict, base: str) -> bool:
    """Move a git-merged, unsigned item to `review` so the drain staffs a reviewer (GRPH-1408).

    The work is already in `base`, so there is nothing to build — only a review to do,
    against what the base carries. True when the server accepted the move. A refusal is
    reported and False returned, and the caller holds the item as before: a hold is the
    honest fallback, never a silent drop.
    """
    branch = str(details.get("branch") or "").strip()
    where = f" (branch {branch})" if branch else ""
    note = (f"gbfleet: already in {base}{where} but unsigned — offered for review against the "
            f"merge in {base}, not rebuilt (GRPH-1408)")
    try:
        planner.call("update_item", id=item_id, status="review",
                     evidence=[{"kind": "note", "detail": note}])
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_offer_refused", item=item_id,
                     detail=f"{item_id} is git-merged and unsigned; moving it to review was "
                            f"refused: {exc}")
        return False
    observe.emit("review_offered", item=item_id, detail=note)
    return True


def _exited_build_items(child) -> list[str]:
    """Items a child built or was bound to build. Review claims are not its build work."""
    seen = list(getattr(child, "held_items", None) or [])
    seen += list(getattr(child, "ever_held", None) or [])
    got = getattr(child, "assigned", None)
    if isinstance(got, dict) and got.get("state") == "claimed" and got.get("item"):
        seen.append(got["item"])
    reviews = {str(i) for i in (getattr(child, "review_items", None) or []) if i}
    out: list[str] = []
    for item in seen:
        item = str(item or "")
        if item and item not in reviews and item not in out:
            out.append(item)
    return out


def _track_exits(exited: dict[str, dict], finished: list) -> None:
    """GRPH-1919. Remember what each exited child built, so the drain can settle it.

    A child that exits without its status call leaves its item `in_progress` with nobody
    holding it. Every later poll read that as an empty board and the item sat for hours.
    """
    for child in finished:
        label = f"{child.adapter} pid {child.pid} ({child.agent_id or 'unregistered'})"
        for item in _exited_build_items(child):
            exited.setdefault(item, {"child": label, "branch": str(child.branch or "")})


def _hand_exited_to_review(planner: Graphban, item: str, seen: dict, head: str, url: str,
                           agent_id: str) -> bool:
    """Move an exited child's green item to `review`. False when the server refused."""
    note = (f"gbfleet: child {seen['child']} exited with {item} still in_progress; "
            f"its PR {url} head {head[:12]} carries suite_green, so the drain moved it to "
            "review (GRPH-1919)")
    args: dict = {"id": item, "status": "review",
                  "evidence": [{"kind": "note", "detail": note, "url": url}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("exited_handoff_refused", item=item,
                     detail=f"{item}: moving it to review after {seen['child']} exited was "
                            f"refused: {exc}")
        return False
    observe.emit("exited_handoff", item=item, commit=head, detail=note)
    return True


def _settle_exited(planner: Graphban, exited: dict[str, dict], wave: Wave, repo: Path,
                   agent_id: str) -> tuple[list[str], bool]:
    """GRPH-1919. `(wait lines, CI still running)` for items an exited child left in_progress.

    - Not `in_progress` any more: the child (or a person) moved it on. Forgotten.
    - Its branch was not proposed (the touchpoint gate, a mixed branch, ...): a wait that
      names the item under the gate's reason. The cycle is not `idle`.
    - An open PR whose head carries a passing `suite_green`: moved to `review` with a note
      naming the child and the head. That is the hand-off the child never made.
    - An open PR whose CI has not attested yet: a wait. While a run is in progress the
      cycle stays open, as it does for a review row whose CI is running (GRPH-1417).
    - No PR and no gate: nothing for the drain to hand off; the server's lease lapse is
      the answer. Forgotten, with one observe line.

    An unreadable item is kept: unknown is not settled.
    """
    from . import propose
    from .heartbeat import _same_commit

    lines: list[str] = []
    pending = False
    for item, seen in list(exited.items()):
        try:
            row = planner.call("get_item_details", id=item)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            watchdog_mod.current.retry("get_item_details(exited)", exc)
            continue
        if not isinstance(row, dict) or row.get("status") != "in_progress":
            exited.pop(item, None)
            continue
        branch = str(row.get("branch") or "").strip() or seen["branch"]
        gate = wave.unproposed.get(branch) or wave.unproposed.get(seen["branch"])
        if gate:
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"{branch} not proposed — {gate}")
            continue
        url = _linked_pr(row)
        if not url:
            exited.pop(item, None)
            observe.emit("exited_in_progress", item=item,
                         detail=f"{item}: in_progress after {seen['child']} exited, with no "
                                "PR to hand to review")
            continue
        head = _tip(repo, branch)
        if head and any(_same_commit(head, c) for c in propose.green_commits(row)):
            if _hand_exited_to_review(planner, item, seen, head, url, agent_id):
                exited.pop(item, None)
                continue
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"{head[:12]} carries suite_green but moving it to review was refused")
            continue
        if head and any(_same_commit(head, c) for c in propose.red_commits(row)):
            lines.append(f"{item}: in_progress after its child {seen['child']} exited; "
                         f"CI is red at {head[:12]} ({url})")
            continue
        state, _ci_head, _job = ci_verdict(repo, branch)
        if state == "pending":
            pending = True
        lines.append(f"{item}: in_progress after its child {seen['child']} exited; waits on "
                     f"suite_green at {head[:12] or 'an unread head'} ({url})")
    return lines, pending


def _holds_sentence(item_id: str, areas: list[str]) -> str:
    """"SA-576 holds CueQueue.tsx, styles/queue.css" (GRPH-951) — the files, named."""
    if not areas:
        return f"{item_id} declares no touchpoints, so it holds its whole cluster"
    return f"{item_id} holds {', '.join(areas)}"


def _live_builder(item_id: str, details: dict, live: list | None,
                  owners: dict[str, object] | None) -> object | None:
    """GRPH-1414. A running child of this loop that is already building `item_id`, else None.

    A child busy in a long tool call (a test run) does not heartbeat; the server lease lapses
    and re-offers the item. The child is still alive and still on it, so a second delegation
    would put two builders on one item. Matched three ways: the child this loop handed the
    item to, a child whose roster reading holds or held it, a child on the item's branch.
    """
    branch = str(details.get("branch") or "")
    owner = (owners or {}).get(item_id)
    for child in live or []:
        if not getattr(child, "running", False):
            continue
        if child is owner or _child_touches(child, item_id):
            return child
        if branch and getattr(child, "branch", None) == branch:
            return child
    return None


def _delegate_next(
    planner: Graphban,
    agent_id: str,
    wave_name: str,
    delegated: set[str],
    request: str | None,
    prd: str | None = None,
    repo: Path | None = None,
    base: str = "",
    line: str | None = None,
    held: dict[str, list[str]] | None = None,
    merger: Merger | None = None,
    bound_out: dict | None = None,
    live: list | None = None,
    owners: dict[str, object] | None = None,
    skip: set[str] | None = None,
    in_base: dict[str, str] | None = None,
    acknowledge_reach: set[str] | None = None,
    scopes: "list[sched.Scope] | None" = None,
    ours: set[str] | None = None,
    live_scopes: dict | None = None,
    owner: "sched.CycleOwners | None" = None,
    spend: dict | None = None,
    leased: dict | None = None,
    leases: "heartbeat_mod.DrainLeases | None" = None,
    refused_text: dict[str, str] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Write the delegation for the seed of the next free cluster, before its seat is minted.

    GRPH-2396. With `scopes` (a multi-scope drain) the clusters are the drain's, in the
    drain's order (blocking line fix, scope priority, oldest ready), with any whose scopes
    are all at their ceiling left out; the seat is bound to the scope the cluster was seated
    under, not to a wave-wide `prd`/`line`.

    PRD-35 D12. Returns the item id, or None when there was nothing to delegate — a seat
    spawned without an item makes no `delegate` call, and that absence is the honest
    record: the divvy will decide what the child actually claims.

    Lane and tier come from the brief unless `--tier` was given. This loop is a program;
    "follow the suggestion" is its stated policy (D5 forbids the SERVER defaulting, not a
    harness choosing to agree). A refused delegate — another planner's open one, a bounce
    pin — is reported and the spawn goes ahead; a delegation the child never claims reads
    `expired` on Live rather than being papered over here.

    GRPH-2400. `spend` is this cycle's `spend.DrainSpend.verdict()`: a scope it stops is not a
    candidate, and with the shared cap reached nothing is delegated at all.

    GRPH-2430. `refused_text` is `{item: _refusal_print(details)}` for the items the server
    refused on an earlier pass. A refused item stays in `delegated` so the loop does not
    spin on it, but it is re-read on every pass: once its text no longer matches what was
    refused (the planner edited out the reach signal), it is offered again with the text
    just read. Refused again, the row names the current refusal, not the cached one.
    """
    if scopes is not None and spend is not None:
        scopes = _spend_gate(scopes, spend)
        if not scopes:
            return None, None, None
    try:
        clusters = _clusters(planner, prd, line, scopes=scopes, ours=ours, owner=owner,
                             leased=leased)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("delegate_skipped", detail=f"collision_clusters: {exc}")
        return None, None, None
    scope_kind: dict[str, str] = {}
    if scopes is not None:
        # Ceilings and order only: how MANY seats is `_wanted_workers`' answer, and this call
        # delegates one. Every free cluster whose scope has room stays a candidate, so a seed
        # refused below falls through to the next one in the drain's order.
        free, _held = _free_and_blocked(clusters)
        seated = sched.plan(free, scopes, live_n=0, max_workers=len(free), capacity=None,
                            live_scopes=live_scopes)
        clusters = {**clusters, "clusters": seated.chosen}
        scope_kind = {s.key: s.kind for s in scopes}
    # GRPH-1753. Cooled items failed this pass. They are not delegated: the next
    # pass retries them. Hiding them here is what lets the rest of the pass spawn.
    aside = skip or set()
    seed: str | None = None
    lane = "backend"
    want = str(request or "cheap")
    # Prepared in server order, delegated after every cluster has a seed. A `next`
    # seed in a later cluster has to be visible before the first `delegate` call,
    # or the one free slot is already spent on an earlier backlog member (GRPH-1849).
    prepared: list[dict] = []
    # GRPH-2254: the base tree, read once per pass and only when a seed reaches the check.
    tree: object = _UNREAD
    for cluster in clusters.get("clusters") or []:
        if not isinstance(cluster, dict) or cluster.get("held_by"):
            continue
        items = [i for i in (cluster.get("items") or []) if isinstance(i, str) and i]
        if not items:
            continue
        # GRPH-886: seeds are DAG-ready members, not items[0]. A review member, or an
        # unsigned next/backlog member already in `--base`, occupies what it touches. Do not
        # mark it delegated — hiding the merged id would make a colliding sibling the seed on
        # the next tick (SA-467/470).
        #
        # GRPH-1024: a next/backlog member that carries a bounce is the exception. Its
        # earlier work being in the base does not mean the item is finished — the bounce
        # is the remainder — and occupying its files is what made the queue behind it
        # undelegable. It stays a candidate.
        #
        # GRPH-951: ITS files, not the whole cluster. A cluster is joined by transitivity, and
        # SA-576 in review idled a wave of screens whose files it never named. A sibling whose
        # touchpoints collide with no occupier's (by the server's rule, mirrored in
        # `touchpoints.collide`) is still buildable.
        details_for: dict[str, dict] = {}
        occupiers: dict[str, list[str]] = {}
        for item_id in items:
            if item_id in aside:
                continue
            recheck = (item_id in delegated and refused_text is not None
                       and item_id in refused_text)
            if item_id in delegated and not recheck:
                continue
            try:
                got = planner.call("get_item_details", id=item_id) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
                observe.emit("delegate_refused", item=item_id, detail=str(exc))
                continue
            if not isinstance(got, dict):
                continue
            if recheck:
                # GRPH-2430. Same text as the refusal: the server will say the same thing,
                # so it is not asked again. Changed text: offered again, as read now.
                if _refusal_print(got) == refused_text.get(item_id):
                    continue
                delegated.discard(item_id)
                refused_text.pop(item_id, None)
                observe.emit("delegate_reread", item=item_id,
                             detail=f"{item_id}: text changed since its delegation was "
                                    "refused; offered again")
            details_for[item_id] = got
            status = str(got.get("status") or "")
            if status == "review":
                occupiers[item_id] = _touchpoints_of(got)
            elif status in ("next", "backlog"):
                why = _in_base_reason(got, repo, base)
                # A bounce is a request for new work. `bounce_reason` is never cleared
                # (GRPH-378), so "bounced" is readable and "bounce already addressed" is
                # not. Re-delegating a hand-merged bounce is the cheaper of the two errors.
                bounced = str(got.get("bounce_reason") or "").strip()
                if why and bounced:
                    observe.emit(
                        "delegate_remainder", item=item_id,
                        detail=(f"{item_id}: bounce asks for the remainder; "
                                f"earlier work is in {base} ({why})"),
                    )
                elif why:
                    occupiers[item_id] = _touchpoints_of(got)
                    if in_base is not None:
                        in_base[item_id] = why
                    # GRPH-1408: merged but unsigned is unreviewed work in the base. Holding it
                    # forever left GRPH-1359 waiting on a reviewer started by hand. Moved to
                    # `review`, it is a review row, and the drain staffs a reviewer for it.
                    if _offer_merged_for_review(planner, item_id, got, base):
                        delegated.add(item_id)
                        continue
                    # GRPH-1023: the carrier and the sha, so the next operator can see which
                    # receipt did it rather than reading this function.
                    observe.emit(
                        "delegate_held", item=item_id,
                        detail=f"already in {base} (unsigned, git-merged): {why}; "
                               + _holds_sentence(item_id, occupiers[item_id]),
                    )
        for item_id in occupiers:
            details_for.pop(item_id, None)
        for item_id in list(details_for):
            by = [o for o, mine in occupiers.items()
                  if tp_mod.collide(_touchpoints_of(details_for[item_id]), mine)]
            if by:
                observe.emit("delegate_held", item=item_id,
                             detail="; ".join(_holds_sentence(o, occupiers[o]) for o in by))
                details_for.pop(item_id)
        # GRPH-950: EVERY ready member is dependency-checked, not only the seed. A bound child
        # may `claim_cluster` its seed's neighbours, and `claim_next` hands out whatever the
        # server calls ready — which a done-but-unmerged dependency is. A held member gets a
        # blocker, which every claim path refuses, so the check binds on all of them rather
        # than on the one item this loop happens to delegate.
        clean: list[str] = []
        for candidate in items:
            if candidate in delegated or candidate in aside or candidate not in details_for:
                continue
            details = details_for[candidate]
            if not _seed_ready(details):
                continue
            # GRPH-2254. A line or PRD can span repos, so the scope does not say an item
            # belongs HERE. Not one touchpoint in the tree a child is cut from: skipped,
            # unwritten and unmarked, so a drain on the right repo can still take it.
            if tree is _UNREAD:
                tree = _base_tree(repo, base)
            missing = _outside_repo(details, tree)
            if missing:
                _note_outside(candidate, missing, base)
                continue
            _settle_outside(candidate)
            # GRPH-1414. Not marked delegated: when that child exits the item is offered again.
            if (builder := _live_builder(candidate, details, live, owners)) is not None:
                observe.emit("redelegate_skipped_live_child", item=candidate,
                             detail=f"{candidate}: child {getattr(builder, 'branch', '?')} is still "
                                    "running on it; not delegated again")
                continue
            # GRPH-798. A child branches from `base`, so an item whose finished dependency is not
            # THERE would be built without it. SKIPPED, not fatal: the rest of the wave is still
            # buildable, and stopping would turn one unmerged branch into an idle fleet.
            absent, unknown = deps.check(planner, candidate, repo, base) if base else ([], [])
            if absent:
                observe.emit("delegate_held", item=candidate,
                             detail=deps.explain(candidate, absent, base))
                _hold(planner, candidate, details, absent, base)
                # Marked delegated so the next tick does not re-offer it and spin. It is held for
                # this wave, not refused forever — a merge changes the answer, and under
                # `--merge` (GRPH-846) the dependency it names is the next merge to finish.
                delegated.add(candidate)
                if held is not None:
                    held[candidate] = [str(d.get("id") or "") for d in absent]
                if merger is not None:
                    merger.note_hold(absent)
                continue
            for row in unknown:
                # Reported and NOT acted on. "I have never seen that commit" is not evidence that
                # the work is missing, and refusing on it would stop every wave on a fresh clone.
                observe.emit("dependency_unresolved", item=candidate,
                             detail=f"{row['id']}'s commit is not in this clone; not checked")
            clean.append(candidate)
        # Server order, so a later stable sort keeps first-ready-by-id within one status.
        prepared.append({"clean": list(clean), "details_for": details_for,
                         "seat_scope": str(cluster.get("seat_scope") or ""),
                         "items": list(items)})
    old_first: str | None = None
    old_details: dict | None = None
    for row in prepared:
        # Stable: within one status the list stays in the server's order.
        row["ranked"] = sorted(
            row["clean"], key=lambda cid: _ready_rank(row["details_for"][cid]))
        if old_first is None and row["clean"]:
            # Who the old walk would have seeded: first clean member, first cluster.
            old_first = row["clean"][0]
            old_details = row["details_for"]
    # A cluster with no clean seed sorts last and is skipped below. Same seed status
    # keeps the server's cluster order.
    ordered = sorted(
        prepared,
        key=lambda row: (
            _ready_rank(row["details_for"][row["ranked"][0]]) if row["ranked"] else 2
        ),
    ) if scopes is None else [row for row in prepared if row["ranked"]]
    # GRPH-2396: a drain's clusters are already in the drain's order (line fix, priority,
    # age), and re-sorting by the seed's status would let a `next` seed of a low-priority
    # scope jump a high-priority one. Within a cluster the `next`-first rank still holds.
    for row in ordered:
        details_for = row["details_for"]
        for candidate in row["ranked"]:
            # GRPH-2411. Several hosts serve one drain: the cluster is leased from the server
            # before it is seated, and the server grants it to one host only. Refused (another
            # host holds it, or a lapsed one is held for a person) or unread, this cluster is
            # not seated here; the next one in the drain's order is offered.
            if leases is not None and not leases.acquire(candidate, row["items"]):
                break
            details = details_for[candidate]
            brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
            lane = str(((brief.get("lane") or {}).get("value")) or "backend")
            suggested = brief.get("tier") if isinstance(brief.get("tier"), dict) else {}
            want = str(request or suggested.get("value") or "cheap")
            # GRPH-933. A bounce that NAMED the tier the work needs outranks `--tier`: the
            # flag is a default for unknown work, and re-seating at a tier a reviewer has
            # already said cannot do it is the loop this closes (a cheap child bounced for a
            # sabotage receipt it cannot produce, re-seated cheap, bounced again).
            if suggested.get("basis") == "needs_tier" and suggested.get("value") \
                    and str(suggested["value"]) != want:
                observe.emit("tier_raised", item=candidate,
                             detail=f"{candidate}: last bounce needs_tier={suggested['value']}; "
                                    f"requesting it instead of {want}")
                want = str(suggested["value"])
            note = f"gbfleet until, wave {wave_name}"
            code: str | None = None
            # GRPH-1311. `acknowledge_reach=true` is recorded on the delegation the same
            # way the MCP argument is. Only the items named on `--acknowledge-reach` get
            # it; every other call stays the call it was, with the argument absent.
            bind = (prd, line)
            if scopes is not None:
                # The seat is bound to the scope this cluster was seated under (GRPH-2396).
                under = row["seat_scope"]
                bind = (None, under) if scope_kind.get(under) == "line" else (under, None)
            if bound_out is not None:
                # GRPH-2395. Handed back so a seat the loop mints itself (a server that
                # answered the delegation with no bound seat) carries the SAME scope.
                bound_out["bind"] = bind
            delegate_args: dict = dict(
                id=candidate, lane=lane, tier=want, agent_id=agent_id,
                note=note, seat=True, wave=wave_name,
                **_delegate_scope(*bind),
            )
            if acknowledge_reach and candidate in acknowledge_reach:
                delegate_args["acknowledge_reach"] = True
            try:
                # PRD-36 D9: a BOUND seat. The server refuses one when the seed's areas are held
                # by someone else (D13). GRPH-885: do not fall back to an unbound delegate.
                # GRPH-1089: do not pass bound_only. A wave's finished bound workers review
                # each other; the flag is opt-in for a caller that wants the child to exit.
                # A `--line` wave is that caller (GRPH-1697, `_delegate_scope`).
                reply = planner.call("delegate", **delegate_args)
                if bound_out is not None and isinstance(reply, dict):
                    bound_out["bound_only"] = bool(reply.get("bound_only"))
                got_code = reply.get("enrolment_code") if isinstance(reply, dict) else None
                code = str(got_code) if got_code else None
            except ToolFailed as exc:
                stamp = _bounce_pin_stamp(exc)
                if stamp is not None:
                    # GRPH-1332, GRPH-1324. Pinned to its author after a bounce: a wait,
                    # NOT marked delegated, so a later tick re-offers it once the pin
                    # lapses. The incident refusal carried `pinned_until=` and the hint
                    # "wait for the pin to lapse, or let the author retry", and did not
                    # say `reserved_until=` — matching only that later token logged
                    # `bound_seat_refused` and the drain exited idle.
                    observe.emit("delegate_pinned", item=candidate,
                                 detail=f"{candidate} is reserved for its author until {stamp}")
                    if bound_out is not None:
                        bound_out["pinned_until"] = stamp
                        # Not `line`: that name is the wave's `--line` scope, and
                        # rebinding it sent the next candidate to the wrong scope.
                        pin_line = f"{candidate}: pinned until {stamp}"
                        lines = bound_out.setdefault("pin_waits", [])
                        if pin_line not in lines:
                            lines.append(pin_line)
                    continue
                observe.emit("bound_seat_refused", item=candidate, detail=str(exc))
                if refused_text is not None:
                    # GRPH-2430. What was refused, so a later pass can tell an edit.
                    refused_text[candidate] = _refusal_print(details)
                _record_refusal_on_item(planner, candidate, details, str(exc), agent_id)
                # GRPH-1336. Marked delegated so the loop does not spin on it — which also
                # means the run can end `idle` with this item still ready. Handed back so
                # the summary names it: idle must not read as "nothing to do" when a ready
                # item was refused (a reach refusal held one for three hours unseen).
                if bound_out is not None:
                    bound_out.setdefault("refused", []).append((candidate, str(exc)))
                delegated.add(candidate)
                continue
            except (NotPermitted, ServerUnreachable) as exc:
                observe.emit("delegate_refused", item=candidate, detail=str(exc))
                continue
            seed = candidate
            # Marked delegated before the child exists so two ticks cannot mint two
            # seats for it. The "delegated" event waits until the child has actually
            # claimed: a bound seat that registers and is told `taken` is not staffed
            # (GRPH-1292). `failover` emits it, or logs the refusal and returns.
            # The reason rides on `bound_out` until that emit: a `next` seed that was
            # not the first ready member by id jumped a backlog one (GRPH-1849).
            delegated.add(seed)
            if (
                bound_out is not None
                and old_first
                and old_first != seed
                and old_details is not None
                and str(details_for[seed].get("status") or "") == "next"
                and str(old_details[old_first].get("status") or "") == "backlog"
            ):
                bound_out["delegated_reason"] = NEXT_BEFORE_BACKLOG
            return seed, code, want
    # No cluster was delegable
    return None, None, None


def _refusal_print(details: dict) -> str:
    """What a delegation refusal was judged on: the item's text and its reach reading.

    GRPH-2430. Evidence, status and tags are left out: a note the drain writes on the item
    must not read as the edit that clears the refusal.
    """
    brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
    reach = brief.get("reach") if isinstance(brief.get("reach"), dict) else {}
    return json.dumps(
        [str(details.get("title") or ""), str(details.get("description") or ""),
         reach.get("value"), reach.get("signals") or []],
        sort_keys=True, default=str,
    )


def _record_refusal_on_item(planner: Graphban, item: str, details: dict, message: str,
                            agent_id: str | None) -> None:
    """A note on the item naming the refusal, once per distinct refusal (GRPH-2430).

    The drain goes on with other work, so the item is where a person finds why it sat
    ready. An identical note already on the item is not written again; a failed write is
    reported and does not stop the drain.
    """
    clip = " ".join(message.split())
    if len(clip) > 300:
        clip = clip[:299] + "…"
    detail = (f"gbfleet: delegation refused, the drain went on with other work: {clip} — "
              "edit the item (it is re-read every pass) or pass --acknowledge-reach")
    for row in details.get("evidence") or []:
        if isinstance(row, dict) and str(row.get("detail") or "") == detail:
            return
    args: dict = {"id": item, "evidence": [{"kind": "note", "detail": detail}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("refusal_note_failed", item=item, detail=str(exc))


_PINNED_UNTIL_RE = re.compile(r"pinned_until=([^;)\s]+)")
_RESERVED_UNTIL_RE = re.compile(r"reserved_until=([^;)\s]+)")


def _bounce_pin_stamp(exc: BaseException) -> str | None:
    """The bounce pin's `pinned_until`, or None when `exc` is not that refusal.

    GRPH-1324. A dead author's child has already exited, and the server still pins
    the item. The refusal the drain logged was `pinned to its author` plus
    `pinned_until=`, with the hint "wait for the pin to lapse, or let the author
    retry". It did not contain `reserved_until=` (that token arrived later, with
    GRPH-1332). Matching only the later token treated the pin as a permanent
    bound-seat refusal, marked the item delegated, and the run exited `idle`.

    Prefer `pinned_until` — that is the clock the summary has to name. Fall back
    to `reserved_until`, which is the earlier of that clock and the author going
    offline. A pin sentence with neither stamp is still a pin (`unreadable`), so
    it is a wait rather than a clean idle.
    """
    text = str(exc)
    if ("pinned to its author" not in text and "pinned_until=" not in text
            and "reserved_until=" not in text):
        return None
    for pattern in (_PINNED_UNTIL_RE, _RESERVED_UNTIL_RE):
        match = pattern.search(text)
        if match and match.group(1) not in {"None", "null", ""}:
            return match.group(1)
    if "pinned to its author" in text:
        return "unreadable"
    return None


def _named_pin_exit(reason: str, waits: list[str], pin_waits: list[str]) -> tuple[str, list[str]]:
    """An exit that still has a bounce pin outstanding (GRPH-1324).

    The pin's item and its `pinned_until` go on `waits`. `idle` becomes
    `idle-with-waits`: a person reading `idle` thinks the queue is drained, and
    the only ready work is waiting out a pin whose author has already exited.
    Any other reason is kept — it was already not `idle`.
    """
    if not pin_waits:
        return reason, waits
    merged = list(waits)
    for line in pin_waits:
        if line not in merged:
            merged.append(line)
    if reason == "idle":
        reason = "idle-with-waits"
    return reason, merged


#: How many distinct gate refusals a wave records. `until` re-reads the condition every
#: poll for as long as it lasts, and the JSON summary is not a log — the observe stream has
#: every one of them.
GATED_MAX = 20


def _bound_claim_detail(child: Child, seed: str, seat: Seat) -> str | None:
    """Why a bound seat's child did not claim `seed`, or None when that is not a refusal.

    Missing `assigned` is not a refusal: fixtures and unbound children register without
    one, and treating that as taken would stop every spawn the roster has not described.
    `claimed` and `none` mean the child holds the item, or the seat was not bound.
    """
    if not seed or not seat.item:
        return None
    assigned = getattr(child, "assigned", None)
    if not isinstance(assigned, dict) or assigned.get("state") != "taken":
        return None
    reason = assigned.get("reason")
    held_by = assigned.get("held_by")
    item = str(assigned.get("item") or seed)
    reason_s = str(reason).strip() if isinstance(reason, str) else ""
    held_s = str(held_by).strip() if isinstance(held_by, str) else ""
    if reason_s and held_s:
        why = f"{reason_s}, held by {held_s}"
    elif reason_s:
        why = reason_s
    elif held_s:
        why = f"held by {held_s}"
    else:
        why = "not claimed"
    return f"{item}: bound seat did not claim it ({why})"


def _bound_refusal_retries(assigned: dict | None) -> bool:
    """A pin, a live hold, a ghost, or a reservation that did not stick — try again.

    Scope, review-only, reach, a blocker and a status the seat cannot claim do not
    change on the next tick. Discarding `delegated` for those mints another seat
    every poll.
    """
    if not isinstance(assigned, dict):
        return False
    reason = assigned.get("reason")
    reason_s = str(reason).strip() if isinstance(reason, str) else ""
    if reason_s in {"pinned", "held", "ghost"} or reason_s.startswith("reservation failed"):
        return True
    return not reason_s and bool(assigned.get("held_by"))


def _refusal_label(message: str, event: str) -> str:
    """A short reason for the summary and for `service status` (GRPH-1643).

    A reach refusal is the one an operator clears with `--acknowledge-reach`, so
    it is named `reach` rather than quoted in full. Anything else keeps the
    server's sentence, clipped, so the list is not only an event name.
    """
    low = message.lower()
    if "reach=" in low or "acknowledge_reach" in low:
        return f"{event} (reach)"
    clip = " ".join(message.split())
    if len(clip) > 160:
        clip = clip[:159] + "…"
    return f"{event}: {clip}" if clip else event


def _unavailable_reason(planner, chosen: tuple[str, str]) -> str:
    """Why the box says `chosen` (harness, model) cannot be spawned, else "" (GRPH-2281)."""
    from .bench.request import box_unavailable

    if not chosen or not chosen[0] or not chosen[1]:
        return ""
    gone = box_unavailable(planner, getattr(planner, "project_id", "") or "")
    return gone.get((chosen[0], chosen[1]), "")


def _remember_refused(wave: Wave, item: str, message: str, event: str) -> None:
    """One row per item still refused. A later hand-off of the same item drops it."""
    label = _refusal_label(message, event)
    wave.delegate_refused = [row for row in wave.delegate_refused if row.get("item") != item]
    wave.delegate_refused.append({"item": item, "reason": label})


def _forget_refused(wave: Wave, item: str) -> None:
    wave.delegate_refused = [row for row in wave.delegate_refused if row.get("item") != item]


def _note_refused(wave: Wave, item: str, reason: str) -> None:
    """A ready item whose delegation the server refused, as one `gated` line (GRPH-1336).

    `gated` is the summary's list of what held work back. Without this line a drain whose
    only ready item was refused on every cycle ended `idle` with `spawned: 0`, and the
    refusal was visible only by grepping the observe log for `bound_seat_refused`.
    """
    line = f"{item}: delegation refused: {reason}"
    if line not in wave.gated and len(wave.gated) < GATED_MAX:
        wave.gated.append(line)


def _no_room(wave: Wave, room: Headroom, live_n: int) -> bool:
    """Whether the machine says wait (GRPH-842). True means skip this spawn, not stop.

    **Not a `CapError`**, and the difference is the whole point. `cap` and `budget` are
    ceilings the operator set and a wave that hits one is finished. A full machine is
    transient: the loop is already holding live children, one of them will exit, and the
    memory comes back. Ending an unattended drain on a passing spike would throw away the
    remaining backlog for a condition that fixes itself.

    It cannot deadlock, and that is a property of the gate rather than luck: it never
    refuses when nothing is running, so the only state it can hold is one where a child is
    live — and a live child either finishes or is stopped by `watch_tick`.

    Reported once per change, not once per poll. The condition is re-read every second for
    as long as it lasts, and a line a second would bury the wave's own record in it.
    """
    return _room_refusal(wave, room, live_n) is not None


def _room_refusal(wave: Wave, room: Headroom, live_n: int) -> str | None:
    """`_no_room` with the gate's reason: None when there is room, else why not (GRPH-1387)."""
    verdict = room.allow(live_n)
    if verdict.allowed:
        return None
    if not wave.gated or wave.gated[-1] != verdict.reason:
        if len(wave.gated) < GATED_MAX:
            wave.gated.append(verdict.reason)
        observe.emit(
            "memory_gated", running=live_n, available=verdict.available,
            fits=verdict.fits, detail=verdict.reason,
        )
    return str(verdict.reason or "memory gate refused")


def _cap_children(wave, limits, item: str | None = None) -> None:
    """`--max-children` is the TOTAL this loop may spawn, not a per-tick cap.

    `up` applies it once at its single spawn; `until` spawns for the life of the wave and
    applied it nowhere, so a loop that spawned into nothing (see `_wanted_workers`) had no
    ceiling at all. A wave that reaches the cap with work still open ends `cap`, exit 1 —
    the operator raised the number knowingly or the loop was spawning wrong, and both are
    theirs to look at.

    **It counts distinct ITEMS, not processes** (GRPH-949). One wave at `--max-children 4`
    ended `cap` having spawned four processes for fewer items, because a child that exited
    without delivering was respawned for the same item and both counted. A child's items
    are what it held on the roster; one that held nothing counts on its own, so a loop
    spawning into nothing (GRPH-803) is still bounded. A respawn for an item an EXITED
    child already held is free — but never unbounded: the process count is still held to
    twice the cap, so an item that kills every child it gets cannot spin the wave forever.
    """
    counted, seen, exited_for = _children_counted(wave)
    spawned = len(wave.spawned)
    if spawned >= RESPAWN_CEILING * limits.max_children:
        raise CapError(
            "cap",
            f"max_children {limits.max_children} reached: {spawned} processes spawned this "
            f"wave for {counted} item(s) (respawn ceiling {RESPAWN_CEILING}x)",
        )
    if item and item in exited_for:
        return
    if counted >= limits.max_children:
        raise CapError(
            "cap",
            f"max_children {limits.max_children} reached: {counted} item(s) across "
            f"{spawned} process(es) spawned this wave",
        )


#: How many processes per `--max-children` a wave may spend on respawns (GRPH-949).
RESPAWN_CEILING = 2


def _children_counted(wave) -> tuple[int, set[str], set[str]]:
    """(slots counted against the cap, items seen, items whose child has exited)."""
    counted = 0
    seen: set[str] = set()
    exited_for: set[str] = set()
    for child in wave.spawned:
        items = [i for i in (getattr(child, "held_items", None) or []) if i]
        if not items:
            counted += 1
            continue
        if not any(i in seen for i in items):
            counted += 1
        seen.update(items)
        if not child.running:
            exited_for.update(items)
    return counted, seen, exited_for


def _roster_read_failed(exc: BaseException) -> bool:
    """The failure is the `fleet_status` read, not another call worker-sizing makes.

    A timeout and an HTTP 5xx both arrive as `ServerUnreachable` with `tool` set to
    the call. A tool error arrives as `ToolFailed` the same way. `collision_clusters`
    failing is not an unread roster.
    """
    return getattr(exc, "tool", "") == "fleet_status"


def _wanted_workers(
    planner: Graphban, supervisor: Graphban, *, live_n: int, max_workers: int,
    prd: str | None = None, line: str | None = None,
    scopes: "list[sched.Scope] | None" = None, ours: set[str] | None = None,
    capacity: int | None = None, live_scopes: dict | None = None,
    owner: "sched.CycleOwners | None" = None,
    spend: dict | None = None,
    leased: dict | None = None,
) -> int:
    """How many more workers to start: free clusters, bounded by the slots live children leave.

    GRPH-2400. With `scopes`, `spend` (this cycle's `spend.DrainSpend.verdict()`) drops every
    scope a spend limit stops before anything is counted: the shared cap stops them all, a
    scope's own ceiling stops that scope. Running seats are not counted down; they finish.

    With `scopes` (a multi-scope drain, GRPH-2396) the count is `scheduler.plan`'s: free
    clusters across the drain's scopes, bounded by `max_workers` minus live seats, by the
    host's `capacity` (`headroom.host_capacity`; None does not bind) and by each scope's
    ceiling given the seats it already holds (`live_scopes`)."""
    # READY WORK BOUNDS EVERYTHING. `propose_allocation` describes the roster, not the
    # backlog: with zero free clusters it still maps every idle registered agent as a worker
    # "pulling from the review queue", and a child this loop spawned ten seconds ago is still
    # on that roster as `idle` for the whole presence TTL after it exited. Trusting that
    # count alone spawned a child every ~14 s for 18 minutes on the PRD-39 acceptance walk —
    # 63 registrations against a project with nothing left to do — and `--max-children`
    # never bound. Review work is not this function's job: the unheld-review branch in the
    # loop spawns for that, once, and counts its own failures.
    if scopes is not None and spend is not None:
        scopes = _spend_gate(scopes, spend)
        if not scopes:
            return 0
    clusters = _clusters(planner, prd, line, scopes=scopes, ours=ours, owner=owner,
                         leased=leased)
    # FREE clusters, not all of them (GRPH-803). An item's lease and its areas are different
    # holds: `claimable` excludes an item somebody claimed and says nothing about one whose
    # files are reserved by an agent working something else. Counting every cluster spawned a
    # child per blocked cluster, each of which registered, was refused by `claim_cluster`, and
    # exited — one real wave burned all ten children and minted nothing, failing purely by
    # arriving early.
    free, blocked = _free_and_blocked(clusters)
    total = len(free)
    # GRPH-1832: a review hold nobody is reviewing is a wait for a reviewer, which the
    # unheld-review branch staffs. It still spawns no builder, but it is not contention.
    blocked = [c for c in blocked if not c.get("review_unstaffed")]
    if total <= 0:
        if blocked:
            # Reported ON CHANGE, not every tick (GRPH-817). This loop polls once a second, so
            # the first version wrote 566 of a wave's 575 log lines — the same sentence, with a
            # countdown that RESETS when a holder renews its lease, which reads as a hang
            # during entirely normal work. A log that says the same thing 566 times is a log
            # nobody reads, and the nine lines that mattered were in it.
            # KEYED ON THE HOLDERS, not the sentence. `_waiting` embeds a countdown that
            # ticks every second, so deduplicating on the message would compare two strings
            # that always differ and print all 566 lines again — the fix reintroducing the
            # bug through its own dedup key.
            if _contention.changed(_holders_key(blocked)):
                observe.emit("contention", detail=_waiting(blocked, repeat=_contention.repeats))
        else:
            _contention.clear()
        return 0
    _contention.clear()
    if _soft_key(free):
        if _sharing.changed(_soft_key(free)):
            observe.emit("contention", detail=_overlapping(free))
    else:
        _sharing.clear()
    # SLOTS AND WORK ARE BOUNDED SEPARATELY (GRPH-1189). `collision_clusters` already leaves
    # out what the running children claimed, so `total` is work NO child has; subtracting
    # `live_n` from it counted every child twice, and each one hid a free cluster — a wave of
    # N free clusters ran about one at a time. `live_n` comes off the slots, not the work.
    #
    # `propose_allocation` is NOT a bound here. Its `workers` is the count of online agents on
    # the roster — every one of them, live children included — never a demand for more, so
    # `alloc.workers - live_n` is just "online agents that are not our children". This loop's
    # planner registers once and does not heartbeat, so a drain alone on its project soon has
    # only its children online, that term reads 0, and the free cluster hides again. Ghosts on
    # the roster can only inflate it, which `total` already bounds (the PRD-39 runaway).
    # The roster is still read: `fleet_status` is what requeues an offline child's items.
    # `view="roster"` (GRPH-2301): this read wants the requeue and nothing else, and every
    # other view builds the whole measured matrix — 371KB of a 382KB reply on the box, which
    # timed the poll out at 45s and exited drains `roster_unreadable`. An older server reads
    # an unknown view as `lean`, so this is no worse there.
    supervisor.call("fleet_status", view="roster")
    if scopes is not None:
        seated = sched.plan(free, scopes, live_n=live_n, max_workers=max_workers,
                            capacity=capacity, live_scopes=live_scopes)
        if seated.bound != "work" or seated.capped:
            key = f"{seated.bound}:{len(seated.chosen)}/{seated.free}:{','.join(seated.capped)}"
            if _drain_bound.changed(key):
                observe.emit("drain_bound", detail=_bound_sentence(seated, capacity))
        else:
            _drain_bound.clear()
        return len(seated.chosen)
    return max(0, min(max_workers - live_n, total))


#: The cap that bound a multi-scope drain's seat count, reported once per change (GRPH-817).
_drain_bound = _Repeats()
#: A spend limit stopping some or all of a drain's scopes, reported once per change.
_drain_spend = _Repeats()


def _spend_gate(scopes: "list[sched.Scope]", verdict: dict) -> "list[sched.Scope]":
    """The scopes a spend verdict lets mint, saying once per change which stopped and why,
    with the per-scope spend beside it (GRPH-2400, P122 "Spend")."""
    kept = spend_mod.allowed(scopes, verdict)
    stopped = verdict.get("stopped") or {}
    reasons = [verdict["stop_all"]] if verdict.get("stop_all") else [
        stopped[s.key] for s in scopes if s.key in stopped]
    if reasons:
        key = "|".join(reasons)
        if _drain_spend.changed(key):
            observe.emit("drain_spend",
                         detail="; ".join(reasons) + f". Spend by scope: {verdict.get('report')}")
    else:
        _drain_spend.clear()
    return kept


def _ceilinged(view: "DrainView") -> dict[str, str]:
    """`{scope key: why}` for the drain's scopes whose OWN spend ceiling is reached, in the
    record's order. Empty after a failed read: that stops every scope and is said as itself."""
    if view.spend.failed:
        return {}
    stopped = view.spend.verdict().get("stopped") or {}
    return {s.key: stopped[s.key] for s in view.scopes if s.key in stopped}


def _scope_of(bound: tuple[str | None, str | None]) -> str:
    """The scope key of a `DrainView.bind` answer: the line when it has one, else the PRD."""
    prd_id, line_id = bound
    return str(line_id or prd_id or "")


def _spend_cap_reached(view: "DrainView") -> None:
    """Raise `CapError("spend_cap")` when the drain's shared cap is reached on a GOOD read.

    The exit a machine keys on: ready work may be left, and the limit that stopped it is
    named with which scope used what, never `idle`. A scope's own ceiling is not this — it
    stops that scope in `_spend_gate` and the others run on.
    """
    verdict = view.spend.verdict()
    if view.spend.failed or not verdict.get("stop_all"):
        return
    detail = f"{verdict['stop_all']}. Spend by scope: {verdict.get('report')}"
    observe.emit("drain_spend", detail=detail)
    raise CapError("spend_cap", detail)


def _spend_cap_final(view: "DrainView", planner: Graphban, detail: str) -> str:
    """The `spend_cap` exit's sentence after the running seats finished: read the record once
    more, since their spend counts and the drain may have ended over its cap. A read that
    fails keeps the sentence from the last good read and says the final figure is unread."""
    try:
        view.spend.read(read_drain(planner, view.ref))
    except Exception as exc:  # the exit is already decided; a failed re-read must not mask it
        return f"{detail} [spend after the running seats finished could not be read: {exc}]"
    block = view.spend.last or {}
    if view.spend.failed or not block.get("reached"):
        return detail
    waited = detail[detail.index(" [waited for"):] if " [waited for" in detail else ""
    verdict = view.spend.verdict()
    return f"{verdict['stop_all']}. Spend by scope: {verdict.get('report')}{waited}"


def _bound_sentence(seated: "sched.Plan", capacity: int | None) -> str:
    """Why a drain with free clusters is not seating all of them (GRPH-2396)."""
    head = f"{len(seated.chosen)} of {seated.free} free cluster(s) seated"
    why = {"max_workers": f"max_workers leaves {seated.slots} slot(s)",
           "host": f"host capacity is {capacity}",
           "ceiling": "every remaining cluster's scope is at its ceiling"}.get(seated.bound, "")
    parts = [head + (f": {why}" if why else "")]
    if seated.capped:
        parts.append("at ceiling: " + ", ".join(seated.capped))
    return "; ".join(parts)


def _take_seat(
    pool: list[Seat],
    planner: Graphban,
    agent_id: str,
    wave_name: str,
    server: str,
    api_key: str,
    *,
    mint_left: int,
    mint_deadline: float,
    sleep: Callable[[float], None],
    role: str = "worker",
    prd: str | None = None,
    review_only: bool = False,
    line: str | None = None,
) -> tuple[Seat, bool]:
    """Pre-minted pool first (workers). S6: all seats are workers now.

    A seat from the POOL carries whatever scope it was minted with, which for a `--seats` file
    is none. That is not silently accepted: `run` refuses `--prd` together with pre-minted
    seats, because a wave that reports as scoped while half its children are not is the failure
    mode this scope exists to remove.

    GRPH-988: `review_only` NEVER takes from the pool, for the same reason at one layer down.
    A seats file carries codes and not powers — there is no way to pre-mint a seat that may
    review but may not claim — so popping one here would hand a reviewer child the
    `claim_next` its own wave was forbidden. Enforced at the one place a seat is chosen rather
    than left to the startup refusal, because `--max-workers 0` is not the only way to reach
    the review branch: a wave at full worker capacity reaches it too, and its pool is live.
    """
    if pool and not review_only:
        return pool.pop(0), False
    code = _mint(planner, agent_id, wave_name, mint_left=mint_left,
                 mint_deadline=mint_deadline, sleep=sleep, role=role, prd=prd,
                 review_only=review_only, line=line)
    return Seat(code=code, server_url=server, api_key=api_key, role=role,
                review_only=review_only), True


def _mint(
    planner: Graphban,
    agent_id: str,
    wave_name: str,
    *,
    mint_left: int,
    mint_deadline: float,
    sleep: Callable[[float], None],
    role: str = "worker",
    prd: str | None = None,
    review_only: bool = False,
    line: str | None = None,
) -> str:
    last: Exception | None = None
    tries = max(1, mint_left)
    for attempt in range(tries):
        if attempt and time.monotonic() >= mint_deadline:
            break
        try:
            payload = planner.call(
                "mint_enrolment", agent_id=agent_id, role=role, wave=wave_name,
                review_only=review_only, **_seat_scope(prd, line),
            )
        except NotPermitted as exc:
            raise ConfigError(str(exc)) from exc
        except ServerUnreachable as exc:
            last = exc
        except ToolFailed as exc:
            if _is_config(exc):
                raise ConfigError(str(exc)) from exc
            last = exc
        else:
            code = payload.get("enrolment_code")
            if code:
                return str(code)
            last = CapError("mint", "mint_enrolment returned no enrolment_code")
        if attempt + 1 < tries:
            sleep(min(5.0, max(0.0, mint_deadline - time.monotonic()) / max(1, tries - attempt - 1)))
    raise CapError("cap", f"mint: {last}" if last else "mint budget exhausted")


def _is_config(exc: ToolFailed) -> bool:
    code = (exc.code or "").lower()
    message = str(exc).lower()
    if code in _CONFIG_CODES:
        return True
    if "quota" in message or "revoked" in message:
        return True
    if "may not" in message or "not planner" in message:
        return True
    return False


_REFUSED_AT_DONE = "refused at `done` ("


def _attests_suite(ev: dict) -> bool:
    """An attestation row that carries a `suite_green` predicate, passed or failed."""
    if ev.get("kind") != "attestation":
        return False
    return any(isinstance(p, dict) and p.get("name") == "suite_green"
               for p in ev.get("predicates") or [])


def _latest_refusal(row: dict) -> str:
    """The newest `done` refusal, or "" when CI has attested `suite_green` since it.

    A passing attestation lets the next sign_off through; a failing one is a red run a
    reviewer can bounce on. Either way the refusal no longer describes the row's gate.
    """
    for ev in reversed(row.get("evidence") or []):
        if not isinstance(ev, dict):
            continue
        if _attests_suite(ev):
            return ""
        detail = str(ev.get("detail") or "")
        if detail.startswith(_REFUSED_AT_DONE):
            return detail
    return ""


def ci_unattestable(row: dict) -> bool:
    """GRPH-1409. The newest `done` refusal on this row is `pr_ci_not_green` after the cooldown.

    Silence from CI past the cooldown does not change on its own, so another reviewer would
    only be refused the same way. Only that wording counts: a CI run that FAILED is a bounce
    a reviewer can make, so it keeps its reviewer.
    """
    detail = _latest_refusal(row)
    return (detail.startswith(_REFUSED_AT_DONE + "pr_ci_not_green)")
            and "cooldown over" in detail)


def ci_run_in_progress(repo: Path, row: dict, logged: set | None = None) -> str:
    """GRPH-1417. A description of a CI run for this row's head that is queued or in progress,
    or "". Asks the forge (`gh run list`); any failure to ask reads as "none", so an
    unreachable forge falls back to the GRPH-1409 exit rather than waiting forever.

    The branch is `review_ci_branch` (GRPH-1770): the reviewer's CI check reads the
    recorded PR's head when that head is another branch descending from `item.branch`.
    A run at that PR head counts, not only a run of the commit the refusal named.
    """
    import subprocess
    m = re.search(r"commit ([0-9a-f]{7,40})", _latest_refusal(row))
    branch, pr_head = review_ci_branch(repo, row, logged)
    if not m or not branch:
        return ""
    wanted = [m.group(1)]
    if pr_head and pr_head not in wanted:
        wanted.append(pr_head)
    try:
        done = subprocess.run(
            ["gh", "run", "list", "--branch", branch, "--limit", "50",
             "--json", "databaseId,status,name,headSha"],
            cwd=str(repo), capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            return ""
        runs = json.loads(done.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    for run in runs:
        head_sha = str(run.get("headSha") or "")
        if (any(head_sha.startswith(sha) for sha in wanted)
                and run.get("status") in ("queued", "in_progress", "waiting", "pending", "requested")):
            return f"run {run.get('databaseId')} {run.get('name') or ''} {run.get('status')}".replace("  ", " ")
    return ""


def _name_ci_stuck(report: Report, ci_stuck: list[dict]) -> Report:
    """GRPH-1409: a `review-unsigned` exit also names the rows no reviewer was spawned for."""
    if ci_stuck:
        stuck = "; ".join(ci_stuck_detail(r) for r in ci_stuck)
        report.detail = f"{report.detail}; {stuck}" if report.detail else stuck
    return report


def ci_stuck_detail(row: dict) -> str:
    detail = _latest_refusal(row).split("): ", 1)[-1]
    return (f"{row.get('id')}: sign_off refused pr_ci_not_green ({detail[:300]}); another "
            "reviewer cannot clear it — needs a CI attestation or an owner close")


def _done_refusals(row: dict) -> list[str]:
    """Every `refused at done` note on the row, oldest first."""
    found: list[str] = []
    for ev in row.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        detail = str(ev.get("detail") or "")
        if detail.startswith("refused at `done` ("):
            found.append(detail)
    return found


def _pr_missing_is_the_only_refusal(row: dict) -> bool:
    """True when nothing but `pr_missing` has refused this row, including no refusal yet.

    A different refusal is a verdict a reviewer can clear, so this gate leaves that row
    spawnable. No refusal yet is the same gate: the first spawn is the one that used to
    walk into `pr_missing` on a branch nobody had proposed.
    """
    return all(d.startswith("refused at `done` (pr_missing)") for d in _done_refusals(row))


def _is_pr_url(url: str) -> bool:
    low = (url or "").lower()
    return "/pull/" in low or "/merge_requests/" in low


def _linked_pr(row: dict) -> str:
    """A PR url already on the row, or "".

    `sign_off` refuses `pr_missing` until one is linked. Evidence is what a review
    listing carries; `github_url` is read when a fuller record has it.
    """
    direct = str(row.get("github_url") or "")
    if _is_pr_url(direct):
        return direct
    pr = row.get("pr")
    if isinstance(pr, dict) and _is_pr_url(str(pr.get("url") or "")):
        return str(pr["url"])
    # The newest link wins (GRPH-1881): a rebuilt item's later PR supersedes the first.
    for ev in reversed(row.get("evidence") or []):
        if isinstance(ev, dict) and _is_pr_url(str(ev.get("url") or "")):
            return str(ev["url"])
    return ""


def _recorded_pr_url(row: dict) -> str:
    """The row's PR url, including a string `pr` field `_linked_pr` does not read."""
    found = _linked_pr(row)
    if found:
        return found
    pr = row.get("pr")
    return pr.strip() if isinstance(pr, str) and _is_pr_url(pr) else ""


def _stamp_link(row: dict, branch: str, url: str) -> None:
    """Remember the link on this poll's copy, so the same pass does not open it twice."""
    evidence = list(row.get("evidence") or [])
    evidence.append({
        "kind": "url",
        "url": url,
        "detail": f"draft PR opened by gbfleet for {branch}",
    })
    row["evidence"] = evidence


def _record_pr(planner, item: str, branch: str, url: str) -> bool:
    """Link `url` on the item. False when it did not land — `sign_off` would still refuse."""
    if planner is None or not item or not url:
        return False
    try:
        planner.post_observation(item_id=item, kind="pr_opened", branch=branch, url=url)
    except Exception:  # noqa: BLE001 — a lost link is a wait, not a spawn
        return False
    return True


#: Builder evidence that the empty branch was a choice, not a failed push (GRPH-1843).
#: Bouncing that loops the same item back onto the same builder. A planner decides
#: duplicate or superseded instead.
_NO_CHANGE_PHRASES = (
    "nothing to commit",
    "no change was needed",
    "no change needed",
    "identical to base",
    "nothing to change",
    "branch is identical",
)


def _evidence_text(row: dict) -> str:
    parts: list[str] = []
    for ev in row.get("evidence") or []:
        if isinstance(ev, dict):
            parts.append(str(ev.get("detail") or ""))
        else:
            parts.append(str(ev))
    return "\n".join(parts).lower()


def _no_change_needed(row: dict) -> bool:
    text = _evidence_text(row)
    return any(phrase in text for phrase in _NO_CHANGE_PHRASES)


def _no_commits_between(reason: str) -> bool:
    return "no commits between" in (reason or "").lower()


def _ref_readable(repo: Path, ref: str) -> bool:
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=str(repo), capture_output=True, text=True,
    )
    return done.returncode == 0 and bool((done.stdout or "").strip())


def _empty_branch_reason(row: dict, repo: Path, base: str) -> str:
    """Why this review row's branch has nothing ahead of `base`, or "".

    A ref this checkout cannot see is not empty. `commits_beyond_base` returns 0
    when the rev-list fails, and that 0 would bounce work the supervisor has not
    fetched yet.
    """
    branch = str(row.get("branch") or "").strip()
    item = str(row.get("id") or "")
    if not branch or not item:
        return ""
    if not wt_mod.branch_exists(repo, branch):
        return ""
    trunk = (base or "").strip() or "HEAD"
    if trunk != "HEAD" and not _ref_readable(repo, trunk):
        return ""
    if wt_mod.commits_beyond_base(repo, branch, trunk) > 0:
        return ""
    # 0 beyond the base is also what a MERGED branch counts (GRPH-983 point 1), and
    # GRPH-1408 puts a git-merged, unsigned item in review on purpose. Ancestry is
    # necessary, not sufficient: a receipt that work existed on this branch keeps it.
    if _work_receipt(row, repo, branch):
        return ""
    return f"{item}: {branch} has no commits beyond {trunk}"


def _work_receipt(row: dict, repo: Path, branch: str) -> str:
    """The receipt that says `branch` carried work, or "" when there is none (GRPH-1843).

    The item's PR, or a commit-bearing receipt about this branch whose commit is in
    the branch's history. A receipt left by an earlier attempt on a branch that was
    cut again from the base is not in its history, so it does not hold the new,
    empty branch.
    """
    pr = str(row.get("pr") or "").strip()
    if pr:
        return f"pr {pr}"
    for entry in row.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        commit = str(entry.get("commit") or "").strip()
        if not commit or not _attested_here(entry, branch):
            continue
        if wt_mod.is_ancestor(repo, commit, branch):
            return f"commit receipt {commit}"
    return ""


def _renew_review_hold(row: dict, repo: Path, base: str) -> bool:
    """Whether this review row keeps occupying its areas for another cycle.

    An empty branch does not: nothing for a reviewer to read, and no PR can be
    opened, so the hold keeps every colliding item out of the pool. Restoring
    `return True` here renews the hold unconditionally and the empty-branch
    test fails.
    """
    if _empty_branch_reason(row, repo, base):
        return False
    return True


def _release_empty_review(planner, row: dict, reason: str, agent_id: str) -> bool:
    """Take an empty-branch review row out of review. False when the write was refused.

    Bounce, unless the builder's evidence says no change was needed: that is a
    planner decision (duplicate or superseded), not another failed attempt.
    Either way the row leaves `review`, so its areas stop being held. The event
    detail names the item and "no commits".
    """
    item = str(row.get("id") or "")
    if not item or planner is None:
        return False
    detail = reason if "no commits" in (reason or "").lower() else f"{item}: no commits. {reason}"
    if item not in detail:
        detail = f"{item}: {detail}"
    if _no_change_needed(row):
        args: dict = {
            "id": item,
            "status": "blocked",
            "blocker": f"planner decision: duplicate or superseded — {detail}",
            "evidence": [{"kind": "note", "detail": (
                f"{item}: no commits on its branch; planner decision "
                f"(duplicate or superseded), not a bounce. {reason}"
            )}],
        }
        call = "update_item"
    else:
        args = {"id": item, "reason": detail}
        call = "bounce"
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call(call, **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_empty_branch_unrecorded", item=item,
                     detail=f"{item}: no commits; release refused: {exc}")
        return False
    observe.emit("review_empty_branch", item=item, detail=detail)
    return True


def _release_empty_branches(planner, rows: list[dict], repo: Path, base: str,
                            agent_id: str) -> list[dict]:
    """Drop review rows whose branch has no commits. A refused write stays in review."""
    kept: list[dict] = []
    for row in rows:
        if _renew_review_hold(row, repo, base):
            kept.append(row)
            continue
        reason = _empty_branch_reason(row, repo, base)
        if not _release_empty_review(planner, row, reason, agent_id):
            kept.append(row)
    return kept


#: The receipt prefix the server reads as "this branch is gone" (GRPH-1010) —
#: `fleet.BRANCH_GONE_PREFIX`. The branch is the token after it.
BRANCH_GONE_PREFIX = "gbfleet: branch gone:"
#: How long a branch seen on the remote is trusted before `ls-remote` is asked again.
GONE_RECHECK_SECONDS = 120
_ITEM_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


def _branch_gone(row: dict, repo: Path, seen: dict, now: float) -> str:
    """The remote `row`'s branch is gone from, or "" (GRPH-1010).

    Only a row with a PR: a branch that was never pushed is `publish_pending`, not gone.
    No remote, or an `ls-remote` that failed, is unknown — never gone. A branch seen on
    the remote is not asked about again for GONE_RECHECK_SECONDS; one found gone stays gone.
    """
    branch = str(row.get("branch") or "").strip()
    item = str(row.get("id") or "")
    if not branch or not item or not str(row.get("pr") or "").strip():
        return ""
    key = (item, branch)
    cached = seen.get(key)
    if isinstance(cached, str):
        return cached
    if isinstance(cached, float) and now - cached < GONE_RECHECK_SECONDS:
        return ""
    answer = wt_mod.remote_name(repo, branch)
    if not answer.known or not answer.remote:
        return ""
    if answer.exists:
        seen[key] = now
        return ""
    seen[key] = answer.remote
    return answer.remote


def _merge_commit_for(row: dict, repo: Path, base: str) -> str:
    """The commit in `base` that carries `row`'s work, or "" (GRPH-1010).

    The gbfleet Merger's own receipt first. Then the squash subject GitHub writes,
    `... (#<pr>)`, and the `<KEY>: ...` subject this repository uses.
    """
    for e in row.get("evidence") or []:
        if (isinstance(e, dict) and e.get("kind") == "url"
                and str(e.get("commit") or "").strip()
                and str(e.get("detail") or "").startswith("merged by gbfleet")):
            return str(e["commit"]).strip()
    trunk = (base or "").strip() or "HEAD"
    patterns = []
    pr = re.search(r"/pull/(\d+)", str(row.get("pr") or ""))
    if pr:
        patterns.append(rf"\(#{pr.group(1)}\)$")
    item = str(row.get("id") or "")
    if _ITEM_KEY.fullmatch(item):
        patterns.append(rf"^{item}[:( ]")
    for pattern in patterns:
        proc = subprocess.run(
            ["git", "log", "-n", "1", "--format=%H", "-E", f"--grep={pattern}", trunk],
            cwd=str(repo), capture_output=True, text=True)
        sha = proc.stdout.strip() if proc.returncode == 0 else ""
        if sha:
            return sha
    return ""


def _record_branch_gone(planner, row: dict, branch: str, remote: str, commit: str,
                        base: str, agent_id: str) -> None:
    """Put the absence on the item, once, naming the branch (GRPH-1010).

    With the merge commit it is a `url` receipt carrying `commit`: the server then offers
    the row and tells the reviewer to read that commit. Without one it is a note, and the
    server withholds the row as `branch_gone`. A refused write is reported; the loop still
    keeps a row with nothing to read away from a reviewer.
    """
    item = str(row.get("id") or "")
    head = f"{BRANCH_GONE_PREFIX} {branch} is not on {remote}"
    for e in row.get("evidence") or []:
        if not isinstance(e, dict) or not str(e.get("detail") or "").startswith(head):
            continue
        if not commit or str(e.get("commit") or "").strip() == commit:
            return
    trunk = (base or "").strip() or "HEAD"
    if commit:
        receipt = {"kind": "url", "url": str(row.get("pr") or ""), "commit": commit,
                   "detail": f"{head}; its work is in {trunk} as {commit[:12]} — review that "
                             "commit (GRPH-1010)"}
    else:
        receipt = {"kind": "note",
                   "detail": f"{head}, and no merge commit for it was found in {trunk}; "
                             "nothing for a reviewer to read (GRPH-1010)"}
    args: dict = {"id": item, "evidence": [receipt]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_branch_gone_unrecorded", item=item,
                     detail=f"{item}: {head}; recording it was refused: {exc}")
        return
    observe.emit("review_branch_gone", item=item, detail=receipt["detail"])


def _gone_branches(planner, rows: list[dict], repo: Path, base: str, seen: dict,
                   agent_id: str, now: float | None = None) -> tuple[list[dict], list[str]]:
    """(rows a reviewer can read, wait lines for the rest) — GRPH-1010.

    A row whose branch is gone and whose merge commit is in the base stays: that commit is
    what gets reviewed. A row whose branch is gone with no merge commit found leaves the
    rows that can spawn a reviewer, and its wait line names the branch. Restoring
    `kept.append(row)` for it spawns a reviewer into nothing again.
    """
    now = time.monotonic() if now is None else now
    kept: list[dict] = []
    waits: list[str] = []
    for row in rows:
        remote = _branch_gone(row, repo, seen, now)
        if not remote:
            kept.append(row)
            continue
        branch = str(row.get("branch") or "").strip()
        commit = _merge_commit_for(row, repo, base)
        _record_branch_gone(planner, row, branch, remote, commit, base, agent_id)
        if commit:
            kept.append(row)
            continue
        trunk = (base or "").strip() or "HEAD"
        waits.append(f"{row.get('id')}: branch {branch} is gone from {remote} and no merge "
                     f"commit for it is in {trunk}; nothing for a reviewer to read")
    return kept, waits


def _note_pr_wait(logged: set, item: str, reason: str) -> None:
    key = ("review_waits_on_pr", item, (reason or "")[:200])
    if key in logged:
        return
    logged.add(key)
    observe.emit("review_waits_on_pr", item=item, detail=f"{item}: {reason}")


def _linked_pr_is_superseded(repo: Path, row: dict, branch: str) -> bool:
    """The row's recorded PR heads another branch than `item.branch` and does not carry it (GRPH-1881).

    A rebuilt item keeps the first child's draft PR as its only link, so no PR is ever
    opened for the new branch and the drain logs `review_branch_mismatch` forever. A PR
    on a branch that descends from `item.branch` is still that item's PR (GRPH-1770).
    """
    url = _linked_pr(row)
    if not url or not branch:
        return False
    from . import propose
    try:
        pr, _err = propose.view(repo, url)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not isinstance(pr, dict):
        return False
    pr_branch = str(pr.get("headRefName") or "").strip()
    if not pr_branch or pr_branch == branch:
        return False
    item_head = _tip(repo, branch)
    pr_head = str(pr.get("headRefOid") or "").strip()
    if item_head and pr_head and wt_mod.is_ancestor(repo, item_head, pr_head):
        return False
    return True


def _publish_if_local_only(repo: Path, branch: str, base: str, item: str, planner,
                           logged: set, rows_moved: dict | None = None) -> str:
    """Push `branch` when it exists only in this clone (GRPH-1891). "" when fine, else why not.

    `gh pr create` on an unpushed branch dies with `Head ref must be a branch`, and the
    drain used to wait on that forever. Unknown remote state is not a refusal: the open
    below reports whatever is really wrong.

    A failed push is said on the item ONCE per (item, branch) for the life of `logged`.
    `_pr_opened` runs every poll and the server appends every observation, so an
    unguarded post grew a stuck item's evidence by one note per cycle. The kind is
    `unpushed`, not `withheld`: the server renders `withheld` as "pushed `{branch}`".

    A push the remote refuses because the name carries another item's commits (GRPH-2479)
    is moved to a free name, the item's branch is pointed there, and the new name is put
    in `rows_moved[item]` so the caller proposes it instead of the other item's ref.
    """
    if rows_moved is None:
        rows_moved = {}
    try:
        if not wt_mod.branch_exists(repo, branch):
            return ""
        remote = wt_mod.remote_name(repo, branch)
        if not remote.known:
            return ""
        # GRPH-2479. A name on the remote is not the same as this branch on the remote:
        # `create` reserves the name at the base, and another clone may have pushed its
        # own item under it. Only a remote tip that IS this tip needs no push.
        if remote.exists and remote.sha == _tip(repo, branch):
            return ""
        pushed = wt_mod.push_branch(repo, branch, base)
        if pushed.rejected and item:
            moved = wt_mod.move_to_free_name(repo, branch, item)
            if moved.ok:
                if moved.moved_from:
                    _record_moved(planner, item, branch, moved, repo, logged)
                    rows_moved[item] = moved.branch
                return ""
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        return ""
    if pushed.ok or pushed.skipped:
        return ""
    why = (pushed.reason or "").strip() or "the push failed"
    key = ("unpushed", item, branch)
    if planner is not None and item and key not in logged:
        logged.add(key)
        try:
            planner.post_observation(item_id=item, kind="unpushed", branch=branch,
                                     reason=why)
        except Exception as exc:  # noqa: BLE001 — reported, never fatal
            observe.emit("unpushed_note_lost", item=item,
                         detail=f"{item}: unpushed note not recorded: {exc}")
    return f"branch {branch} was never pushed and the push failed: {why}"


def _record_moved(planner, item: str, branch: str, moved, repo: Path, logged: set) -> None:
    """Point `item`'s branch at the name its tip was moved to (GRPH-2479). Never fatal."""
    reason = (f"{branch} on {moved.remote} carries another item's commits (the push was "
              f"refused as non-fast-forward); pushed as {moved.branch}")
    observe.emit("branch_moved", item=item, branch=branch, detail=f"{item}: {reason}")
    key = ("moved", item, moved.branch)
    if planner is None or key in logged:
        return
    logged.add(key)
    try:
        planner.post_observation(item_id=item, kind="moved", branch=moved.branch,
                                 commit=_tip(repo, moved.branch) or None, reason=reason)
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        observe.emit("moved_note_lost", item=item,
                     detail=f"{item}: branch move not recorded: {exc}")


def _pr_opened(rows: list[dict], repo: Path, base: str, logged: set, *,
               planner=None, agent_id: str = "") -> tuple[list[dict], list[dict]]:
    """Split unheld review rows into (has a linked PR, waiting for one) (GRPH-1730).

    A reviewer's `sign_off` is refused `pr_missing` for a branch with no linked PR, so a
    spawn for one is wasted: nine reviewers passed the same head on GRPH-1727 after
    `gh pr create` hit the GraphQL rate limit once and was never tried again. The PR is
    opened HERE, each poll, before a reviewer is spawned. A rate limit falls back to the
    REST pulls endpoint inside `propose` (GRPH-1752); this is the retry of that failure,
    and of any other transient `gh` error, on the next poll.

    A row whose open failed is held back. A `skipped` answer (no gh, no base) does not
    hold a row: a repo that cannot propose must not wedge its review queue. A row that
    already carries some other `done` refusal keeps its reviewer.
    """
    from . import propose
    from .supervisor import _branch_head

    ready: list[dict] = []
    waiting: list[dict] = []
    for row in rows:
        branch = str(row.get("branch") or "")
        item = str(row.get("id") or "")
        superseded = bool(branch and _linked_pr(row)
                          and _linked_pr_is_superseded(repo, row, branch))
        if not branch or (_linked_pr(row) and not superseded) or (
                not superseded and not _pr_missing_is_the_only_refusal(row)):
            ready.append(row)
            continue
        moved: dict = {}
        unpushed = _publish_if_local_only(repo, branch, base, item, planner, logged, moved)
        if unpushed:
            _note_pr_wait(logged, item, unpushed)
            waiting.append(row)
            continue
        if moved.get(item):
            branch = moved[item]
            row["branch"] = branch
        try:
            subject = propose.title_subject(repo, branch, base)
            title, body = propose.describe(branch, [item] if item else [], subject)
            got = propose.propose(
                repo, branch, base, title=title, body=body,
                head=_branch_head(repo, branch),
                items=[item] if item else ())
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            got = propose.Proposed(branch=branch, reason=f"gh could not run: {exc}")
        if got.url:
            # An existing PR and a PR this call just opened are the same fact: until the
            # url is on the item, the next sign_off is still `pr_missing`.
            if _record_pr(planner, item, branch, got.url):
                _stamp_link(row, branch, got.url)
                if superseded and item:
                    try:
                        propose.close_item_prs(
                            repo, item, got.url,
                            comment=f"Superseded by {got.url} (item rebuilt on {branch})",
                            older_drafts_only=True)
                    except (OSError, subprocess.SubprocessError):
                        pass
                ready.append(row)
                continue
            _note_pr_wait(logged, item, got.reason or "PR opened but not recorded on the item")
            waiting.append(row)
            continue
        if got.skipped:
            ready.append(row)
            continue
        reason = got.reason or "no PR"
        # GRPH-1843. "No commits between" is not a retry: the branch has nothing
        # to propose, and parking it here renewed the review hold every cycle.
        if _no_commits_between(reason) and _release_empty_review(
                planner, row, reason, agent_id):
            continue
        _note_pr_wait(logged, item, reason)
        waiting.append(row)
    return ready, waiting


def ci_verdict(repo: Path, branch: str) -> tuple[str, str, str]:
    """(state, head, failing_job) for `branch`'s PR (GRPH-1392): `propose.ci_rollup`.

    `unknown` (no gh, no PR, no checks, unreadable) does not hold a reviewer: a repo without
    CI must not wedge its review queue.
    """
    from . import propose
    return propose.ci_rollup(repo, branch)


#: How many times the same head may show only an external check red before it is held
#: (GRPH-1757). Below this the head stays reviewable. A bounce is never one of the exits.
EXTERNAL_RED_HOLD_AFTER = 3

#: Tail of the blocker `_hold_external_red` writes. Not the dependency hold mark: that
#: lift clears only its own sentence, and this one is not a missing commit.
EXTERNAL_HOLD_MARK = "[gbfleet external check hold]"


def external_hold_text(checks: str) -> str:
    """The blocker a person reads when an external check stays red (GRPH-1757).

    Names the check. Avoids the words the builder-CI sweep treats as "the author blocked
    on a missing local engine", so that sweep does not reopen this hold into a rebuild.
    """
    shown = checks.strip() or "unknown check"
    return (f"external check still red: {shown}. "
            f"Repo actions passed; not returned to the author. {EXTERNAL_HOLD_MARK}")


def _lift_external_hold(planner: Graphban, item: str, agent_id: str) -> None:
    """Clear the external-check hold once the head is actually green."""
    args: dict = {"id": item, "blocker": ""}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_red_external_unlifted", item=item, detail=str(exc))
        return
    observe.emit("ci_red_external_lifted", item=item,
                 detail=f"{item}: external check hold cleared; the head is green")


def _external_cycles(logged: set, item: str, head: str) -> int:
    n = 0
    while ("ci_red_external_cycle", item, f"{head}#{n + 1}") in logged:
        n += 1
    return n


def _hold_external_red(planner: Graphban, item: str, checks: str, head: str,
                       agent_id: str) -> bool:
    """Write the named hold. False when the write was refused — the caller then waits
    and retries, and does not bounce."""
    note = (f"gbfleet: external check still red after {EXTERNAL_RED_HOLD_AFTER} reads "
            f"at {head[:12]}: {checks}. Not returned to the author.")
    args: dict = {
        "id": item,
        "blocker": external_hold_text(checks),
        "evidence": [{"kind": "note", "detail": note}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("ci_red_external_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("ci_red_external_hold", item=item, commit=head, job=checks,
                 detail=f"{item}: held on {checks} at {head[:12]}")
    return True


def _take_external_red(row: dict, item: str, head: str, job: str, logged: set,
                       planner: Graphban | None, agent_id: str,
                       ready: list[dict], waiting: list[dict], _blocked: list[dict]) -> None:
    """Do not bounce. Log `ci_red_external` once, review until the hold, then hold.

    The hold stays in `waiting`, not `blocked`. `blocked` is a row that left `review`
    (a bounce). This row is still in review: dropping it there lets the drain exit
    idle while the item sits unsigned, which reads as a clear queue.
    """
    if EXTERNAL_HOLD_MARK in str(row.get("blocker") or ""):
        waiting.append(row)
        return
    n = _external_cycles(logged, item, head) + 1
    logged.add(("ci_red_external_cycle", item, f"{head}#{n}"))
    log_key = ("ci_red_external", item, head)
    if log_key not in logged:
        logged.add(log_key)
        from . import propose
        unread = str(getattr(propose.ci_rollup, "required_note", "") or "")
        extra = f" ({unread})" if unread else ""
        observe.emit(
            "ci_red_external", item=item, commit=head, job=job,
            detail=f"{item}: external check red at {head[:12]}: {job}{extra}")
    if n >= EXTERNAL_RED_HOLD_AFTER:
        hold_key = ("ci_red_external_hold", item, head)
        if hold_key not in logged:
            if planner is not None and _hold_external_red(planner, item, job, head, agent_id):
                logged.add(hold_key)
        waiting.append(row)
        return
    ready.append(row)


def _tip(repo: Path, branch: str) -> str:
    """`branch`'s commit, or "" when this clone cannot name it."""
    if not branch:
        return ""
    try:
        return wt_mod._git(repo, "rev-parse", branch).strip()
    except (OSError, wt_mod.GitError):
        return ""


def _note_branch_mismatch(logged: set | None, row: dict, item_branch: str, item_head: str,
                          pr_branch: str, pr_head: str) -> None:
    """One `review_branch_mismatch` for this pair of heads. A repeat poll says nothing."""
    item = str(row.get("id") or "")
    key = ("review_branch_mismatch", item,
           f"{item_branch}@{item_head}|{pr_branch}@{pr_head}")
    if logged is not None and key in logged:
        return
    if logged is not None:
        logged.add(key)
    detail = (f"{item}: review_branch_mismatch item.branch {item_branch}"
              f"@{item_head[:12] or '?'} pr {pr_branch}@{pr_head[:12] or '?'}")
    observe.emit("review_branch_mismatch", item=item, branch=item_branch,
                 pr_branch=pr_branch, commit=item_head, pr_head=pr_head, detail=detail)


def review_ci_branch(repo: Path, row: dict, logged: set | None = None) -> tuple[str, str]:
    """`(branch, pr_head)` the review gate and the reviewer's CI check read (GRPH-1770).

    `item.branch` and "" unless the item's recorded PR has its head on another branch
    that descends from `item.branch`. That PR head is where CI ran: GRPH-1715 sat in
    review for two hours because `gb/line-17` was red while PR #1878 on `gb/line-12`
    was green, and every check asked `gh` about `item.branch`.

    A different head that does not descend is not that PR. The drain emits one
    `review_branch_mismatch` naming both branches and both heads, and the checks stay
    on `item.branch`. Looking only at `item.branch` and saying nothing is how the row
    waited. No recorded PR, or a PR that cannot be read, is not a mismatch: there are
    not two heads to name, and the checks stay on `item.branch`.
    """
    item_branch = str(row.get("branch") or "").strip()
    url = _recorded_pr_url(row)
    if not item_branch or not url:
        return item_branch, ""
    from . import propose
    try:
        pr, _err = propose.view(repo, url)
    except (OSError, subprocess.SubprocessError, ValueError):
        pr = None
    if not isinstance(pr, dict):
        return item_branch, ""
    pr_branch = str(pr.get("headRefName") or "").strip()
    pr_head = str(pr.get("headRefOid") or "").strip()
    if not pr_branch or pr_branch == item_branch:
        return item_branch, ""
    item_head = _tip(repo, item_branch)
    if item_head and pr_head and wt_mod.is_ancestor(repo, item_head, pr_head):
        return pr_branch, pr_head
    _note_branch_mismatch(logged, row, item_branch, item_head, pr_branch, pr_head)
    return item_branch, ""


def _ci_attested(rows: list[dict], repo: Path, logged: set, *,
                 planner: Graphban | None = None,
                 agent_id: str = "") -> tuple[list[dict], list[dict], list[dict]]:
    """Split unheld review rows into (spawnable, waiting on CI, blocked on red CI) (GRPH-1392).

    A reviewer cannot `sign_off` until CI has attested the head, so a spawn against pending
    CI is wasted: those rows are held back, logged once per head as `review_waits_on_ci`, and
    returned second so the loop keeps polling for them instead of reading them as unsigned.

    An `external` row — every Actions job passed, and only a third-party or non-required
    check is red — is not bounced (GRPH-1757). It stays reviewable and logs
    `ci_red_external` naming the check. The same head still external after
    `EXTERNAL_RED_HOLD_AFTER` reads is a named hold, never a bounce.

    A red row is bounced to its author ONCE (GRPH-1472), the reason naming the failing job
    and tests, and no reviewer is spawned for it. A later red head on a row already bounced
    by this path is reopened to `next` with the blocker cleared (GRPH-1471): parking
    `blocked` with a prose blocker is not claimable, which is how a red review sits until a
    person moves it. If either write is refused the row stays spawnable, so a reviewer is
    still the fallback, never a wedged row. A returned or reopened row has left `review`,
    so the loop drops it rather than reading it as unsigned work.
    """
    ready: list[dict] = []
    waiting: list[dict] = []
    blocked: list[dict] = []
    for row in rows:
        item = str(row.get("id") or "")
        # GRPH-1770: CI for a recorded PR whose head is another branch is that head's,
        # not `item.branch`. A head that does not descend stays on `item.branch` and
        # is named; it is not skipped in silence.
        branch, _pr_head = review_ci_branch(repo, row, logged)
        state, head, job = ci_verdict(repo, branch)
        if state == "pending":
            key = ("review_waits_on_ci", item, head)
            if key not in logged:
                logged.add(key)
                observe.emit("review_waits_on_ci", item=item, commit=head,
                             detail=f"{item}: CI has not finished at {head[:12]}")
            waiting.append(row)
            continue
        if state == "external":
            # GRPH-1757. A third-party status (Unkey preview, Vercel, …) is not an Actions
            # failure. Bouncing here sends the author to rebuild code that already passed,
            # and the next attempt escalates off the cheap tier. Below the hold the head is
            # reviewable; the same red head N times is a named hold, never a bounce.
            _take_external_red(row, item, head, job, logged, planner, agent_id,
                               ready, waiting, blocked)
            continue
        if state == "red":
            key = ("review_ci_red", item, head)
            if key not in logged:
                logged.add(key)
                observe.emit("review_ci_red", item=item, commit=head, job=job,
                             detail=f"{item}: CI failed at {head[:12]}: {job}")
            if planner is not None and _rerun_transport_flake(
                    repo, branch, item, head, logged):
                # GRPH-1501: the check could not run; it was rerun, so wait for it.
                waiting.append(row)
                continue
            if planner is not None and _return_or_block_ci_red(
                    planner, row, head, job, agent_id,
                    repo=repo, branch=branch):
                blocked.append(row)
                continue
        if (state == "green" and planner is not None
                and EXTERNAL_HOLD_MARK in str(row.get("blocker") or "")):
            _lift_external_hold(planner, item, agent_id)
        ready.append(row)
    return ready, waiting, blocked


_TRANSPORT_ERROR = re.compile(
    r"ConnectionResetError|ConnectionRefusedError|Connection refused|Connection reset"
    r"|Errno 104|Errno 111|RemoteDisconnected|Bad Gateway|Service Unavailable"
    r"|\b50[234]\b.{0,40}(?:Server Error|Gateway|Unavailable)", re.I)


def transport_flake_jobs(repo: Path, branch: str) -> list[str]:
    """Job ids of failed checks whose log shows a transport error and no test failure.

    GRPH-1501: a check that could not talk to the server did not run, which is not a fail.
    A log with any pytest `FAILED` or `ERROR <nodeid>` line is a real failure and is never listed.
    """
    from . import propose
    not_failed = propose._PASSING | propose._RUNNING
    try:
        done = propose._gh(repo, "pr", "view", branch, "--json", "statusCheckRollup")
        if done.returncode != 0:
            return []
        rollup = json.loads(done.stdout or "{}").get("statusCheckRollup") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    jobs: list[str] = []
    for check in rollup:
        verdict = str(check.get("conclusion") or check.get("state") or "").upper()
        if verdict in not_failed:
            continue
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        if not m:
            return []
        try:
            # Actions logs carry pytest colour. `gh api` refuses that body unless
            # this flag is set, and the CI-red note then names no tests (GRPH-1758).
            got = propose._gh(repo, "api",
                              f"repos/{{owner}}/{{repo}}/actions/jobs/{m.group(1)}/logs",
                              "--allow-escape-sequences")
        except (OSError, subprocess.SubprocessError):
            return []
        if got.returncode != 0:
            if not _TRANSPORT_ERROR.search(got.stderr or ""):
                return []
        else:
            log = _ANSI.sub("", got.stdout or "")
            if _failed_tests_from_log(log) or not _TRANSPORT_ERROR.search(log):
                return []
        jobs.append(m.group(1))
    return jobs


def _rerun_transport_flake(repo: Path, branch: str, item: str, head: str, logged: set) -> bool:
    """Rerun a red head's jobs ONCE when every failure was a transport error (GRPH-1501)."""
    from . import propose
    key = ("ci_flake_rerun", item, head)
    if key in logged or not branch:
        return False
    jobs = transport_flake_jobs(repo, branch)
    if not jobs:
        return False
    logged.add(key)
    for job in jobs:
        try:
            propose._gh(repo, "run", "rerun", "--job", job)
        except (OSError, subprocess.SubprocessError):
            return False
    observe.emit("review_ci_flake_rerun", item=item, commit=head,
                 detail=f"{item}: CI died on a transport error at {head[:12]}; rerun {','.join(jobs)}")
    return True


_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_JOB_ID = re.compile(r"/job/(\d+)")
#: A pytest short-summary outcome line. `ERROR <nodeid>` is how pytest reports a failure in a
#: fixture's setup or teardown — a pytest-timeout hit there, a DB error in a fixture — and it
#: names the test as plainly as `FAILED` does (GRPH-2389). The ERROR form must name a test file
#: (`path.py` or `path.py::id`), so a captured `ERROR    app.mod:file.py:12 ...` log record or a
#: bare `ERROR:` message is not taken for one.
_FAILED_LINE = re.compile(
    r"^\s*(?:\d{4}-\d\d-\d\dT[\d:.]+Z\s+)?"
    r"(FAILED\s+\S.*|ERROR\s+\S*\.py(?:::\S+)?(?:\s.*)?)$")
#: The tally: `N failed` or `N error(s)` anywhere in pytest's counts, so `41 passed, 1 error
#: in 4.23s` is kept as well as `2 failed, 40 passed` (GRPH-2389).
_TALLY_COUNTS = r"(?:\d+ [a-z]+, )*\d+ (?:failed|errors?)\b"
_TALLY_LINE = re.compile(rf"=+\s*({_TALLY_COUNTS}.*?)\s*=+\s*$|^(\d+ failed, .*)$"
                         rf"|^({_TALLY_COUNTS}.* in [\d.]+s\b.*)$")


#: What an Actions log says when the runner killed the job rather than a step failing: the
#: `timeout-minutes` message, and the `##[error]The operation was canceled.` the running step
#: ends on (GRPH-1968: the SQLite job's log ended at pytest 99% with exactly that).
_TIMEOUT_LINE = re.compile(r"has exceeded the maximum execution time of (\d+) minutes?")
_CANCELED_LINE = re.compile(r"##\[error\]The operation was cancell?ed\.")


def job_killed(log: str, verdict: str = "") -> str:
    """Why a red job has no FAILED line because it never got to fail one, or "" (GRPH-1968).

    A job cancelled by its own `timeout-minutes` ends mid-pytest: no FAILED line and no
    tally, which used to read as "log read, no pytest FAILED lines found" — a sentence that
    sends the reader hunting for a test failure that does not exist. The bound is named when
    the log carries it; a cancel with no stated bound says it may be either.
    """
    m = _TIMEOUT_LINE.search(log or "")
    if m:
        return (f"timed out — the job hit its {m.group(1)}-minute timeout-minutes and was "
                "cancelled before pytest finished; no test failed, the job ran out of time")
    if verdict.upper() == "TIMED_OUT":
        return ("timed out — the job hit its timeout-minutes and was cancelled before pytest "
                "finished; no test failed, the job ran out of time")
    if _CANCELED_LINE.search(log or "") or verdict.upper() == "CANCELLED":
        return ("cancelled before pytest finished (`The operation was canceled.`) — a "
                "timeout-minutes kill or a manual/superseding cancel, not a test failure")
    return ""


#: An Actions log line's leading timestamp, stripped before a vitest or tsc line is matched.
_LOG_STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
#: A vitest failure: ` FAIL  <file> > <suite> > <test>`, or ` FAIL  <file>` alone when the
#: whole file failed to load (GRPH-2471). The file must look like a JS/TS source, so a prose
#: line that happens to start with FAIL is not taken for one.
_VITEST_FAIL = re.compile(r"^\s*FAIL\s+(\S+\.[cm]?[jt]sx?)(?:\s+>\s+(.+?))?\s*(?:\[.*\])?\s*$")
#: The first error line vitest prints under a FAIL heading: `AssertionError: expected ...`,
#: `TypeError: ...`, `Error: ...`.
_VITEST_ERROR = re.compile(r"^\s*((?:[A-Z]\w*)?Error\b:?.*)$")
#: vitest's tally: `Tests  1 failed | 120 passed (121)`.
_VITEST_TALLY = re.compile(r"^\s*Tests\s+(\d+ failed\b.*?)\s*$")
#: A TypeScript compiler error, in tsc's plain `file(line,col): error TSnnnn: msg` form or its
#: `--pretty` `file:line:col - error TSnnnn: msg` form (GRPH-2471).
_TSC_ERROR = re.compile(
    r"^\s*(\S+?)(?:\((\d+),\d+\)|:(\d+):\d+\s+-)\s*:?\s*error\s+(TS\d+):\s*(.*?)\s*$")
#: The formats the reader looks for, named in the note when it finds none of them.
_FORMATS_LOOKED_FOR = ("pytest FAILED/ERROR, vitest FAIL, tsc `error TS`")


def _vitest_and_tsc_from_log(lines: list[str], max_lines: int = 10) -> list[str]:
    """vitest `FAIL` tests (each with its first error line) and tsc errors (GRPH-2471).

    A frontend job's log carries neither pytest form, so before this the note said "no pytest
    FAILED or ERROR lines found" for a vitest failure that named its test plainly.
    """
    vitest: list[str] = []
    tsc: list[str] = []
    tally = ""
    for i, line in enumerate(lines):
        m = _VITEST_FAIL.match(line)
        if m:
            entry = f"FAIL {m.group(1)}" + (f" > {m.group(2)}" if m.group(2) else "")
            for nxt in lines[i + 1:i + 12]:
                if _VITEST_FAIL.match(nxt):
                    break
                e = _VITEST_ERROR.match(nxt)
                if e:
                    entry += f" - {e.group(1).strip()}"
                    break
            if entry not in vitest:
                vitest.append(entry)
            continue
        t = _TSC_ERROR.match(line)
        if t:
            entry = f"{t.group(1)}:{t.group(2) or t.group(3)} error {t.group(4)}: {t.group(5)}"
            if entry not in tsc:
                tsc.append(entry)
            continue
        v = _VITEST_TALLY.match(line)
        if v:
            tally = f"vitest: {v.group(1)}"
    out = vitest[:max_lines]
    if tally:
        out.append(tally)
    return out + tsc[:max_lines]


def _failed_tests_from_log(log: str, max_lines: int = 10, max_bytes: int = 2048) -> str:
    """The failures a job log names: pytest `FAILED`/`ERROR <nodeid> - <message>` lines plus its
    last tally line, then vitest `FAIL` tests and tsc `error TS` lines (GRPH-2471)."""
    log = _ANSI.sub("", log).replace("\r", "")
    failed: list[str] = []
    tally = ""
    for line in log.splitlines():
        m = _FAILED_LINE.match(line)
        if m and m.group(1).strip() not in failed:
            failed.append(m.group(1).strip())
        t = _TALLY_LINE.search(re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s+", "", line.strip()))
        if t:
            tally = (t.group(1) or t.group(2) or t.group(3) or "").strip()
    out = failed[:max_lines]
    if tally:
        out.append(tally)
    out += _vitest_and_tsc_from_log([_LOG_STAMP.sub("", ln) for ln in log.splitlines()],
                                    max_lines)
    return "\n".join(out).encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


def failed_test_summary(repo: Path, branch: str) -> str:
    """The failing tests of `branch`'s red CI jobs, or why they could not be read (GRPH-1458).

    `gh` works here (the planner's machine) and not in a child's sandbox, so the cause is read
    once, now, and travels in the note. A bare job name is never the whole answer: when the
    log cannot be read the summary says so.
    """
    from . import propose
    not_failed = propose._PASSING | propose._RUNNING
    try:
        done = propose._gh(repo, "pr", "view", branch, "--json", "statusCheckRollup")
        if done.returncode != 0:
            return ("failing test names unavailable: gh pr view failed "
                    f"({(done.stderr or '').strip()[:200]})")
        rollup = json.loads(done.stdout or "{}").get("statusCheckRollup") or []
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return f"failing test names unavailable: could not read the check rollup ({exc})"
    parts: list[str] = []
    for check in rollup:
        verdict = str(check.get("conclusion") or check.get("state") or "").upper()
        if verdict in not_failed:
            continue
        name = str(check.get("name") or check.get("context") or "unknown job")
        m = _JOB_ID.search(str(check.get("detailsUrl") or check.get("targetUrl") or ""))
        if not m:
            parts.append(f"{name}: log could not be read (no job id in the check URL)")
            continue
        try:
            got = propose._gh(repo, "api",
                              f"repos/{{owner}}/{{repo}}/actions/jobs/{m.group(1)}/logs",
                              "--allow-escape-sequences")
        except (OSError, subprocess.SubprocessError) as exc:
            parts.append(f"{name}: log could not be read ({exc})")
            continue
        if got.returncode != 0:
            parts.append(f"{name}: log could not be read "
                         f"(gh api: {(got.stderr or '').strip()[:200]})")
            continue
        body = _failed_tests_from_log(got.stdout or "")
        killed = job_killed(_ANSI.sub("", got.stdout or ""), verdict)
        if body:
            parts.append(f"{name}:\n{body}")
        elif killed:
            parts.append(f"{name}: {killed}")
        else:
            parts.append(f"{name}: log read, no pytest FAILED or ERROR lines found "
                         f"(looked for {_FORMATS_LOOKED_FOR})")
    return "\n".join(parts) or "failing test names unavailable: no failed check in the rollup"


#: The prefix `merge.reopen_on_red` writes on `bounce_reason` (backend/app/services/fleet.py).
REOPEN_ON_RED = "merge.reopen_on_red"
_REOPEN_HEAD = re.compile(r"signed-off head ([0-9a-f]{7,40})")


def red_tests_note_marker(head: str) -> str:
    return f"gbfleet: failing tests at reopened head {head or 'unknown'}"


def name_red_tests(planner: Graphban, repo: Path, item_id: str, agent_id: str = "") -> str | None:
    """Name the failing tests on an item `merge.reopen_on_red` sent back (GRPH-1458).

    The server reopens with the failing JOB names only ("failing jobs: fleet, windows"), and
    the resumed child cannot read the log — its sandbox refuses `gh`, and should. `until`
    runs where `gh` works, so before the next child is spawned on the item it reads the red
    jobs' logs and appends their pytest FAILED lines as an evidence note, which the child
    reads in `get_item_details`. Once per reopened head: the note is the record, so a
    restarted loop does not write it twice. Returns the note written, else None.
    """
    try:
        details = planner.call("get_item_details", id=item_id)
    except Exception:  # noqa: BLE001 - a read failure is silence, as in `_item_brief`
        return None
    if not isinstance(details, dict):
        return None
    reason = str(details.get("bounce_reason") or "")
    if not reason.startswith(REOPEN_ON_RED):
        return None
    m = _REOPEN_HEAD.search(reason)
    marker = red_tests_note_marker(m.group(1) if m else "")
    for ev in details.get("evidence") or []:
        if isinstance(ev, dict) and str(ev.get("detail") or "").startswith(marker):
            return None
    branch = str(details.get("branch") or "").strip()
    tests = (failed_test_summary(repo, branch) if branch else
             "failing test names unavailable: the item records no branch to read CI for")
    note = f"{marker} (read by gbfleet from the CI job logs; gh is not needed):\n{tests}"
    args: dict = {"id": item_id, "evidence": [{"kind": "note", "detail": note}]}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("red_tests_refused", item=item_id,
                     detail=f"{item_id}: could not record the failing tests: {exc}")
        return None
    observe.emit("red_tests_named", item=item_id, detail=note[:400])
    return note


REVIEW_CI_RED = "gbfleet.review_ci_red"


def ci_red_reopen_note(head: str, job: str, tests: str = "") -> str:
    """Evidence on a review row whose CI failed, sent back to its builder (GRPH-1471)."""
    lead = (f"{REVIEW_CI_RED}: CI red at {head[:12]} — failing check: {job}. "
            "gbfleet held review until the branch is green; fix on the branch, then move "
            "back to review.")
    if tests:
        return f"{lead}\nFailing tests:\n{tests}"
    return lead


def ci_red_blocker(head: str, job: str, tests: str = "") -> str:
    """Legacy name for the prose in a red-CI reopen note (GRPH-1392, GRPH-1471)."""
    return ci_red_reopen_note(head, job, tests)


#: The prefix `bounce_reason` carries when `_return_or_block_ci_red` sent the row back.
CI_RED_BOUNCE = "gbfleet CI red:"


def _return_or_block_ci_red(planner: Graphban, row: dict, head: str, job: str, agent_id: str,
                            *, repo: Path | None = None, branch: str = "") -> bool:
    """Bounce a red review row to its author once; reopen a later red head to `next`.

    False when the write was refused (the row then falls back to a reviewer).
    A second red head is not parked `blocked`: that status is not claimable.
    """
    item = str(row.get("id") or "")
    if review_held(row):
        # GRPH-1501: a live review claim decides first; a rework would race its sign-off.
        return False
    reason = row.get("bounce_reason")
    if reason is None:
        try:
            details = planner.call("get_item_details", id=item)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            details = None
        reason = details.get("bounce_reason") if isinstance(details, dict) else ""
    if str(reason or "").startswith(CI_RED_BOUNCE):
        return _block_ci_red(planner, item, head, job, agent_id, repo=repo, branch=branch)
    tests = failed_test_summary(repo, branch) if repo is not None and branch else ""
    args: dict = {"id": item, "reason": f"{CI_RED_BOUNCE} {ci_red_blocker(head, job, tests)}"}
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("bounce", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_ci_red_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("review_ci_red_bounced", item=item, commit=head, job=job,
                 detail=f"{item}: returned to its author on {job} at {head[:12]}")
    return True


def _block_ci_red(planner: Graphban, item: str, head: str, job: str, agent_id: str,
                  *, repo: Path | None = None, branch: str = "") -> bool:
    """Reopen a review row to `next` when its CI is red. False when the write was refused.

    GRPH-1471: a free-text `blocked` blocker is not claimable — the builder must get the item
    back with the failing tests named, not a sentence that nothing hands out.
    """
    tests = failed_test_summary(repo, branch) if repo is not None and branch else ""
    note = ci_red_reopen_note(head, job, tests)
    args: dict = {
        "id": item,
        "status": "next",
        "blocker": "",
        "evidence": [{"kind": "note", "detail": note}],
    }
    if agent_id:
        args["agent_id"] = agent_id
    try:
        planner.call("update_item", **args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("review_ci_red_unrecorded", item=item, detail=str(exc))
        return False
    observe.emit("review_ci_red_reopened", item=item, commit=head, job=job,
                 detail=f"{item}: reopened on {job} at {head[:12]}")
    return True


#: Statuses a builder's blocker leaves its item in (GRPH-1708). One read each per poll.
_BUILDER_CI_STATUSES = ("blocked", "next")
_BUILDER_CI_LIMIT = 200

#: A builder blocker that is about CI or a missing local engine, not a person (GRPH-1708).
_BUILDER_CI_BLOCKER = re.compile(
    r"\b(?:ci|postgres(?:ql)?|suite_green|engine_evidence|github actions|gh)\b",
    re.IGNORECASE,
)


def _in_wave_scope(row: dict, prd: str | None, line: str | None) -> bool:
    """Only the drain's own PRD or line. An unscoped drain matches nothing here."""
    if line:
        return row.get("line_id") == line
    if prd:
        return str(row.get("prd_id") or "") == prd
    return False


def _has_wait_tag(row: dict) -> bool:
    tags = row.get("tags") or []
    return any(str(t) in wait_mod.WAIT_TAGS for t in tags if t)


def is_builder_ci_blocker(blocker: str) -> bool:
    """Whether a free-text blocker names CI / Postgres / gh / suite_green (GRPH-1708)."""
    text = str(blocker or "").strip()
    if not text or deps.is_hold(text):
        return False
    if outcome_mod.is_no_progress_blocker(text):
        # GRPH-2428. The stop quotes what the children were told, and that may name CI. It
        # waits on a person; it is not a builder mistaking a missing local CI for a wait.
        return False
    return bool(_BUILDER_CI_BLOCKER.search(text))


def _builder_ci_misblocked_rows(
    planner: Graphban, prd: str | None, line: str | None,
    *, inside: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """Items a builder blocked mistaking missing local CI for a human wait (GRPH-1708).

    Narrow on purpose: the row is in this drain's PRD or line, was built (`built_by`) on a
    pushed `branch`, carries NO typed `wait:*` tag (a typed wait is a person's, P30 D11), and
    its blocker text is about CI / Postgres / gh / suite_green — not a dependency hold, not a
    decision. Anything else is left exactly as the wait read found it.
    """
    if not prd and not line and inside is None:
        return []
    # GRPH-2395: a `--drain` run names its rows with `inside` (the record's scopes).
    in_scope = inside if inside is not None else (lambda r: _in_wave_scope(r, prd, line))
    out: list[dict] = []
    seen: set[str] = set()
    for status in _BUILDER_CI_STATUSES:
        got = planner.call("search_items", status=status, fields="full",
                           limit=_BUILDER_CI_LIMIT)
        rows = got.get("results") if isinstance(got, dict) else None
        if not isinstance(rows, list):
            raise ToolFailed("search_items", "error",
                             f"{status} listing carried no results list")
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("id") or "")
            if not item_id or item_id in seen:
                continue
            if not in_scope(row):
                continue
            if _has_wait_tag(row):
                continue
            if not str(row.get("built_by") or "").strip():
                continue
            if not str(row.get("branch") or "").strip():
                continue
            if not is_builder_ci_blocker(str(row.get("blocker") or "")):
                continue
            seen.add(item_id)
            out.append(row)
    return out


def _apply_builder_ci_blockers(
    planner: Graphban,
    rows: list[dict],
    repo: Path,
    waits: list[str],
    logged: set[tuple[str, str, str]],
    *,
    agent_id: str = "",
) -> tuple[list[str], bool, bool]:
    """Name builder CI waits and reopen a finished red head. Returns (waits, pending, reopened).

    An id leaves `waits` only when it is reported here as CI pending or CI red. Green or
    unknown CI leaves the row — and every typed wait — exactly as it was.
    """
    pending = False
    reopened = False
    waits = list(waits)
    for row in rows:
        item_id = str(row["id"])
        branch = str(row.get("branch") or "")
        state, head, job = ci_verdict(repo, branch)
        if state not in ("red", "pending"):
            continue
        waits = [w for w in waits if w != item_id]
        if state == "red":
            # One reopen per red head: a child that blocks again on the same red head is
            # named, not re-delegated in a loop.
            key = ("builder_ci_red", item_id, head)
            first = key not in logged
            if first:
                logged.add(key)
                observe.emit(
                    "builder_ci_red", item=item_id, commit=head, job=job,
                    detail=f"{item_id}: builder blocked on missing local CI; "
                           f"CI red at {head[:12]}: {job}",
                )
            if first and _block_ci_red(planner, item_id, head, job, agent_id,
                                       repo=repo, branch=branch):
                reopened = True
            else:
                wait_line = f"{item_id}: CI red ({job})"
                if wait_line not in waits:
                    waits.append(wait_line)
            continue
        pending = True
        key = ("builder_ci_pending", item_id, head)
        if key not in logged:
            logged.add(key)
            observe.emit(
                "builder_ci_pending", item=item_id, commit=head,
                detail=f"{item_id}: builder blocked; CI pending at {head[:12]}",
            )
        wait_line = f"{item_id}: CI pending at {head[:12]}"
        if wait_line not in waits:
            waits.append(wait_line)
    return waits, pending, reopened


def review_held(row: dict) -> bool:
    """Whether somebody is reviewing this row RIGHT NOW (GRPH-1254, GRPH-1290).

    A current server puts a holder in `review_claimed_by` only while `review_claim_holder`
    says the claim is live, and sends `review_claim_lapse` once it is not. Reading the raw
    column as "held" kept a wave idle: `held by review; no expiry reported` while the holder
    was already gone and `claim_review` would have handed the item on.

    An older server sends the raw column and no lapse field. That still reads as held — the
    server has not said otherwise.
    """
    return bool(row.get("review_claimed_by")) and not row.get("review_claim_lapse")


def review_needs_person(row: dict) -> str:
    """The server's reason no agent review can move this row on, or "" (GRPH-1830).

    `review_needs_person` on the row: a blocker is set, or two reviewers said NOT YET on the
    same head and acceptance. `claim_review` withholds it, so spawning a reviewer for it is a
    seat that can only exit. An older server sends nothing, and the row reads as reviewable.

    GRPH-2423: only a person's hold. NOT YETs that only waited on CI (`review_waits_on_ci`,
    see `review_held_for_ci`) and a hold naming a head the row has moved past are not.
    """
    return watcher_mod.needs_person(row)


def review_held_for_ci(row: dict) -> bool:
    """Whether the server holds this row only on NOT YETs that waited on CI (GRPH-2423).

    It is still withheld from `claim_review`, so it starts no reviewer; but it waits on CI,
    not a person, and the server releases it when `suite_green` lands on its head.
    """
    return watcher_mod.review_hold(row)[0] == "ci"


#: What a CI-wait hold's wait line carries (GRPH-2423), so a released one can be dropped.
CI_HELD_MARK = "its NOT YETs only waited on CI"


def ci_held_line(row: dict) -> str:
    """The wait line for a row held only on CI-wait NOT YETs, naming the head (GRPH-2423)."""
    head = watcher_mod.current_head(row)[:12] or "its head"
    return (f"{row.get('id')}: review_waits_on_ci ({CI_HELD_MARK}; withheld from review "
            f"until suite_green lands on {head})")


def review_hold_withheld(row: dict) -> bool:
    """Whether the server's `review_needs_person` withholds this row from `claim_review`
    right now, whoever it waits on (GRPH-1830). An old head's hold is not counted."""
    return watcher_mod.review_hold(row)[0] in ("person", "ci")


def needs_person_line(row: dict) -> str:
    """The wait line for a row waiting on a person: `review-needs-person: <item>: <reason>`."""
    return f"review-needs-person: {row.get('id')}: {review_needs_person(row)[:400]}"


#: `claim_review`'s rule name for a row whose dependency is not done (`WITHHELD_DEPENDENCY`).
REVIEW_REFUSED_DEPENDENCY = "dependencies_open"


def review_refusal(details: dict) -> str:
    """Why `claim_review` withholds this in-review row from EVERY reviewer, or "" (GRPH-2426).

    Read from the row's own `get_item_details`: `brief.blocked_by` is the server's
    unfinished-dependency read, the same one `claim_review` withholds on
    (`dependencies_open`). On GBC-P24 the drain never asked: GBC-405 depended on GBC-485
    (`backlog`), every reviewer was answered `claimed=false`, and each pass spent all three
    slots on reviewers for it while nine ready items waited. A row somebody is reviewing,
    a row not in review, or a row that does not say, reads as reviewable.
    """
    if not isinstance(details, dict) or str(details.get("status") or "") != "review":
        return ""
    if review_held(details):
        return ""
    brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
    deps = [str(d).strip() for d in brief.get("blocked_by") or [] if str(d or "").strip()]
    if deps:
        return (f"{REVIEW_REFUSED_DEPENDENCY}: depends on {', '.join(deps)}, which "
                f"{'is' if len(deps) == 1 else 'are'} not done")
    return ""


def withheld_line(item: str, why: str) -> str:
    """The wait line for a review row the server withholds: `<item>: review withheld (...)`.

    Starts with the id, so `drain_outcome` names it as that item's reason in a notice."""
    return f"{item}: review withheld by the server ({why[:400]})"


#: Reported once per change of reason, not every poll (the GRPH-817 rule).
_refusals_said = _Repeats()


def _review_refused_rows(planner: Graphban, rows: list[dict],
                         memo: dict[str, tuple[str, float]],
                         *, now: Callable[[], float] = time.monotonic) -> dict[str, str]:
    """`{id: reason}` for the review rows `claim_review` withholds from every reviewer.

    Each row is read once, then again every HOLD_RECHECK_SECONDS: the reason is recorded
    with when it was read, and a recorded row gets no reviewer until a re-read finds the
    reason gone or changed. A row somebody holds is not read. A read that fails keeps the
    last answer; with none, the row is reviewable, as it was before this check.
    """
    out: dict[str, str] = {}
    t = now()
    present = set()
    for row in rows:
        rid = str(row.get("id") or "")
        if not rid or review_held(row):
            continue
        present.add(rid)
        known = memo.get(rid)
        if known is not None and t - known[1] < HOLD_RECHECK_SECONDS:
            why = known[0]
        else:
            try:
                details = planner.call("get_item_details", id=rid)
            except (ToolFailed, NotPermitted, ServerUnreachable):
                details = None
            if isinstance(details, dict):
                why = review_refusal(details)
                memo[rid] = (why, t)
            else:
                why = known[0] if known is not None else ""
        if why:
            out[rid] = why
    for gone in [k for k in memo if k not in present]:
        memo.pop(gone, None)
    key = "; ".join(f"{k}={v}" for k, v in sorted(out.items()))
    if out and _refusals_said.changed(key):
        observe.emit("review_withheld", detail="no reviewer for: " + "; ".join(
            f"{k} ({v})" for k, v in sorted(out.items())))
    elif not out:
        _refusals_said.clear()
    return out


def review_retry_backoff(fails: int) -> float:
    """Seconds before the next reviewer after `fails` reviewers exited holding nothing."""
    if fails <= 0:
        return 0.0
    return min(REVIEW_RETRY_BACKOFF_S * 2 ** (fails - 1), REVIEW_RETRY_BACKOFF_MAX_S)


def fruitless_path(repo: Path | str, state: Path | str | None = None) -> Path:
    """Where the count of fruitless passes in a row persists between `until` processes."""
    if state:
        return Path(state) / "fruitless-passes.json"
    return state_root() / f"{repo_key(repo_root(repo))}.fruitless-passes.json"


def fruitless_passes(path: Path) -> int:
    """The recorded count; 0 for a missing or unreadable record."""
    try:
        got = json.loads(path.read_text())
        return max(0, int(got.get("count") or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def fruitless_backoff(count: int) -> float:
    """Seconds the next pass waits after `count` fruitless passes in a row (GRPH-2426)."""
    if count <= 0:
        return 0.0
    return min(FRUITLESS_BACKOFF_S * 2 ** (count - 1), FRUITLESS_BACKOFF_MAX_S)


def record_pass(path: Path, *, spawned: int, claimed: bool) -> int:
    """Count this pass: fruitless when it spawned children and none ever claimed anything.

    Any claim, or a pass that spawned nothing, resets the count. Best effort: a record that
    cannot be written costs the backoff, never the run. Returns the new count."""
    count = fruitless_passes(path) + 1 if spawned and not claimed else 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"count": count}))
    except OSError:
        pass
    return count


# ---- GRPH-2428: a drain that makes no progress stops and tells a person ----
#
# `drain_outcome.note_pass` is the counter; this is where a pass is measured and a stall is
# acted on. The record persists between `until` processes, one per repository and scope,
# because a service starts a new process for every pass.

def no_progress_path(repo: Path | str, state: Path | str | None = None, *,
                     scope: str = "") -> Path:
    """Where the no-progress record for this repository and scope persists."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(scope or "")) or "all"
    if state:
        return Path(state) / f"no-progress.{tag}.json"
    return state_root() / f"{repo_key(repo_root(repo))}.no-progress.{tag}.json"


def no_progress_record(path: Path) -> dict:
    """The persisted record; `{}` for a missing or unreadable one."""
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _save_no_progress(path: Path, record: dict) -> None:
    """Persist the record and mirror its stall for `gbfleet service status`. Best effort: a
    record that cannot be written costs the backstop, never the run."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
    except OSError as exc:
        observe.emit("no_progress_unrecorded", detail=str(exc))
    drain = service_drain()
    if drain is None:
        return
    from . import service as service_mod

    if record.get("stall"):
        service_mod.record_no_progress(drain["service"], dict(record["stall"]))
    else:
        service_mod.clear_no_progress(drain["service"])


def _details(planner: Graphban, item: str) -> dict | None:
    """One item's row, or None when it could not be read. Unread is not "unchanged"."""
    try:
        got = planner.call("get_item_details", id=item)
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None
    return got if isinstance(got, dict) and got.get("status") else None


def _write_no_progress_blocker(planner: Graphban, item: str, entry: dict) -> None:
    """Write the stop onto the item, and mark `entry` when it landed.

    Only over an empty blocker or this backstop's own: a blocker somebody else wrote is
    theirs, and it already keeps the item out of reach.
    """
    current = str(entry.get("blocker") or "")
    if current and not outcome_mod.is_no_progress_blocker(current):
        observe.emit("no_progress_stop_unrecorded", item=item,
                     detail=f"{item} carries its own blocker; left as written")
        return
    text = outcome_mod.no_progress_blocker(entry)
    try:
        got = planner.call("update_item", id=item, blocker=text)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        # The stop still holds in this drain (the record names the item); the next pass
        # tries the write again.
        observe.emit("no_progress_stop_unrecorded", item=item, detail=str(exc))
        return
    entry["marked"] = True
    entry["blocker"] = text
    if isinstance(got, dict) and got.get("status"):
        # A blocker on a `next` item makes it `blocked`: the stop's own doing, not progress.
        entry["status"] = str(got["status"])


def _stop_no_progress_items(planner: Graphban, stall: dict,
                            already: dict | None = None) -> dict[str, dict]:
    """Stop spawning for each item of a stall, and say why on each.

    Returns `{item: {marked, status, blocker, reason}}`: `marked` is whether the blocker
    landed on the server, where every claim path refuses it. An item that finished meanwhile
    is left out; one whose row could not be read is stopped here and written on a later
    pass. `already`: items stopped by an earlier stall, which keep the reason they have.
    """
    stopped: dict[str, dict] = {}
    for item in stall.get("items") or []:
        if item in (already or {}):
            continue
        row = _details(planner, item)
        if row is not None and str(row.get("status")) == "done":
            continue
        entry = {"marked": False, "status": str((row or {}).get("status") or ""),
                 "blocker": str((row or {}).get("blocker") or ""),
                 "reason": str(stall.get("reason") or "")}
        if row is not None:
            _write_no_progress_blocker(planner, item, entry)
        stopped[item] = entry
    return stopped


def _recheck_no_progress_stop(planner: Graphban, record: dict, path: Path) -> dict:
    """Read each stopped item once at the start of a pass; lift what a person let go.

    An item is stopped until a person clears the blocker this backstop wrote, or the item
    is done. Where that blocker never landed (the write was refused, or the server did not
    answer) the stop is held here until the item's status or blocker changes, and the write
    is tried again. A row that cannot be read stays stopped. A person lifting any stop has
    answered the stall: it is over and the count starts again from zero.
    """
    if not record.get("stopped"):
        return record
    kept: dict[str, dict] = {}
    lifted: list[str] = []
    for item, entry in record["stopped"].items():
        entry = dict(entry) if isinstance(entry, dict) else {}
        row = _details(planner, item)
        if row is None:
            kept[item] = entry
            continue
        status, blocker = str(row.get("status")), str(row.get("blocker") or "")
        if status == "done":
            lifted.append(item)
        elif entry.get("marked"):
            if outcome_mod.is_no_progress_blocker(blocker):
                kept[item] = entry
            else:
                lifted.append(item)
        elif (status != str(entry.get("status") or status)
              or blocker != str(entry.get("blocker") or "")):
            lifted.append(item)
        else:
            _write_no_progress_blocker(planner, item, entry)
            kept[item] = entry
    new = {**record, "stopped": kept}
    if lifted:
        new = {"count": 0, "stopped": kept}
        observe.emit("no_progress_cleared", items=lifted, detail=(
            f"{', '.join(lifted)}: no longer stopped (its blocker was cleared, or it "
            "finished); the drain spawns for it again and the count starts from zero"))
    if not kept:
        new.pop("stopped", None)
    if new != record:
        _save_no_progress(path, new)
    return new


def _pass_refusals(wave: Wave, rows: dict[str, dict]) -> list[str]:
    """What the server told this pass's children, as far as the supervisor can read it.

    A child's own conversation is not read. These are the refusals the ledger and the wave
    recorded: why `claim_review` withholds a row, the newest refusal at `done`, a seat or
    delegation the server refused, a spawn that failed, and the review waits.
    """
    said: list[str] = []

    def add(text: str) -> None:
        text = " ".join(str(text or "").split())
        if text and text not in said:
            said.append(text)

    for item, row in sorted(rows.items()):
        for why in (review_refusal(row), review_needs_person(row), _latest_refusal(row)):
            if why:
                add(f"{item}: {why}")
    for refused in wave.delegate_refused:
        add(f"{refused.get('item')}: {refused.get('reason')}")
    for line in list(wave.review_waits) + list(wave.spawn_failed):
        if not outcome_mod.is_stop_line(line):     # this backstop's own wait line
            add(line)
    return said


def _count_pass(planner: Graphban, wave: Wave, path: Path, record: dict, progress: dict, *,
                prd: str | None = None,
                on_notice: Callable[[dict], None] | None = None) -> dict:
    """Count the pass that just ended into the no-progress record. Returns the new record.

    Progress is a branch with a changed file, a completed merge, a build claim, or a changed
    status on an item the pass spawned a child for (a sign-off is one). A pass with none of
    those adds one; any of them resets the count. On the pass that reaches the limit each of
    its items gets the reason as a blocker, and one notice goes to the person.

    A build claim counts as a status change (`next` to `in_progress`) even when the child
    then releases the item: stopping a drain that is working costs more than one more pass.
    """
    seen: dict = progress.get("items") or {}
    items = sorted(i for i in seen if i)
    commits = sum(1 for files in wave.touched.values() if files)
    merges = sum(1 for got in wave.merged.values() if getattr(got, "ok", False))
    claims = sum(1 for c in wave.spawned if getattr(c, "ever_held", None))
    # The rows are read only when nothing else settles it: a pass that committed, merged
    # or claimed is progress whatever they say, and one that spawned nothing is not counted.
    rows = {}
    if wave.spawned and not (commits or merges or claims):
        rows = {item: row for item in items if (row := _details(planner, item)) is not None}
    known = record.get("statuses") or {}
    spent = spend_mod.totals(wave.spend, len(wave.spawned))
    facts = outcome_mod.PassFacts(
        spawned=len(wave.spawned),
        commits=commits, merges=merges, build_claims=claims,
        before={i: str(seen.get(i) or known.get(i) or "") for i in items},
        after={i: str(row.get("status")) for i, row in rows.items()},
        items=tuple(items),
        refusals=tuple(_pass_refusals(wave, rows)),
        tokens=int(spent.get("tokens") or 0),
        unreported=int(spent.get("unreported") or 0))
    new, event = outcome_mod.note_pass(record, facts)
    if event == "stalled":
        stall = new["stall"]
        stall["stalled_at"] = datetime.now(timezone.utc).isoformat()
        newly = _stop_no_progress_items(planner, stall, new.get("stopped"))
        new["stopped"] = {**(new.get("stopped") or {}), **newly}
        observe.emit("no_progress_stalled", detail=stall["reason"], items=sorted(newly))
        notify_no_progress(planner, stall, prd, items=sorted(newly), on_notice=on_notice)
    elif event == "counted":
        observe.emit("no_progress", detail=(
            f"{new['count']} pass(es) in a row made no progress (no commit, sign-off, merge "
            f"or status change); the drain stops spawning for "
            f"{', '.join(new.get('items') or [])} at {outcome_mod.NO_PROGRESS_AFTER}"))
    elif event == "progress" and (record.get("count") or record.get("stall")):
        observe.emit("no_progress_reset", detail=(
            f"progress ({', '.join(outcome_mod.progress_of(facts))}) after "
            f"{int((record.get('stall') or record).get('count') or 0)} pass(es) without any"))
    if new != record:
        _save_no_progress(path, new)
    return new


def notify_no_progress(planner: Graphban, stall: dict, prd: str | None, *,
                       items: list[str] | None = None,
                       on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """The one notice for a drain that stalled on no progress (GRPH-2428).

    The channel a wait reaches a person by: a `stalled` drain notice — posted to the server
    when the run has a PRD, recorded for `gbfleet service status`, and handed to the
    `--on-notify` hook. Each stopped item is one open row carrying the reason, which quotes
    what the children were told; `no_progress` carries the count and the spend of those
    passes. Sent once: `note_pass` answers `stalled` only on the pass that reaches the limit.
    """
    reason = str(stall.get("reason") or "")
    open_items = [{"item": item, "reason": reason}
                  for item in (items or sorted(stall.get("items") or []))]
    if prd:
        try:
            got = planner.post_drain_notice(prd=prd, outcome=outcome_mod.STALLED,
                                            open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            # The person is still told through the hook and the service record below.
            observe.emit("drain_notice_failed", detail=str(exc))
        else:
            if not got.get("changed"):
                # Another host of this drain already said exactly this.
                return None
    notice = {"prd": prd or None, "outcome": outcome_mod.STALLED, "open": open_items,
              "reason": reason,
              "no_progress": {"count": int(stall.get("count") or 0),
                              "spend": dict(stall.get("spend") or {}),
                              "refusals": list(stall.get("refusals") or [])},
              "sent_at": datetime.now(timezone.utc).isoformat()}
    drain = service_drain(prd)
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


def _review_rows(planner: Graphban) -> list[dict]:
    """Raises on a failed read. An empty list means looked and found none."""
    payload = planner.call("search_items", status="review", fields="full", limit=10_000)
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ToolFailed("search_items", "error", "review listing carried no results list")
    return [r for r in rows if isinstance(r, dict) and r.get("id")]


def resolve_prd(planner: Graphban, prd: str) -> str:
    """The canonical key of the PRD `--prd` names (GRPH-1190).

    `get_prd` resolves any spelling the server accepts and answers with the current key as
    `id`. A refusal, or a server that cannot be reached, ends the run with the server's
    reason: comparing against the raw string instead is how the PRD's own review rows came
    to be listed outside it while the run exited idle.
    """
    try:
        got = planner.call("get_prd", prd_id=prd)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        raise ConfigError(f"--prd {prd} could not be resolved: {exc}") from exc
    key = str(got.get("id") or "")
    if not key:
        raise ConfigError(f"--prd {prd} could not be resolved: get_prd answered with no id")
    return key


def _staff_every_row(planner: Graphban) -> bool:
    """Whether `review.staff_every_row` is effectively on (GRPH-1273). Read each cycle from the
    server's S2a resolution. A server that does not answer, or does not know the rule, is off:
    the narrower scope is the one this loop always had."""
    try:
        got = planner.call("get_rule_toggles")
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return False
    for t in (got or {}).get("toggles") or []:
        if t.get("rule_id") == STAFF_EVERY_ROW:
            if t.get("state") == "observing":
                # GRPH-1778: observing, not applied. Staffing widens to rows this wave did not
                # cut, which the observations route cannot record, so the rules read says
                # UNMEASURED for it, never 0.
                return False
            on = t.get("on")
            return bool(on.get("value") if isinstance(on, dict) else on)
    return False


def _split_by_prd(rows: list[dict], prd: str | None,
                  line: str | None = None) -> tuple[list[dict], list[dict]]:
    """(this run's review rows, everyone else's) — GRPH-1188, GRPH-1697. Without `--prd` or
    `--line` every row is this run's, as before. With `--prd`, a row with another `prd_id`, a
    `line_id`, or neither is outside. With `--line`, only the line's own rows are inside."""
    if line:
        return ([r for r in rows if r.get("line_id") == line],
                [r for r in rows if r.get("line_id") != line])
    if not prd:
        return rows, []
    return ([r for r in rows if r.get("prd_id") == prd and not r.get("line_id")],
            [r for r in rows if r.get("prd_id") != prd or r.get("line_id")])


def _widen(beyond: list[dict], prd: str | None, line: str | None) -> list[dict]:
    """What `review.staff_every_row` adds to a run (GRPH-1273, GRPH-1697): other PRDs' rows,
    for a `--prd` run only. Never a row with `line_id`, never a row with neither scope, and
    never anything for a `--line` run."""
    if line or not prd:
        return []
    return [r for r in beyond if r.get("prd_id") and not r.get("line_id")]


def resolve_line(planner: Graphban, line: str) -> str:
    """The key of the project's maintenance line, from `get_context` (GRPH-1697).

    `line` is "" for bare `--line`, or a line id. A PRD id is refused with "use --prd", and a
    project with no line is refused naming `create_line`. Never `get_prd`.
    """
    try:
        got = planner.call("get_context")
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        raise ConfigError(f"--line could not be resolved: {exc}") from exc
    ml = (got or {}).get("maintenance_line")
    if not isinstance(ml, dict) or not (ml.get("id") or ml.get("key")):
        raise ConfigError("--line: this project has no maintenance line; create it with "
                          "`create_line` first")
    names = {str(ml.get(k)) for k in ("id", "key", "line_id") if ml.get(k)}
    key = str(ml.get("key") or ml.get("id"))
    if line and line not in names:
        if "-P" in line or line.upper().startswith("PRD"):
            raise ConfigError(f"--line {line} names a PRD: use --prd")
        raise ConfigError(f"--line {line} is not this project's line ({key})")
    return key


#: An acceptance clause: a list item under an `Acceptance`/`Tests` heading, an `Acceptance:`
#: label line, or a bold/underscore `Acceptance` label. The server's parser is the authority;
#: this only NAMES what is missing for an item the server already left out of its claim pool.
_ACCEPT_RE = re.compile(
    r"^\s*(?:#{1,6}\s*(?:acceptance(?:\s+criteria)?|tests)\b[^\n]*"
    r"|(?:\*\*|__)acceptance(?:\s+criteria)?:?(?:\*\*|__):?[^\n]*"
    r"|acceptance(?:\s+criteria)?:\s*)\n(?:\s*\n)*\s*(?:[-*+]|\d+[.)])\s+\S",
    re.I | re.M)


def _held_by_review(clusters) -> dict[str, str]:
    """Sibling id → the review item whose hold stripped it (`held_because`).

    The review item itself is not a sibling of its own hold. `by` is that item's
    key, not the word "review" and not a live reviewer.
    """
    held: dict[str, str] = {}
    for cluster in clusters or []:
        if not isinstance(cluster, dict):
            continue
        for why in cluster.get("held_because") or []:
            if not isinstance(why, dict):
                continue
            holder = str(why.get("by") or "")
            if not holder:
                continue
            for sibling in why.get("held") or []:
                key = str(sibling)
                if key and key != holder and key not in held:
                    held[key] = holder
    return held


def _unready(planner: Graphban, line: str) -> list[dict]:
    """Open line items the server will not hand out, and why (GRPH-1697, GRPH-1843).

    `[{id, missing}]` when an acceptance clause or a touchpoint is absent.
    `[{id, held_by}]` when the item is ready and the only reason it is out of the
    pool is another item's review hold. Empty means it looked and found none.

    The server computes the missing list (`items.unready_line_items`). An older server
    returns it only on a line seat's `claim_cluster`, which a supervisor must not call. So WHICH
    items are out is the server's verdict, read from its claim pool: a line item counts
    only when it is open, unclaimed and unblocked and `collision_clusters` left it out
    of `items`. A sibling stripped by a review hold lives in `held_because[].held`, not
    in `items` — naming that `missing: acceptance` is how a hold was reported as an
    unfinished description. An item for which neither acceptance nor touchpoints are
    missing, and which no review hold names, is out of the pool for another reason (a
    dependency) and is not listed. A failed read is an empty list: the run is already
    finishing.

    GRPH-1839: a server that carries `line_unready` on `fleet_status` has already said
    which line items lack acceptance or touchpoints, so that list is reported as given
    and nothing here re-derives it. Only a review hold on a ready item is added, from the
    claim pool. The guess below runs only when the key is absent (an older server).
    """
    server = _server_line_unready(planner)
    try:
        clusters = (planner.call("collision_clusters") or {}).get("clusters") or []
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return list(server or [])
    pooled = {str(i) for c in clusters if isinstance(c, dict) for i in (c.get("items") or [])}
    held_by = _held_by_review(clusters)
    named = {u["id"] for u in server} if server is not None else set()
    out: list[dict] = list(server) if server is not None else []
    for status in ("backlog", "next"):
        try:
            got = planner.call("search_items", status=status, fields="full", limit=10_000)
        except (NotPermitted, ToolFailed, ServerUnreachable):
            return out
        for r in (got or {}).get("results") or []:
            if not isinstance(r, dict) or r.get("line_id") != line or r.get("claimed_by") \
                    or r.get("blocker"):
                continue
            rid = str(r.get("id"))
            if rid in pooled:
                continue
            if server is not None:
                # The server's list already names every line item lacking acceptance or
                # touchpoints; anything else held out by a review hold is ready.
                if rid not in named and rid in held_by:
                    out.append({"id": rid, "held_by": held_by[rid]})
                continue
            description = _unready_description(planner, r)
            has_accept = None if description is None else bool(_ACCEPT_RE.search(description))
            has_touch = bool([t for t in (r.get("touchpoints") or []) if str(t).strip()])
            # Ready, and out only because a review item holds its area.
            if rid in held_by and has_accept and has_touch:
                out.append({"id": rid, "held_by": held_by[rid]})
                continue
            missing = []
            if has_accept is None:
                missing.append("unknown")
            elif not has_accept:
                missing.append("acceptance")
            if not has_touch:
                missing.append("touchpoints")
            if missing:
                out.append({"id": rid, "missing": missing})
    return out


def _server_line_unready(planner: Graphban) -> list[dict] | None:
    """The server's `fleet_status.line_unready`, or None when it carries none (GRPH-1839).

    None means an older server, a project with no line, or a failed read: the caller falls
    back to its own check. A list (even empty) is the server's verdict.
    """
    try:
        roster = planner.call("fleet_status")
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return None
    if not isinstance(roster, dict) or not isinstance(roster.get("line_unready"), list):
        return None
    out = []
    for u in roster["line_unready"]:
        if isinstance(u, dict) and u.get("id"):
            out.append({"id": str(u["id"]), "missing": [str(m) for m in u.get("missing") or []]})
    return out


def _unready_description(planner: Graphban, row: dict) -> str | None:
    """The description of a line item left out of the claim pool (GRPH-1831).

    `search_items(fields="full")` carries no `description` key at all, so reading it
    from that row named "acceptance" missing for every left-out item. Only a row that
    actually carries the key is trusted; otherwise it is read with `get_item_details`
    (only left-out candidates reach here, so there are few). None means the read failed
    or carried no description: the caller says "unknown" rather than naming acceptance.
    """
    if "description" in row:
        return str(row.get("description") or "")
    try:
        got = planner.call("get_item_details", id=str(row.get("id")))
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return None
    if not isinstance(got, dict) or "description" not in got:
        return None
    return str(got.get("description") or "")


def _wait_ids(planner: Graphban) -> list[str]:
    """Raises on a failed read. An empty list means looked and found none."""
    return wait_mod.ids(planner)


def _fresh_holdings(agent: dict) -> list[dict]:
    """Holdings that are still a current claim. A stale phase is a dead lease."""
    out = []
    for holding in agent.get("holdings") or []:
        if not isinstance(holding, dict) or not holding.get("id"):
            continue
        if holding.get("phase") == "stale":
            continue
        out.append(holding)
    return out


def _same_path_key(path: str) -> str:
    """One spelling per directory: symlinks resolved (macOS /var -> /private/var)
    and, on Windows, case and separators folded."""
    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = path
    return os.path.normcase(resolved)


def _agent_for_child(child: Child, agents: list[dict]) -> dict | None:
    agent_id = getattr(child, "agent_id", None)
    if agent_id:
        for agent in agents:
            if agent.get("id") == agent_id:
                return agent
    tree = str(getattr(child, "worktree", "") or "")
    if not tree:
        return None
    wanted = _same_path_key(tree)
    for agent in agents:
        got = str(agent.get("worktree") or "")
        if not got:
            continue
        if _same_path_key(got) == wanted:
            return agent
    return None


def _in_claim_window(child, now: float | None = None) -> bool:
    """A child that registered under `CLAIM_WINDOW` ago and has never held anything.

    It has not had the turns it needs to claim, so it is the work starting, not a
    process holding nothing. A hand-built child with no start time is not in it.
    """
    if _has_claimed(child) or list(getattr(child, "ever_held", None) or []):
        return False
    started = getattr(child, "started_at", None)
    if not isinstance(started, (int, float)):
        return False
    registered = started + float(getattr(child, "registration_latency", None) or 0.0)
    now = time.monotonic() if now is None else now
    return now - registered < CLAIM_WINDOW


def _child_currently_holds(child: Child, agents: list[dict]) -> bool:
    """True when this live child's roster row has a non-stale holding.

    Review claims count here and nowhere that salvages or releases: this only
    decides whether the process is in the middle of something. An empty list
    is a child that registered and claimed nothing (GRPH-1401).
    """
    if lapsed_under_live(child):
        # GRPH-1919. The server would not extend this child's lease, so the roster shows
        # no fresh holding — but the process is alive and its item is still `in_progress`.
        # Reading that as "holds nothing" ended the cycle `idle` and SIGTERMed two
        # children with committed work. The keep-alive goes on posting every interval.
        return True
    agent = _agent_for_child(child, agents)
    return bool(agent and _fresh_holdings(agent))


def _roster_agents(supervisor: Graphban) -> list[dict] | None:
    """The roster's agents, or None when it could not be read. Unknown is not empty."""
    try:
        roster = supervisor.call("fleet_status") or {}
    except ServerUnreachable as exc:
        watchdog_mod.current.retry("fleet_status", exc)
        return None
    return [a for a in (roster.get("agents") or []) if isinstance(a, dict)]


def _idle_blocked(supervisor: Graphban, live: list) -> bool:
    """Whether this poll still has a lease to wait on.

    A non-stale build lease anywhere on the roster is one (``_any_holdings``,
    GRPH-1001). A live child of this wave that currently holds an item is the
    other, and a review claim counts: the process is the work, which is the
    half ``_any_holdings`` deliberately does not answer. A running child whose
    holdings are empty is neither, once its claim window (`CLAIM_WINDOW`) is over.
    """
    agents = _roster_agents(supervisor)
    if agents is None:
        # A missed read must not look like a clear backlog: any live child blocks.
        return bool(live)
    for agent in agents:
        if any((h or {}).get("phase") != "stale" for h in build_holdings(agent)):
            return True
    return any(_child_currently_holds(child, agents) or _in_claim_window(child)
               for child in live)


def _stop_children_holding_nothing(
    wave: Wave, children: list[Child], supervisor: Graphban, planner: Graphban, base: str,
) -> None:
    """Stop a child that is still running with nothing held, and reap its tree.

    Leaving it running is how the next cycle adopts a process that holds nothing
    and then never goes idle (GRPH-1401). A child that holds an item stays, and so
    does one still inside its claim window: it has not had the turns to claim yet.
    """
    agents = _roster_agents(supervisor)
    if agents is None:
        return  # roster unread: stop nothing, a child may hold an item
    quitting = [c for c in children
                if c.running and not _child_currently_holds(c, agents)
                and not _in_claim_window(c)]
    for child in quitting:
        stop(child, Reason.SHUTDOWN)
    gone = [c for c in quitting if not c.running]
    if not gone:
        return
    _report_exits(gone, supervisor, wave, ledger=planner)
    _reap_all(wave, gone, client=planner, base_branch=base)


def _any_holdings(supervisor: Graphban) -> bool:
    """True while some LIVE agent holds something. Unknown (unreachable) is False here because
    the caller pairs it with `live`; a stale hold is a dead agent's, not a holding."""
    try:
        roster = supervisor.call("fleet_status")
    except ServerUnreachable as exc:
        watchdog_mod.current.retry("fleet_status", exc)
        return False
    for agent in roster.get("agents") or []:
        # A `stale` hold is a lease older than the presence TTL — a builder that exited with
        # its item in review still shows it. Counting that as "somebody is working" kept a
        # wave waiting on a dead process forever (PRD-39 acceptance walk, run 3).
        # Build leases only (GRPH-1001): a reviewer holding an item is not a builder working,
        # and counting it kept `until` spinning while the only "work in progress" was a review.
        if any((h or {}).get("phase") != "stale" for h in build_holdings(agent)):
            return True
    return False


def emit(report: Report, out=None) -> None:
    """Human lines, then one JSON object. Machines key on the JSON."""
    import sys
    out = sys.stdout if out is None else out
    if report.wave is not None:
        from .cli import report as wave_report
        wave_report(report.wave, out=out)
    print(json.dumps(report.as_json()), file=out)
