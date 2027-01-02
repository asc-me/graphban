"""`gbfleet up` — one wave, deterministically, with no LLM in the loop.

PRD-22 S1. Reads `propose_allocation`, mints nothing, takes pre-minted seats, spawns a
child per seat in its own worktree, waits for them to finish, and reaps. Shippable and
useful alone: if the deterministic version proves sufficient, stopping here is a real
outcome rather than a failure to finish.

**The supervisor never decides a role** (D-j). Every seat's role was fixed by the
server when the planner minted it; redeeming a seat from a pre-authorised pool is not
assigning a role, because the authority was granted at mint time. What the supervisor
decides is HOW MANY of an already-authorised kind to run, and when to stop.

**On `propose_allocation`, honestly.** D-j says the server computes the mix and the
supervisor executes it — but the proposal is computed over the agents *already
registered* (`services/fleet.py:1938`), so before any child exists it returns
`workers: 0` with the rationale "no agents online — nothing to allocate". It cannot
bootstrap. In deterministic mode that is fine, because the operator decided the count
by minting that many seats. So the proposal is read and REPORTED rather than obeyed,
both before and after the wave, and `AllocationRead` keeps "the server has no opinion
yet" separate from "the server says nothing is needed". Those are different answers and
only one of them means stop.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Sequence

from . import adopt as adopt_mod
from .heartbeat import keep as keep_leases
from .heartbeat import note_batch_holders
from .heartbeat import note_refused
from . import matrix as matrix_mod
from . import worktree as wt_mod
from . import adapters
from . import block as block_mod
from . import piece_report
from . import pieces as pieces_mod
from .adapters import explain_exit
from .adapters.qwen_code import ledger_usage, served_model_of, substitution_notice
from .cycle_ledger import CycleLedger
from .client import (Graphban, NotPermitted, ObservationRefused, ProtocolError,
                     ServerUnreachable, ToolFailed, forget_roster, item_heard, item_now,
                     listed_row_now)
from .client import moved as listed_row_moved
from . import drain_outcome as outcome_mod
from . import headroom as headroom_mod
from gbagent.config import SetupFailed, prepare
from .headroom import Headroom
from .hostos import restrict_to_owner
from .lock import Acquired, hold
from . import item_cache
from . import observe
from . import seat as seat_mod
from . import propose as propose_mod
from . import gitlab_remote
from . import shim as shim_mod
from . import touchpoints as tp_mod
from .observe import NEVER_REGISTERED, ChildRecord
from .seat import Seat, instruction_for
from .spawn import (
    REGISTRATION_WINDOW, Child, Launch, LaunchFailed, ModelLimited, NeverRegistered, Reason,
    VendorLimit, await_registration, build_holdings, review_holdings, timed_test_seconds,
    spawn, stop,
)
from .spawn import _resolved
from .worktree import Reaped, Worktree

#: Defaults chosen to be boring. PRD-22's own risk table keeps `max_workers` at 4 on
#: the grounds that human attention is still the ceiling: removing the human from
#: *spawn* does not remove them from *bounce adjudication* and *resume*.
DEFAULT_MAX_WORKERS = 4


@dataclass(frozen=True)
class Limits:
    """Only what can actually be measured (PRD-22 §7).

    There is deliberately no spend ceiling. Vendors report usage inconsistently and
    some not at all in headless output, and a budget guardrail people rely on which
    silently does not bind is worse than none — the reliance is what causes the spend.
    """

    max_workers: int = DEFAULT_MAX_WORKERS
    max_children: int = 8
    #: GRPH-2993. A drain a standing watcher started: `max_children` is not a total, and
    #: the run stops spawning only on children that deliver nothing (`_cap_children`).
    #: `until` only; `up` has a fixed list of seats and no use for it.
    standing: bool = False
    #: Bytes charged per child by the memory gate (GRPH-842). The one limit here that is
    #: about the MACHINE rather than the wave, and it belongs beside the others for the
    #: reason the docstring gives: unlike spend, memory is something this process can
    #: actually measure. See `headroom.py` for where the number comes from.
    child_memory: int = headroom_mod.DEFAULT_CHILD_MEMORY
    child_wall_clock: float = 3600.0
    #: How long a child gets to register before it is presumed broken (S2). A limit the
    #: supervisor enforces because it can measure it, same as the two above — and the
    #: only one of the three whose default is short enough to matter in a test.
    #: None means "the launch's own window, else REGISTRATION_WINDOW" (GRPH-1400); a
    #: number set here (`--registration-window`) overrides every adapter's default.
    registration_window: float | None = None
    #: How long a child may read `offline` on the roster before the backstop stops it
    #: (GRPH-452). NOT the presence TTL, and the difference is the whole point: `offline`
    #: means "no heartbeat within the TTL", which a revoked child and a BUSY one produce
    #: identically. The presence TTL is 150s by default and one run of this repository's
    #: own backend suite is ~9 minutes of silence, so acting on the first reading stops
    #: healthy children for working.
    #:
    #: 1800s is the longest single blocking call this fleet ships — `gbagent`'s run_tests
    #: timeout — so a child cannot legitimately be quieter than this inside one tool call.
    #: Deliberately generous: a revoked child costs extra spend, a killed healthy one
    #: costs the work AND the spend, and only one of those is recoverable.
    disowned_after: float = 1800.0
    #: How long a child may write nothing before the wave REPORTS it as quiet. Not a
    #: kill threshold and deliberately much shorter than `disowned_after`: nothing acts
    #: on it, so a false positive costs one line, while the thing it catches — a child
    #: alive and producing nothing — was previously invisible for the full 1800s and then
    #: blamed on the network. A child in one long tool call will trip this and that is
    #: fine; it is an observation, not an accusation.
    quiet_after: float = 300.0
    #: Cap on vendor subagents each child may start (GRPH-1726). None = say nothing, so the
    #: instruction is unchanged; 0 = tell the child not to spawn any. Written into the
    #: instruction only; no adapter strips the tool.
    subagents: int | None = None


@dataclass(frozen=True)
class AllocationRead:
    """What the server said about the mix, and whether it was in a position to say it.

    `workers: 0` has two meanings and they are opposites. With an empty roster it means
    "I cannot answer yet"; with a populated one it means "nothing more is needed". Left
    as a bare zero, the reassuring reading is the one a supervisor would act on — and it
    would be acting on it at exactly the moment the answer is meaningless.
    """

    workers: int
    reviewers: int
    rationale: str
    #: True when the server had no live agents to allocate over, so the numbers above
    #: describe its ignorance rather than the work.
    uninformative: bool

    #: **For whoever builds the continuous scaling loop.** D-j's escape hatch is a pool
    #: of seats minted up front, with the supervisor deciding how many to redeem rather
    #: than waking an LLM planner for each one. That decision needs a count of
    #: non-colliding work, and `propose_allocation` cannot give it before a child exists.
    #:
    #: The answer is `collision_clusters`, which is already an MCP tool and already
    #: ungated, so it costs nothing against the manifest — but ONLY for the cold start.
    #: It calls `clusters_for_project` directly and does NOT subtract active
    #: reservations, which `propose_allocation` filters for itself. With no agents there
    #: are no reservations and the two agree exactly; once agents hold reservations it
    #: OVERCOUNTS, and a supervisor trusting it would start workers with nothing
    #: non-colliding left to claim.
    #:
    #: So: `collision_clusters` while the roster is empty, `propose_allocation` the
    #: moment it is not. Written down here because "use the other one once warm" is
    #: exactly the kind of rule that gets simplified away by someone tidying.
    #:
    #: This is not needed by `gbfleet mcp`: there the PLANNER decides how many to run,
    #: and it holds both servers, so it can read the clusters itself.

    @classmethod
    def of(cls, payload: dict) -> "AllocationRead":
        rationale = str(payload.get("rationale") or "")
        return cls(
            workers=int(payload.get("workers") or 0),
            reviewers=int(payload.get("reviewers") or 0),
            rationale=rationale,
            uninformative=not (payload.get("mapping") or []),
        )


@dataclass
class Partition:
    """What the supervisor knows about being cut off, and what it may promise.

    PRD-22 D-i. The instinct is to keep running offline until claimed work is finished,
    and it cannot: `sign_off` and `bounce` are server acts, and leases expire
    server-side because heartbeats cannot land. Worse, the unbounded version puts **two
    agents on one item** the moment the partition is one-sided — the laptop is offline,
    the server is fine and re-hands the item — which is the collision that clustering
    exists to prevent.

    **`ceiling` is the presence TTL the server reported**, remembered from the last
    successful call, and it is the honest number rather than the one D-i names. D-i says
    "until a worker's LEASE expires the server will not give its item to anyone else" —
    but `lease_seconds` is known at *claim*, by the child, and the supervisor never sees
    it. What the supervisor is given is `presence_ttl_seconds`, on every `fleet_status`,
    and it is the number that actually decides: past its presence TTL an agent reads
    offline and its item leases lapse into the queue. That is the moment the claim dies.

    **`ceiling is None` means we never learned it, which is not "unbounded".** Treating
    an unknown ceiling as no ceiling is the absence-reads-clean defect aimed at the one
    decision this class exists to make, so it stops the children instead.
    """

    ceiling: float | None = None
    #: How often to post `kind=lease` (GRPH-1116). The server's
    #: `heartbeat_interval_seconds` from the last roster, or None until one has
    #: answered. None is not "never": the keeper uses its own fallback, so the first
    #: ticks are not silent for the whole time the server has not yet been asked.
    heartbeat_interval: float | None = None
    #: Monotonic time contact was lost, or None while the server is answering.
    since: float | None = None
    longest: float = 0.0
    reached_ceiling: bool = False
    #: Items an agent held before the partition and no longer holds after it. Reported
    #: rather than acted on: re-submitting a transition for work the server has already
    #: re-handed is exactly the blind replay D-i forbids.
    reclaimed: dict[str, list[str]] = field(default_factory=dict)
    #: What each agent held at the last successful read, and a snapshot of that taken
    #: the moment contact was lost. Two fields rather than one because they answer
    #: different questions: the first is "what is true now", the second is "what was
    #: true going in", and comparing the live value against itself — which an earlier
    #: version did — can only ever report nothing.
    held: dict[str, list[str]] = field(default_factory=dict)
    held_at_cutoff: dict[str, list[str]] | None = None
    #: Review claims per agent at the last read (GRPH-1413). Separate from `held`.
    reviewing: dict[str, list[str]] = field(default_factory=dict)

    @property
    def offline(self) -> bool:
        return self.since is not None

    def describe(self) -> str:
        if self.ceiling is None:
            return "never learned the server's presence TTL, so nothing could be bounded"
        return f"tolerated up to {self.ceiling:.0f}s (one presence TTL); longest gap {self.longest:.0f}s"


@dataclass(frozen=True)
class WaveBase:
    """The ref this wave's children are cut from, and which rule named it (GRPH-1012).

    Three rules, in order: the operator's `--base`, the project's MEASURED
    `gitops.base_branch`, and the remote's own default ref. `source` says which one
    answered, because "cut from `origin/main`" does not tell an operator whether the
    project chose that or nobody did — and the second is the reading that has to stay
    visible, since it is the one that looks like a decision.

    `ref` is empty only when this repository has no remote to cut from. That is a fact
    about the repo, not a failure to ask, and `source` is then `head`: children are cut
    from whatever the checkout happens to be standing on.
    """

    ref: str
    #: `flag` | `gitops` | `remote_default` | `head`.
    source: str
    #: One line for the operator. Carries what gitops said even when gitops was NOT the
    #: answer, because "the project stated no base" is the half that would otherwise be
    #: inferred from a branch name that looks like everybody's default.
    note: str

    def describe(self) -> str:
        return f"{self.ref or 'the checkout HEAD'} — {self.note}"


@dataclass
class Wave:
    """What one `up` actually did. Every field is something that happened."""

    lock: Acquired | None = None
    #: The base this wave cut its children from, resolved once at startup (GRPH-1012).
    #: None means this wave never resolved one — which is not the same as `WaveBase(ref="")`,
    #: a repo with no remote. Reported by `cli.report` so the summary names the rule.
    base: "WaveBase | None" = None
    before: AllocationRead | None = None
    after: AllocationRead | None = None
    spawned: list[Child] = field(default_factory=list)
    reaped: list[Reaped] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    #: GRPH-1753. Spawn exceptions caught per item, one line each
    #: ("<item>: <Class>: <message>"). Empty means no spawn raised — a missing
    #: list would read the same way, which is how a killed process used to look.
    spawn_failed: list[str] = field(default_factory=list)
    #: GRPH-2234. Set by `_start` when the slot search found every `gb/<wave>-N` under the
    #: cap taken: `{wave, local, remote, detail}`. Empty means it never ran out.
    slots_exhausted: dict = field(default_factory=dict)
    #: GRPH-2234. The last `worktree.Pruned` a drain's branch prune returned, or None
    #: when none has run. `kept_unique` on a stall is read from it.
    last_prune: object = None
    #: GRPH-2234. The slot stall is said once per process.
    slot_stall_said: bool = False
    #: Observation writes (base, lease, PR, salvage) the server refused or never answered
    #: (GRPH-1346). Also in `failures`, one line each, but a count is what the summary can
    #: key `ok` on: a wave whose every record was dropped must not read as clean.
    observations_refused: int = 0
    #: Set once when the observations route refuses this key outright (401/403/404,
    #: GRPH-1648): every later receipt would be refused the same way, so no further child
    #: is spawned and the refusal is reported once, not per call. Empty means not blocked.
    receipts_blocked: str = ""
    #: Seats handed in but never redeemed, because the wave stopped, the machine was
    #: full, the server was unreachable, or `--max-children` was already spent. Not a
    #: seat that was merely past `--max-workers`: those run when a slot frees
    #: (GRPH-929). A count alone cannot say which seat. `unredeemed` names each one.
    unused_seats: int = 0
    #: "<enrolment code>: <why>", one line per seat in `unused_seats`. The code is the
    #: name in the seats file, which is the only name the operator has for a seat that
    #: never became a child. Printed on the wave report and kept out of the observe
    #: log: a log outlives the seat.
    unredeemed: list[str] = field(default_factory=list)
    #: What `hostos.available_memory` read when the launch loop began (GRPH-842), or
    #: None where the host cannot be asked. Reported beside `gated` because an empty
    #: `gated` has two meanings and they are opposites: nothing was refused, or nothing
    #: could be measured and the gate never bound. Same shape as `stale_unmeasured`.
    headroom_at_start: int | None = None
    #: Slots the memory gate refused, with the reading that refused them (GRPH-842).
    #: Separate from `failures` on purpose: nothing went wrong, the machine was full, and
    #: filing it as a failure would send an operator looking for a broken adapter. Also
    #: separate from `unused_seats`, which counts them but cannot say why.
    gated: list[str] = field(default_factory=list)
    offline: bool = False
    partition: Partition = field(default_factory=Partition)
    #: What reached the remote, by branch (GRPH-750). A branch that did not is named here
    #: with its reason: the reviewer reads the BRANCH, so a push that failed silently would
    #: leave them inferring an empty diff.
    published: dict = field(default_factory=dict)
    #: Draft PRs opened for reaped branches, by branch (GRPH-804). A branch that was
    #: published and NOT proposed is work nobody has been asked to merge, which is the
    #: state this exists to make visible rather than to hide.
    proposed: dict = field(default_factory=dict)
    #: GRPH-2599. This cycle's measured capabilities (`gh`, `push`, adapters).
    #: None is not a routed drain host: PR opening stays as it was. A list without
    #: `gh` still pushes and records the build, and does not open a PR.
    capabilities: list[str] | None = None
    #: branch -> why this host left the PR for another host of the same record.
    pr_handoff: dict[str, str] = field(default_factory=dict)
    #: What became of finishing each signed-off item's merge, by item id (GRPH-846). Only
    #: populated under `--merge`; empty otherwise means "not asked", never "nothing to
    #: merge". `Merged.final` says whether the row is settled or still being re-asked.
    merged: dict = field(default_factory=dict)
    #: Files each worker actually changed, by branch. MEASURED here, written back by a
    #: holder with standing (`gbfleet.record.measured`) — the supervisor still cannot
    #: call `update_item`. Empty is reported and is not a write. See `touchpoints.py`.
    touched: dict[str, list[str]] = field(default_factory=dict)
    #: Measured paths that no DECLARED touchpoint covers, by branch (GRPH-785). The
    #: partition that keeps two workers off the same file is computed from `touchpoints`;
    #: a worker changing a file nobody declared means the partition's input was wrong, and
    #: nothing noticed before, because the server unions measured paths into the
    #: declaration and the two stop being distinguishable the moment they are stored.
    #: The supervisor still decides nothing on the ledger with it, but it does refuse to
    #: open a PR for such a branch (GRPH-949, `_refuse_proposal`).
    undeclared: dict[str, list[str]] = field(default_factory=dict)
    #: branch -> the commit its `touched` was last measured from (GRPH-2888), so a hold can
    #: say it. Absent means the measurement did not record one.
    measured_from: dict[str, str] = field(default_factory=dict)
    #: branch -> the worktree record `touched` was last measured on, so the gate can read the
    #: symbols a `file::symbol` declaration is judged by (GRPH-2958).
    measured_tree: dict[str, Worktree] = field(default_factory=dict)
    #: id -> declared touchpoints, as they stood when work was handed out. NOT the operand
    #: `_note_touchpoints` compares against: that is the item as it stands at reap (GRPH-1025).
    #: This is the fallback for when the item cannot be read then.
    declared: dict[str, list[str]] = field(default_factory=dict)
    #: branch -> why its items' declarations could not be re-read at reap, so the undeclared
    #: check compared against the delegation-time snapshot instead (GRPH-1025). Empty means
    #: every comparison used the item as it stood at reap — not that none was made.
    declared_unread: dict[str, str] = field(default_factory=dict)
    #: What each finished child's own result record said the run cost (GRPH-834), by branch:
    #: `{tokens_in, tokens_out, turns_used, adapter}`. Read from the same vendor record
    #: `_report_exits` already posts to the ledger — the numbers existed and reached the
    #: server, and the wave summary was the one place that never saw them.
    #:
    #: A child ABSENT from this dict said nothing, which is not the same as saying zero. The
    #: summary reports the two separately for that reason: "412k tokens" reads as the wave's
    #: total, and it is not the total if four of six children were never counted.
    spend: dict[str, dict] = field(default_factory=dict)
    #: branch -> (asked, answered) where a child ran a model nobody chose (GRPH-982). Present
    #: and empty by default: "no substitution was observed" and "no stream could be read" are
    #: different, and `spend` already says which children reported at all.
    substituted: dict[str, tuple] = field(default_factory=dict)
    #: branch -> the model Qwen Code's usage record says ran (GRPH-2662). Beside the
    #: request, which stays on the child and on the attempt's declared model. Absent
    #: means the ledger was not read, not that the request was served.
    served: dict[str, str] = field(default_factory=dict)
    #: One sentence for the whole run when a usage record disagreed with the request.
    #: Empty means none was seen. Set on the first disagreement and not replaced, so a
    #: wave of substitutions is one notice rather than one per child.
    model_notice: str = ""
    #: branch -> (commits behind, the ref it was measured against). How much had landed on
    #: the trunk that this worker never had in front of it (GRPH-786). A reviewer reading a
    #: branch cut from a base the trunk has moved past is reading a diff against a world
    #: that no longer exists, and nothing said so. The count is the measurement; whether it
    #: blocks a proposal is `behind_clean` / `behind_block` (GRPH-1087).
    stale: dict[str, tuple] = field(default_factory=dict)
    #: Set when the trunk could not be fetched. "We could not ask" is not "nothing moved",
    #: and reporting the second for the first is the failure this whole check is about.
    stale_unmeasured: str = ""
    #: branch -> "N behind ref, no shared files, merges clean", and ONLY when both checks
    #: ran and neither fired (GRPH-1087). Present means the branch may be proposed despite
    #: `stale`. Absent does not mean that: a stale branch with no entry here is refused.
    behind_clean: dict[str, str] = field(default_factory=dict)
    #: branch -> why being behind blocks the proposal, when the check ran and found a
    #: shared file, a merge-tree conflict, or could not be asked. The unclassified stale
    #: case (no entry here either) still refuses, with the older "rebase before proposing".
    behind_block: dict[str, str] = field(default_factory=dict)
    #: branch -> (commits behind, ref, shared files) for a branch that shares files with
    #: the missed commits and still merges clean (GRPH-1236). `propose_branch` merges `ref`
    #: in, pushes, and proposes. If that fails, the branch is refused as before.
    behind_merge: dict[str, tuple] = field(default_factory=dict)
    #: branch -> (ref, conflicted files) where merge-tree found a real conflict (GRPH-1236).
    #: The PR is withheld and the item goes back to `next` with a resume brief.
    behind_conflict: dict[str, tuple] = field(default_factory=dict)
    #: PRD-41 D21: each matrix resolution this wave made, with every stage. `until`
    #: prints the list on its report (empty = looked, none resolved — not an absence).
    resolutions: list = field(default_factory=list)
    #: Files changed on more than one branch in this wave — path -> branches. The check
    #: that needs no declaration to be right: two workers changed the same file, observed
    #: rather than predicted. If touchpoints were wrong this still fires; if they were
    #: right and the divvy was wrong this still fires.
    collided: dict[str, list[str]] = field(default_factory=dict)
    #: Children the roster currently reads `offline` that have NOT been stopped, by agent
    #: id, with how long they have been quiet. Reported rather than acted on: a quiet
    #: child is usually one in a long tool call, and the previous version's mistake was
    #: treating that state as a verdict (GRPH-452). Surfacing it means a wave that ends
    #: with a child quiet for twenty minutes says so, instead of the operator learning it
    #: from a kill that named the wrong cause.
    quiet: dict[str, float] = field(default_factory=dict)
    #: Children that produced no output for longer than `Limits.quiet_after`, and for how
    #: long. LOCAL evidence, unlike `quiet` above, which is the server's view: this one
    #: survives a partition and needs nothing from the vendor. Reported, never acted on —
    #: a child inside one long tool call is legitimately silent, and file writes are
    #: buffered, so silence is weak evidence of anything (GRPH-579).
    silent: dict[str, float] = field(default_factory=dict)
    #: Adapters in this wave that have no debug flag, when debug was asked for. Named so
    #: `--debug` cannot quietly mean "debug for some of them".
    debug_gaps: list[str] = field(default_factory=list)
    #: Why this wave ended. `ok` is true only for the two idle reasons (P30 D6).
    #: Empty until something decides: `up` writes `idle` when the children left and
    #: nothing failed; `seats-unredeemed` when children left cleanly and seats were
    #: still never started; `until` (D1) writes `idle-with-waits` when only typed
    #: human waits remain.
    reason: str = ""
    #: GRPH-1669. The tool error a roster or allocation read answered with, once one has.
    #: Set by `server_failed`; the wave stops on it with one FAILED line naming the tool and
    #: the server's message, rather than a traceback and no summary.
    server_error: str = ""
    #: GRPH-1247, GRPH-1372. What the vendor said is out of quota this wave, keyed by the
    #: stored entitlement's name — or by the adapter name when the launch used no record (the
    #: default login): {"entitlement" ("" for none), "adapter", "vendor" (the record's vendor
    #: text, else the adapter), "said" (the vendor's own words, never parsed), "seen_at"
    #: (epoch seconds)}. Process memory only: nothing here is written to disk, and a child
    #: that registers later does not clear it. Reported in the terminal JSON.
    exhausted: dict[str, dict] = field(default_factory=dict)
    #: GRPH-1372. Adapters this wave stopped walking — a second `VendorLimit` for the vendor,
    #: or no record left to try on it — mapped to what the vendor said. `_skip_exhausted`
    #: drops these from matrix resolution for the rest of the wave.
    vendor_out: dict[str, str] = field(default_factory=dict)
    #: GRPH-1372. `VendorLimit`s seen per adapter this wave; the second one ends the walk.
    vendor_limits: dict[str, int] = field(default_factory=dict)
    #: GRPH-2118. Consecutive never-registered exits per adapter, and the adapters this run
    #: called dead after `ADAPTER_DEAD_AFTER` of them. `until` stops spawning a dead adapter
    #: and falls back to another configured one; reported in the terminal JSON.
    adapters: outcome_mod.AdapterHealth = field(default_factory=outcome_mod.AdapterHealth)
    #: GRPH-2665. Item id -> the notice for a tier whose only model is usage-limited.
    #: Not a stall and not `adapters.dead`: the other models on that adapter still spawn.
    model_holds: dict[str, str] = field(default_factory=dict)
    #: GRPH-1372. Adapters a child was started on, and adapters tried that never started
    #: one, in order. Both always reported, so "the wave continued" names who it continued on.
    vendors_launched: list[str] = field(default_factory=list)
    vendors_tried: list[str] = field(default_factory=list)
    #: GRPH-1372. The registry (`gbfleet entitlement`) as read at wave start.
    records: list = field(default_factory=list)
    #: PRD-62 S1↔S3 (GRPH-1258). Entitlement ids each adapter runs on, as the operator named
    #: them (`--entitlement ADAPTER=ID`). Empty means the wave reports nothing to the headroom
    #: ledger, which is S1 exactly as it was.
    entitlements: dict[str, list[str]] = field(default_factory=dict)
    #: Why the ledger stopped being written this wave ("" while it is). Set on the first
    #: refusal — a plan without capacity routing answers every event with 402 — so one
    #: refusal ends the attempts instead of repeating on every spawn.
    ledger_off: str = ""
    #: PRD-62 S4 (GRPH-1479). Org entitlements from `list_entitlements`, keyed by id. Empty
    #: when capacity routing is off or the registry could not be read — `_next_record` then
    #: keeps file order.
    entitlement_registry: dict = field(default_factory=dict)
    #: Child exit 75 — stuck, evidence written, item released. Visible, not a
    #: supervisor failure (P30 D6). Exit 70 is a failure and lives in `failures`.
    give_ups: list[str] = field(default_factory=list)
    #: Salvage branches this wave checked out instead of cutting from HEAD (P30 D9).
    resumed: list[str] = field(default_factory=list)
    #: Resume attempted and abandoned — spawn from HEAD, leftover ref stays listed.
    resume_misses: list[str] = field(default_factory=list)
    #: GRPH-1785. The item's own branch could not be checked out, so this seat was
    #: not started on any other branch. Each entry is {item, branch, worktree}.
    #: `worktree` is the checkout that holds the branch, or "" when resume failed
    #: without one. The drain emits `resume_blocked` from these and withdraws the
    #: delegation, so the item stays claimable.
    resume_blocked: list[dict] = field(default_factory=list)
    #: Names this wave refused because the remote already had them (GRPH-1088). The
    #: next free slot is cut instead. Recorded as the refusal `create` raised, so the
    #: report says which name and which commit were left alone.
    remote_taken: list[str] = field(default_factory=list)
    #: Items a reaped child no longer held, so reap did not release them (GRPH-949). INFO,
    #: not `failures`: the child delivered to review, or its lease lapsed and moved on, and
    #: the server would rightly refuse the release. One line per item.
    lease_moved: list[str] = field(default_factory=list)
    #: A build lease the server refused to extend while the bound child's process was still
    #: alive (GRPH-1349). One line per item, naming the pid — a lapse under a live child is
    #: an event, not silence.
    lease_lapsed_live: list[str] = field(default_factory=list)
    #: Claims the server's offline sweep cleared while this wave ran (GRPH-2675). One line
    #: per item, deduped. The holder may have been a live builder gone quiet, so the pass
    #: summary counts these instead of letting them read as ordinary in_progress/next churn.
    requeued_offline: list[str] = field(default_factory=list)
    #: `review` rows held up because a live child is running: one line per row, naming the
    #: child's item (GRPH-1349).
    review_waits: list[str] = field(default_factory=list)
    #: GRPH-1024. Items this wave did not re-delegate because their work is already in
    #: the base: item id -> the signal that matched and what it believed. Present and
    #: empty by default. A missing map would read as "nothing was held", which is how a
    #: bounced remainder exited the wave as idle. A bounce is not an entry — it is
    #: delegated, because the remainder is the work.
    in_base: dict[str, str] = field(default_factory=dict)
    #: Branches pushed but NOT proposed as a PR, with why (GRPH-949): a change outside every
    #: declared touchpoint, or a base the trunk has moved past in a way that matters — a
    #: shared file, a merge conflict, or a behind-check that could not be asked (GRPH-1087).
    #: Also in `proposed` as skipped.
    unproposed: dict[str, str] = field(default_factory=dict)
    #: branch -> the head this wave pushed while its child was STILL RUNNING, because one of
    #: the child's items had already reached `review` (GRPH-987). Kept apart from `published`,
    #: which is the reap's: an early push is the one that closes the window a reviewer outside
    #: this checkout loses, and it happens before there is any diff shape, staleness or
    #: touchpoint measurement to propose against. Empty means no item reached review ahead of
    #: its child, which is the ordinary case and not a failure to publish.
    published_in_review: dict[str, str] = field(default_factory=dict)
    #: branch -> the items this wave saw in `review` while their branch was NOT readable off
    #: this machine (GRPH-987). A reviewer handed one of these can only bounce for a reason
    #: that is not the diff, and that bounce lands on the builder's vendor and model, so the
    #: exposure is recorded rather than left to be inferred from a bounce_reason. Empty means
    #: every item seen in review was published before it could be claimed.
    review_unreadable: dict[str, list[str]] = field(default_factory=dict)
    #: Set when the ledger could not be asked what is in `review`. "We could not ask" is not
    #: "nothing was awaiting review", and an empty `review_unreadable` reads as the second —
    #: the same shape as `stale_unmeasured`, for the same reason.
    review_unmeasured: str = ""
    #: branch -> the head already put to the remote by the early publish, whatever it answered
    #: (GRPH-987). The retry guard, and deliberately not folded into `published_in_review`:
    #: that one says what a reviewer can read, this one says what has already been asked. A
    #: watch tick runs every poll interval — every second on `gbfleet mcp` — so without it a
    #: refused push becomes a `git push` per tick against a remote that already said no, inside
    #: the loop everything else waits on. One attempt per REVISION: the reap pushes again at the
    #: end of the wave, so a transient refusal costs the early publish and not the work.
    review_publish_tried: dict[str, str] = field(default_factory=dict)
    #: branch -> the head a draft PR was opened for while its child was STILL RUNNING and
    #: still held the claim, because the child pushed that head itself (GRPH-2758). Kept apart
    #: from `proposed`, which is the reap's: this is the proposal that lets CI attest
    #: `suite_green` before the child exits, so a migration item waits on a run that can
    #: actually start instead of spending the wall clock or rerunning the full suite locally.
    #: Empty means no child pushed ahead of its reap, which is the ordinary case.
    proposed_on_push: dict[str, str] = field(default_factory=dict)
    #: branch -> (head, monotonic time) of the last `ls-remote` ask while a running child had
    #: committed but not yet pushed (GRPH-2758). A push moves no local ref, so the ask cannot
    #: be gated on the head alone; this bounds the polling to one ask per revision per
    #: `PUSH_PROPOSE_RECHECK_SECONDS` instead of one per tick.
    push_propose_asked: dict[str, tuple] = field(default_factory=dict)
    #: branch -> the undeclared files an item on it was last held from review for
    #: (GRPH-1591). A key, not a dedupe on its own: a hold is posted once per REVIEW EPISODE.
    #: The server takes the item out of review when it records the hold, so seeing it in
    #: review again means its builder moved it there again, and that is held again.
    undeclared_held: dict[str, tuple] = field(default_factory=dict)
    #: Branches whose last `undeclared_held` post the server refused (an older server does not
    #: know the kind). The item stayed in review, so without this every tick would repost it.
    undeclared_hold_refused: set[str] = field(default_factory=set)
    #: item -> the head its unfinished block was last held at, and the head its pieces'
    #: commits were last noted at (GRPH-2839). One post per head, not one per tick.
    block_held: dict[str, str] = field(default_factory=dict)
    block_noted: dict[str, str] = field(default_factory=dict)
    #: Set when this wave could not read an item's evidence, so it could not tell whether a
    #: commit of that item is already in the trunk (GRPH-1053). Empty means the check ran,
    #: or no push needed it. A push that went ahead anyway is not "nothing had landed".
    landed_unmeasured: str = ""
    #: Original branch -> (side branch, why). A salvage or rework that must not move the
    #: ref a landed fix already uses (GRPH-1053).
    diverted: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: Original branch -> the name its tip was pushed under instead, because the remote
    #: already had the original carrying another item's commits (GRPH-2479).
    moved: dict[str, str] = field(default_factory=dict)
    #: "{item}: pinned until {stamp}" for a bounce pin whose author has no live child
    #: (GRPH-1324). Cleared when that item is delegated. An exit while any remain names
    #: them under `waits` and is not `idle`.
    pin_waits: list[str] = field(default_factory=list)
    #: "{item}: {reason}" for a signed-off merge this drain is still trying (GRPH-1577).
    #: Set by `until` while `Merger.watching` is non-empty. A stop in that state is
    #: `merge-pending`, never `idle`: the item is unmerged and the miss can still clear.
    merge_pending: list[str] = field(default_factory=list)
    #: `{item, reason}` for a ready item whose delegation this wave refused and did not
    #: later hand off (GRPH-1643). An exit while any remain is `stalled`, not `idle`:
    #: the item is still ready. Empty means none were refused. A missing list would
    #: read the same way, which is how a drain exited idle for hours.
    delegate_refused: list[dict] = field(default_factory=list)
    #: GRPH-2727. Items whose reach refusal this run has already noticed. One notice per
    #: item per run: the refusal is recorded once, and the item is skipped for the rest of
    #: the run instead of re-refused every cycle. Empty means none were refused for reach.
    reach_noticed: set[str] = field(default_factory=set)
    #: GRPH-3530. Framing tickets already named for a planner in this drain.
    framing_logged: set[str] = field(default_factory=set)
    #: GRPH-2701. `{item, paths}` for a ready item whose touchpoints name no file in
    #: this repo, though a top-level directory they name does. Empty means this pass
    #: found none. A missing list would read as "another repo", which is how a wrong
    #: path sat for hours with the drain calling it someone else's.
    touchpoints_missing: list[dict] = field(default_factory=list)
    #: GRPH-2576. What `list_project_links` said about filing. None means the drain
    #: did not read links — not the same as none gone. "" means it read and none
    #: are gone. "the link is gone" is the sentence when a row's filing says so.
    link_status: str | None = None
    #: GRPH-2579. `"{item} waiting on {deps}"` for items whose brief names a
    #: linked project's unlanded work. None means briefs were not read — not the
    #: same as looked and found no wait, which is []. `cross_project_other` is
    #: the open items that are not this wait; None is the same unread.
    cross_project_waits: list[str] | None = None
    cross_project_other: list[str] | None = None
    #: GRPH-2816. The reads this `until` cycle got no answer to, and why each ready item it
    #: left was left. A fresh one per cycle; `up` never fills it.
    cycle: CycleLedger = field(default_factory=CycleLedger)

    @property
    def ok(self) -> bool:
        """True only for idle and idle-with-waits (P30 D6).

        A wave that exits 0 with leftover unsigned `review` is a failed run; that
        check is `until`'s (D1). `up` writes `idle` when every child left and the
        supervisor itself did not fail — a completed one-shot, not a leftover
        backlog.
        """
        return self.reason in ("idle", "idle-with-waits")


#: Builds the argv and config for one child. GRPH-449 replaces the caller-supplied
#: version with a per-vendor registry; until then the operator names the command, which
#: is what "selection is explicit, never inferred" asks for anyway.
#: The fourth argument is where this child's vendor debug log should go, or None when
#: debug was not asked for. Positional and required rather than optional-by-duck-typing:
#: a factory that quietly ignored it would produce a fleet running without the debug
#: output its operator believes they turned on.
LaunchFactory = Callable[[Seat, Worktree, Path, "Path | None"], Launch]


def _roster(client: Graphban, partition: Partition, *, fresh: bool = False) -> dict | None:
    """Read the roster, remembering what the server said about presence.

    Returns None when the server is unreachable. Every supervisor read of `fleet_status`
    goes through here so the ceiling and the moment of last contact are recorded
    wherever the call happens, rather than at one call site somebody remembers.

    `fresh` asks the server even when this `until` tick already has a roster (GRPH-2791):
    for the registration poll, which is waiting for the answer to change.
    """
    if fresh:
        forget_roster(client)
    try:
        payload = client.fleet_status()
    except ServerUnreachable:
        if partition.since is None:
            partition.since = time.monotonic()
            # Snapshot on the way IN, because this is the last moment the answer is
            # knowable. Taken here rather than in the caller so there is one place that
            # decides what "before the partition" means.
            partition.held_at_cutoff = dict(partition.held)
        return None

    ttl = payload.get("presence_ttl_seconds")
    if isinstance(ttl, (int, float)) and ttl > 0:
        partition.ceiling = float(ttl)
    gap = payload.get("heartbeat_interval_seconds")
    if isinstance(gap, (int, float)) and gap > 0:
        partition.heartbeat_interval = float(gap)

    holdings = _holdings(payload)
    if partition.since is not None:
        partition.longest = max(partition.longest, time.monotonic() - partition.since)
        partition.since = None
        for agent, items in (partition.held_at_cutoff or {}).items():
            lost = [i for i in items if i not in holdings.get(agent, [])]
            if lost:
                # Reported, never replayed. Re-submitting a transition for work the
                # server has already re-handed is exactly the blind replay D-i forbids,
                # and §4 means the supervisor could not submit one anyway.
                partition.reclaimed.setdefault(agent, []).extend(lost)
        partition.held_at_cutoff = None

    partition.held = holdings
    partition.reviewing = {
        a["id"]: [h.get("id") for h in review_holdings(a) if h.get("id")]
        for a in (payload.get("agents") or []) if a.get("id")
    }
    return payload


def _remember_holdings(children: Sequence[Child], partition: Partition) -> None:
    """Keep the last non-empty holdings per child. Live roster after release is empty."""
    for child in children:
        if not child.agent_id:
            continue
        # Current, not remembered: a reviewer that finished its row has claimed nothing now.
        child.review_items = list(partition.reviewing.get(child.agent_id) or [])
        items = [i for i in (partition.held.get(child.agent_id) or []) if i]
        if items or child.review_items:
            child.ever_claimed = True
        if items:
            child.held_items = list(items)
            # GRPH-1079: remembered, not replaced. The next reading drops an item the child
            # moved to review, and that item's work is still on this branch.
            seen = child.ever_held
            seen += [i for i in items if i not in seen]


def _claim_rows(client: Graphban) -> dict:
    """Every item's row as `item_status` reads it. `claims` asks for those columns only: as
    full rows this sent every item's evidence, and was the costliest read on the server
    (GRPH-3628). A server without the argument refuses it by name and is asked as before."""
    try:
        return client.call("search_items", fields="full", claims=True, limit=10_000)
    except ToolFailed as exc:
        if exc.code != "validation" or "claims" not in str(exc):
            raise
    return client.call("search_items", fields="full", limit=10_000)


def item_status(client: Graphban) -> dict[str, dict]:
    """id -> {status, claimed_by, claimed_at} for `choose_resume`. Empty if this client may not read items.

    D9 bounce: CLI `up` and MCP `spawn` must resume without the caller injecting `items=`.
    `search_items` is a read; ALLOWED_TOOLS stays two. Callers that permit this extra
    read get resume; a pure supervisor client gets {}.

    `claimed_at` is included so `choose_resume` can distinguish a live lease from a stale
    one (GRPH-850): an `in_progress` item whose holder stopped heartbeating is eligible
    for resume even though `claimed_by` is still set.
    """
    try:
        payload = _claim_rows(client)
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return {}
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        out[str(row["id"])] = {
            "status": row.get("status") or "",
            "claimed_by": row.get("claimed_by") or "",
            # GRPH-850: `choose_resume` uses this to decide whether the lease is stale.
            # `item_dict` emits unix seconds (or "" when nobody holds).
            "claimed_at": row.get("claimed_at") or "",
            # The DECLARATION the partition was computed from (GRPH-785). Only the FALLBACK
            # for the reap-time check since GRPH-1025: comparing against this snapshot
            # refused children for touchpoints they had correctly added mid-build.
            "touchpoints": list(row.get("touchpoints") or []),
            # GRPH-1031: a bounced item's recorded branch is the head the next spawn
            # resumes. Absent from the lean projection; `fields=full` carries both.
            "branch": row.get("branch") or "",
            "bounce_reason": row.get("bounce_reason") or "",
            # GRPH-2622: a conflicted backport is cut from stable. `_start` can
            # only see that when this snapshot keeps the column.
            "backport": row.get("backport") if isinstance(row.get("backport"), dict) else {},
        }
    return out


def _holdings(roster: dict) -> dict[str, list[str]]:
    """Build leases per agent. Review claims are excluded — see `build_holdings`.

    This feeds `partition.held`, `_remember_holdings` and from there the salvage subject, so
    a review claim arriving here would end up as an item a reaped reviewer's branch is filed
    against (GRPH-1001 review bounce).
    """
    return {
        a["id"]: [h.get("id") for h in build_holdings(a)]
        for a in (roster.get("agents") or [])
        if a.get("id")
    }


def _read_allocation(client: Graphban, wave: Wave) -> AllocationRead | None:
    try:
        return AllocationRead.of(client.propose_allocation())
    except ServerUnreachable as exc:
        wave.offline = True
        wave.failures.append(f"server unreachable: {exc}")
        return None
    except ToolFailed as exc:
        # GRPH-1669. The server answered, with an error. Not D-i's partition — there is no
        # ceiling to wait out — but the allocation is unknown, so the wave stops here.
        record_server_error(wave, exc)
        return None


def record_server_error(wave: Wave, exc: ToolFailed) -> None:
    """Remember the first tool error a supervisor read answered with, as ONE failure line.

    Idempotent: the reads after the first one fail the same way, and a page of identical
    FAILED lines buries the one that says what happened. `str(exc)` names the tool and the
    server's message (`fleet_status: error: internal error`).
    """
    if wave.server_error:
        return
    wave.server_error = str(exc)
    wave.failures.append(f"server error: {exc}")
    observe.emit("server_error", tool=getattr(exc, "tool", ""), detail=str(exc))


def server_failed(wave: Wave, children: Sequence[Child], exc: ToolFailed) -> list[Child]:
    """A roster or allocation read failed with a tool error mid-wave: record it once and
    stop every running child (GRPH-1669). Returns the children it stopped.

    Stopped rather than left running: the supervisor is about to exit, and a child it no
    longer watches is the orphan this exists to prevent — nobody enforces its wall clock,
    nobody reaps its tree, nobody pushes its work. The caller reaps them, which salvages
    and publishes what they did.
    """
    record_server_error(wave, exc)
    stopped: list[Child] = []
    for child in children:
        if child.running:
            stop(child, Reason.SERVER_ERROR)
            stopped.append(child)
    return stopped


def _rooted(repo: Path | str, workspace: Path | str | None) -> tuple[Path, Path]:
    """The tree children are cut from, and the workspace they are cut into.

    **Two different questions, and only one of them wants the main working tree** (GRPH-784).

    The WORKSPACE is per-repository, because the lock is: `hold()` resolves through
    `repo_root` internally, so a workspace that forked per worktree would put children where
    the next supervisor does not look while both hold the same lock. It is also why this is
    one function for `up` and `until` — `mcp` already resolved and those two did not, and
    nothing compared the three.

    The REPO is the tree the operator launched in, resolved and nothing more. `--repo`
    defaults to `.`, and `Path(".").name` is the EMPTY STRING, so deriving the workspace from
    it produced `-gbfleet` and `git worktree add` read the leading dash as a switch — that is
    the bug this function was added for, and it is fixed by resolving the workspace's root,
    not by moving the repo.

    Sweeping `repo` to the main tree as well moved the BASE COMMIT every child is cut from,
    silently: `worktree.create` runs `rev-parse HEAD` with `cwd=repo`, so a wave launched
    from a linked worktree would have built its children on the main tree's HEAD instead of
    the branch the operator was standing on. On a machine whose main checkout is detached and
    behind, that is every child built on a stale commit, with no error — it surfaces as
    reviewers reading diffs against the wrong base. Caught in review of the fix above.
    """
    from .state import repo_root

    launched_in = Path(repo).resolve()
    root = repo_root(launched_in)
    return launched_in, (Path(workspace) if workspace
                         else root.parent / f"{root.name}-gbfleet")


class NotAdmitted(VendorLimit):
    """The headroom ledger refused `spawn_start` (`admitted: false`) for this adapter's
    entitlement. A VendorLimit so S1's failover takes the next adapter, with the server's
    own reason as the words — nothing was launched, so nothing is reported as a limit hit."""


def _spend_tokens(facts: dict) -> int | None:
    """Total tokens from a vendor result record, or None when it reported none."""
    if not any(k in facts for k in ("tokens_in", "tokens_out")):
        return None
    return int(facts.get("tokens_in") or 0) + int(facts.get("tokens_out") or 0)


def _report_child_spend(wave: Wave, ledger: Graphban | None, child: Child,
                        facts: dict) -> None:
    """PRD-62 S3: headroom `spend` from the same record `wave.spend` already captured."""
    tokens = _spend_tokens(facts)
    if tokens is None or ledger is None or wave.ledger_off:
        return
    ents = wave.entitlements.get(child.adapter) or ()
    if not ents:
        return
    seat = Seat(code="", server_url="", api_key="", entitlements=tuple(ents))
    _report_event(wave, ledger, seat, "spend", tokens=tokens)


def _report_event(wave: Wave, ledger: Graphban | None, seat: Seat, event: str,
                  text: str = "", *, tokens: int | None = None) -> list[str]:
    """Report `event` for each entitlement the seat's adapter runs on; return the refusals.

    Best effort, except that a `spawn_start` the server refuses (`admitted: false`) is
    returned for the caller to honour. Any other failure — a plan without capacity routing
    (402), an unreachable server, a revoked tool — turns the ledger off for the wave and
    the wave goes on as S1 does without it.
    """
    refused: list[str] = []
    if ledger is None or wave.ledger_off or not seat.entitlements:
        return refused
    for ent in seat.entitlements:
        args = {"id": ent, "event": event}
        if text:
            args["vendor_text"] = text
        if event == "spend" and tokens is not None:
            args["tokens"] = tokens
        try:
            got = ledger.call("report_entitlement_event", **args)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            wave.ledger_off = f"{event} {ent}: {exc}"
            observe.emit("ledger_off", detail=wave.ledger_off)
            return refused
        if event == "spawn_start" and got.get("admitted") is False:
            refused.append(str(got.get("reason") or "not admitted"))
    return refused


def _note_unredeemed(wave: Wave, seat: Seat, reason: str) -> None:
    """One seat that never got a child, and why.

    The count in `unused_seats` cannot say which seat. A wave that prints only
    the count reads as a bug in the fleet, which is the report an operator
    chased when the machine was full. The enrolment code is the name in the
    seats file. It stays on the wave, for the report, and is not emitted: the
    observe log outlives the seat.
    """
    text = reason.splitlines()[0].strip() if reason else "unspecified"
    line = f"{seat.code}: {text[:240]}"
    if line in wave.unredeemed:
        return
    wave.unredeemed.append(line)
    wave.unused_seats += 1


def _park(wave: Wave, pending: list[Seat], reason: str) -> None:
    """Name every seat still waiting, then forget them so a later pass cannot."""
    for seat in pending:
        _note_unredeemed(wave, seat, reason)
    pending.clear()


def _free_slots(limits: Limits, children: Sequence[Child]) -> int:
    """How many more children may start right now.

    `--max-workers` is concurrent. `--max-children` is the total this `up` may
    spawn, including children adopted from a supervisor that died. The old `up`
    took the minimum once, as the size of its only batch, and dropped the rest.
    """
    live = sum(1 for child in children if child.running)
    return max(0, min(limits.max_workers - live, limits.max_children - len(children)))


def _no_slot_reason(limits: Limits, children: Sequence[Child]) -> str:
    live = sum(1 for child in children if child.running)
    if limits.max_workers - live <= 0:
        return (
            f"--max-workers {limits.max_workers} leaves no free slot "
            f"({live} still running)"
        )
    return (
        f"--max-children {limits.max_children} reached "
        f"({len(children)} child process(es) already in this wave)"
    )


#: Why a seat was not started after the observations route refused this key (GRPH-1648).
RECEIPTS_PARKED = "receipts aren't being recorded on this key; no child was started"


def seats_unrecordable(client, seats: Sequence[Seat]) -> list[str]:
    """Why this key could not record observations for these seats; empty when it can.

    GRPH-1648. Asks the server (`kind="seats"` on the observations route, which writes
    nothing) whether this credential may record each seat's base, lease and PR. A planner
    that minted the seats on another key — or on an unscoped key, which no supervisor can
    ever record for — used to surface only as one masked `404 no such item` per receipt,
    after the children were already building.

    A check that did not run is a problem too, not a pass: an older server answers 422 and
    a refused key 403. Only a server that never answered (no status) is left to the
    allocation read, which already parks every seat when the server is unreachable.
    """
    codes = [s.code for s in seats if getattr(s, "code", "")]
    if client is None or not codes:
        return []
    try:
        reply = client.post_observation(item_id="", kind="seats", seats=codes)
    except ObservationRefused as exc:
        if exc.status is None:
            return []
        if exc.status in (401, 403):
            return ["this key cannot record observations at all: recording needs the planner "
                    "role AND either a fleet wave or a project-scoped key (the one `gban "
                    f"setup` mints). Server said: {exc}"]
        return [f"could not check whether this key can record these seats: the server "
                f"answered HTTP {exc.status}. Server said: {exc}"]
    checked = reply.get("checked") if isinstance(reply, dict) else None
    if not isinstance(checked, list):
        return ["could not check whether this key can record these seats: the server's "
                "answer named no seats"]
    out: list[str] = []
    for row in checked:
        if not isinstance(row, dict) or row.get("ok"):
            continue
        index = row.get("index")
        # The line in the seats file and the server's display fragment, never the code: a
        # seat is a bearer token while it lives, and this line reaches the observe log.
        line = index + 1 if isinstance(index, int) else "?"
        out.append(f"seat #{line} ({row.get('seat') or 'unknown'}): "
                   f"{row.get('reason') or 'refused'}")
    if len(checked) < len(codes) and not out:
        out.append("could not check every seat: the server answered for "
                   f"{len(checked)} of {len(codes)}")
    return out


def seats_refusal(problems: list[str]) -> str:
    """The one message `up` and `until` refuse to start with (GRPH-1648)."""
    return ("refusing to start: this key cannot record observations (base, lease, PR) for "
            "every seat, so the wave would run unrecorded. " + "; ".join(problems))


def up(
    repo: Path,
    seats: Sequence[Seat],
    launch_factory: LaunchFactory,
    client: Graphban,
    *,
    wave_name: str = "wave",
    limits: Limits = Limits(),
    state: Path | None = None,
    workspace: Path | None = None,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    debug: bool = False,
    items: dict | None = None,
    merger: "Merger | None" = None,
    base_branch: str = "",
    wave_base: "WaveBase | None" = None,
    host: str = "",
) -> Wave:
    """Run one wave to completion and return what happened.

    Holds the repo lock for the whole wave (D-h), so a second supervisor on this
    repository refuses to start rather than exceeding `max_workers` between them.

    `base_branch` is the operator's `--base`, and `wave_base` an already-resolved answer
    from a caller that needed the ref itself (`cli` builds `--merge`'s Merger out of it).
    Given neither, this resolves one — so there is no route from here to `_tree_for` that
    does not pass a FETCHED base, which is the guarantee GRPH-1012 exists for.
    """
    repo, workspace = _rooted(repo, workspace)
    wave = Wave()

    observe.configure(state)

    chosen = wave_base if wave_base is not None else resolve_wave_base(
        repo, client, base_branch=base_branch)
    wave.base = chosen
    observe.emit("base", detail=chosen.note)
    base = chosen.ref

    with hold(repo, state) as acquired:
        wave.lock = acquired
        leftover: list[Child] = []
        occupied: set[str] = set()
        if acquired.takeover:
            # A supervisor died here. Adopt live PIDs and salvage the rest (P30 D7)
            # rather than logging takeover and starting a new wave beside them.
            observe.emit("takeover", detail=acquired.takeover.describe())
            recovered = adopt_mod.recover(repo, workspace, state)
            leftover, occupied, notes = recovered
            for note in notes:
                observe.emit("adopt", detail=note)
            for child in leftover:
                wave.spawned.append(child)
            # GRPH-830: both takeover paths publish, not just `until`'s. A salvage that
            # depends on which command happened to run next is a salvage the operator cannot
            # rely on.
            publish_salvaged(wave, repo, recovered.salvaged, client=client,
                             base_branch=base)
        # GRPH-1011. The same sweep `gc` runs, over EVERY repository this state directory
        # names rather than only this one: the trees that need it belong to the clone
        # nobody starts a supervisor on again, and `recover` above only ever reaches the
        # trees of the lock we just took. Inside the lock, so this repository answers
        # "held" to the sweep's own try-acquire and is skipped by the rule that protects
        # every other live supervisor. Notes rather than failures — `sweep` does not raise.
        for line in adopt_mod.sweep(state).lines:
            observe.emit("gc", detail=line)
        wave.before = _read_allocation(client, wave)
        if wave.offline:
            # D-i: no new spawns while the server is unreachable. A child that cannot
            # register has no identity, no consumed seat and no claim — spawning one
            # spends money to produce a process nobody can account for.
            _park(wave, list(seats), "server unreachable; no child was started")
            return wave
        if wave.server_error:
            # GRPH-1669. The allocation read came back as a tool error. Nothing started.
            _park(wave, list(seats), "server error; no child was started")
            wave.reason = "server-error"
            return wave

        problems = seats_unrecordable(client, seats)
        if problems:
            # GRPH-1648. Before any child: a wave whose receipts this key cannot record
            # builds, reviews and merges with no base, no lease and no PR on the ledger.
            refusal = seats_refusal(problems)
            wave.failures.append(refusal)
            observe.emit("wait", kind="seats_unrecordable", detail=refusal)
            _park(wave, list(seats), "this key cannot record this seat's receipts; "
                  "no child was started")
            wave.reason = "seats-unrecordable"
            return wave

        children: list[Child] = list(leftover)
        roster_path = adopt_mod.children_path(repo, state)
        # Seats past the concurrent cap stay here and start when a child exits
        # (GRPH-929). Dropping them at the cap was `up --max-workers 1` finishing
        # after the first child and reporting the rest as never redeemed.
        pending: list[Seat] = list(seats)

        def persist() -> None:
            adopt_mod.persist(roster_path, children)

        # Before `_start`, and again on every spawn (P30 D7 bounce). Waiting until
        # the whole start loop returns means a crash in `await_registration` leaves
        # a live pid with no JSON record.
        persist()
        # Built HERE rather than inside `_start`, so its baseline reading is taken with the
        # adopted children already resident: a takeover that inherited three workers must
        # not read the machine as though it were empty.
        room = Headroom(limits.child_memory)
        wave.headroom_at_start = room.baseline
        if items is None:
            items = item_status(client)
        # The declaration snapshot the divvy used: the reap-time fallback (GRPH-1025).
        _declared_into(wave, items)

        def refill() -> bool:
            """Start the next seats that fit. False when nothing more will start.

            `--max-workers` is how many run at once. `--max-children` is how many
            this wave may spawn in total, adopted leftovers included. A launch
            failure, a full machine, or a server this wave can no longer reach
            stops the rest: the same refusal would meet every seat still waiting,
            and naming them is the result.

            A cap that is merely full — workers still running, and
            `--max-children` not spent — is not that refusal. Those seats stay
            pending and start when one child exits. Parking them on a full cap
            would be the old drop, one tick later.
            """
            if not pending:
                return False
            # D-i. The check before the first batch only sees `wave.offline`,
            # which is the allocation read. A partition that opens later sets
            # `partition.offline` and stops the running children at the ceiling;
            # the next refill used to start a batch that cannot register
            # (GRPH-929 bounce). Each of those children costs a worktree and a
            # vendor process to record never-registered.
            if wave.offline or wave.partition.offline:
                _park(wave, pending, "server unreachable; no child was started")
                return False
            if wave.receipts_blocked:
                # GRPH-1648. A child spawned now would build with nothing recording it.
                _park(wave, pending, RECEIPTS_PARKED)
                return False
            for child in children:
                if child.branch:
                    occupied.add(child.branch)
            for branch in wave.resumed:
                occupied.add(branch)
            slots = _free_slots(limits, children)
            if slots <= 0:
                still_running = any(child.running for child in children)
                child_cap_open = limits.max_children - len(children) > 0
                if still_running and child_cap_open:
                    return False
                reason = _no_slot_reason(limits, children)
                if not child_cap_open:
                    # GRPH-2993: said when it happens, not after the last child exits.
                    observe.emit("spawning_stopped", reason="cap", detail=reason,
                                 live=sum(1 for c in children if c.running))
                _park(wave, pending, reason)
                return False
            batch = pending[:slots]
            del pending[:slots]
            fail_before = len(wave.failures)
            gated_before = len(wave.gated)
            spawned_before = len(wave.spawned)
            try:
                _start(
                    wave, batch, launch_factory, repo, workspace, wave_name, client,
                    limits, debug=debug, occupied=occupied, items=items,
                    into=children, persist=persist,
                    room=room, base=base, host=host,
                )
            except VendorLimit:
                _park(wave, pending, "vendor account is out of quota; the wave stopped")
                raise
            if len(wave.failures) > fail_before or len(wave.gated) > gated_before:
                if len(wave.gated) > gated_before:
                    reason = wave.gated[-1]
                elif wave.receipts_blocked:
                    reason = RECEIPTS_PARKED
                else:
                    reason = "wave stopped: the launch failure is the same for every later seat"
                _park(wave, pending, reason)
                return False
            persist()
            return len(wave.spawned) > spawned_before

        try:
            refill()
            _wait_out(wave, children, limits, client, poll=poll, sleep=sleep, debug=debug,
                      persist=persist, merger=merger, base_branch=base, refill=refill,
                      repo=repo)
        except ToolFailed as exc:
            # GRPH-1669. `fleet_status` (registration wait or watch tick) answered with an
            # error. Stop with one FAILED line, and stop the children too: falling through to
            # the reap below with them still running would remove trees they are writing.
            server_failed(wave, children, exc)
            wave.reason = "server-error"
        # A seat still in `pending` was neither started nor named. Leaving it
        # there reports a clean wave — unused stays 0 — which is the silent
        # drop this command exists to make loud.
        if pending:
            _park(wave, pending, "the wave ended before this seat was started")
        _reap_all(wave, children, client=client, base_branch=base)
        persist()
        if merger is not None:
            # Once more after the reap: the last child's sign-off may have landed between
            # the final tick and its exit, and a wave that ends there would leave the one
            # merge it was asked for to the next run.
            merger.tick(wave)

        if not wave.server_error:
            # Not again after a tool error: it would fail the same way, as a second line.
            wave.after = _read_allocation(client, wave)
        if wave.server_error:
            wave.reason = "server-error"
        elif not wave.failures and not wave.offline:
            # A clean exit that still dropped seats is the failure this command
            # exists to not look like. `ok` is false for any reason but the two
            # idle ones, so the process exits non-zero and the report names them.
            wave.reason = "seats-unredeemed" if wave.unused_seats else "idle"

    return wave


def gitops_base_branch(client) -> tuple[str, str]:
    """The project's MEASURED `base_branch`, or "" plus the reason it is not one.

    Read, never inferred. `source: unmeasured` means the project has stated no base —
    which is not `main`, and is not "no requirements" either. Inventing a trunk here
    would be the same move `gbagent.orient.INSTRUCTION` warns a child off ("do not guess
    main"), made by the one party that can act on it silently: the supervisor cuts the
    worktrees, so a guess becomes every child's history.

    An UNREADABLE `get_context` is reported as unreadable rather than folded into
    unmeasured. Both fall through to the remote's default ref, but they are different
    facts about the project and the note is the only place either one survives.
    """
    if client is None:
        return "", "gitops.base_branch not asked (no ledger client on this call path)"
    try:
        ctx = client.call("get_context") or {}
    except Exception as exc:  # noqa: BLE001 - a base we could not ask for is reported, not fatal
        return "", f"gitops.base_branch unreadable ({str(exc)[:80]})"
    gitops = ctx.get("gitops") if isinstance(ctx, dict) else None
    row = gitops.get("base_branch") if isinstance(gitops, dict) else None
    row = row if isinstance(row, dict) else {}
    source = str(row.get("source") or "unmeasured")
    value = row.get("value")
    if source == "unmeasured" or not isinstance(value, str) or not value.strip():
        return "", f"gitops.base_branch unmeasured (source {source})"
    return value.strip(), f"gitops.base_branch is {value.strip()!r} (source {source})"


def resolve_wave_base(repo: Path, client=None, *, base_branch: str = "",
                      remote: str = "") -> WaveBase:
    """THE ref this wave cuts children from — resolved once, and FETCHED here (GRPH-1012).

    Three rules, first answer wins:

    1. `base_branch`, the operator's `--base`. Refuses when the remote does not have it,
       which is `wt_mod.resolve_base`'s existing behaviour and stays it.
    2. `gitops.base_branch`, when `get_context` reports it MEASURED. A project that has
       stated its trunk is stating where its work lands, and a supervisor that cut from
       the remote default instead would be overruling it without saying so.
    3. The remote's own default ref (`wt_mod.default_ref`), read from the recorded
       `origin/HEAD` symref and never guessed from a list of likely names.

    Every one of them is fetched before this returns, because a remote-tracking ref is
    only as fresh as the last fetch: cutting a child from a stale `origin/main` builds it
    on a world that no longer exists, and the diff a reviewer reads is against that world.
    Rules 1 and 2 fetch inside `resolve_base`; rule 3 fetches here, and a fetch that
    FAILED is said so in the note rather than reported as a current base.

    **The checkout's HEAD is not one of the three.** That was the defect: `up` and MCP
    `spawn` cut from `HEAD`, so a supervisor standing on a feature branch built every
    child on that branch, and a separate clone whose `origin/main` had never been fetched
    looked current to itself. HEAD is reached now only when the repository has no remote
    at all, and then `source` says `head` out loud.
    """
    remote = remote or wt_mod.remote_for(repo)
    if not remote:
        return WaveBase(
            ref="", source="head",
            note="this repository has no remote, so there is nothing to fetch and cut "
                 "from — children are cut from the checkout HEAD",
        )
    if base_branch:
        ref = wt_mod.resolve_base(repo, remote, base_branch)
        return WaveBase(ref=ref, source="flag",
                        note=f"--base {base_branch} → {ref}, fetched")

    branch, gitops_note = gitops_base_branch(client)
    if branch:
        try:
            ref = wt_mod.resolve_base(repo, remote, branch)
        except wt_mod.BaseBranchNotFound as exc:
            # Refused, not fallen past. A measured project rule naming a branch this
            # remote does not have is a misconfiguration the operator has to see: quietly
            # cutting from the default ref instead would put every child of the wave on a
            # base the project never chose, and the wave summary would read as normal.
            raise wt_mod.BaseBranchNotFound(
                f"{gitops_note}, but {exc}. Pass --base to name the ref this wave cuts "
                "from, or correct the project's git process."
            ) from exc
        return WaveBase(ref=ref, source="gitops", note=f"{gitops_note} → {ref}, fetched")

    ref = wt_mod.default_ref(repo, remote)
    if not ref:
        return WaveBase(
            ref="", source="head",
            note=f"{gitops_note}; and {remote} has no default ref recorded here, so "
                 "children are cut from the checkout HEAD",
        )
    fetched = wt_mod.refresh_ref(repo, remote, ref)
    return WaveBase(
        ref=ref, source="remote_default",
        note=f"{gitops_note}, so this cuts from {remote}'s default ref {ref}"
             + (", fetched" if fetched else
                " — THE FETCH FAILED, so this ref is only as fresh as the last one"),
    )


def saved_host_id() -> str:
    """The host id GRPH-2596 saved for this machine.

    A newly cut branch carries it. Read from the same file the heartbeat declares, so
    the branch name and the drain record name the same machine. A wiped state directory
    draws a new id; nothing maps a replaced machine back to the old one.
    """
    from . import host_id as host_id_mod
    from .service import CONFIG_DIR
    return host_id_mod.load_or_create(CONFIG_DIR)


def _tree_for(repo: Path, workspace: Path, wave_name: str, slot: str,
              base: str = "", listed: wt_mod.TakenNames | None = None,
              host: str = "") -> Worktree:
    """One worktree on its own branch.

    A new cut is `gb/<wave>-<host>-<slot>` when `host` is this machine's saved id
    (GRPH-2595). The agent id does not exist yet: it is minted server-side at
    `register_agent`, which cannot happen until the child is running, which cannot
    happen until it has a worktree on a branch. The slot stands in. `host` empty keeps
    the older `gb/<wave>-<slot>` form.

    `base` (GRPH-847) is the ref the worktree is cut from, and every caller now arrives
    here with one resolved by `resolve_wave_base` (GRPH-1012) — so it is a fetched remote
    ref whenever this repository has a remote, and never the checkout's HEAD by accident.
    Empty means HEAD (the default `wt_mod.create` behaviour), which is what a repository
    with no remote falls back to. `listed` is the walk's one read of the taken names, passed
    through to `wt_mod.create` (GRPH-2498).
    """
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        probe = workspace / ".gbfleet-spawn"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise wt_mod.WorkspaceUnwritable(
            f"workspace {workspace} is not writable ({exc}). "
            "Pass --workspace at a path this process can write "
            "(Grok's sandbox allows ~/.grok/ and the repository, not a sibling)."
        ) from exc
    try:
        return wt_mod.create(repo, workspace / f"{wave_name}-{slot}", wave_name, slot,
                             base=base or "HEAD", listed=listed, host=host)
    except wt_mod.GitError as exc:
        text = str(exc).lower()
        if "operation not permitted" in text or "permission denied" in text:
            raise wt_mod.WorkspaceUnwritable(
                f"workspace {workspace} rejected a worktree ({exc}). "
                "Pass --workspace at a path this process can write."
            ) from exc
        raise


def start_one(
    tree: Worktree,
    seat: Seat,
    launch_factory: LaunchFactory,
    client: Graphban,
    limits: Limits,
    partition: Partition,
    *,
    workspace: Path,
    deny: list[str] | None = None,
    allow: list[str] | None = None,
    wave_name: str,
    slot: str,
    on_spawned: Callable[[Child], None] | None = None,
    debug_file: Path | None = None,
) -> Child:
    """Launch one child into one worktree and wait for it to appear on the roster.

    Shared by the wave loop and the stdio `spawn` tool, so the two cannot drift: a
    planner spawning a child by hand must get the same seat handling, the same
    registration window and the same failure text as one the deterministic loop starts.

    **`on_spawned` fires the moment the process exists, before registration is awaited**,
    and that ordering is the point. A child that never registers still ran, still spent
    money, and still needs reaping and a record — so the caller has to know about it
    before the wait that may raise. Folding the two steps into one function without this
    dropped exactly that child out of the wave, and the only symptom was one fewer line
    in a log nobody was reading yet.
    """
    # GRPH-870: run [setup].commands for EVERY adapter, not only gbagent. A fresh
    # `git worktree` has no generated client, no node_modules, no .venv — a vendor
    # child that starts in an unbuilt tree and reports green tests is the worse
    # outcome. `prepare` no-ops when `.gbagent.toml` has no [setup]; a setup that
    # fails refuses the spawn (SetupFailed ⊂ ConfigRefused).
    setup_began = time.monotonic()
    prepare(tree.path)
    setup_seconds = round(time.monotonic() - setup_began, 3)
    if seat.block is not None and seat.item:
        # GRPH-2837. Read from the checked-out branch, so a parent that resumes a stopped
        # one is told which pieces that one finished. GRPH-2839: what the last bounce sent
        # back is reopened on the branch first.
        unwritten = block_mod.reopen(tree.path, seat.item, seat.block)
        if unwritten:
            observe.emit("block_reopen_failed", item=seat.item, branch=tree.branch,
                         detail=f"{seat.item}: the bounce sent back "
                                f"{', '.join(seat.block.bounced)}, and that could not be "
                                f"recorded on {tree.branch}: {unwritten}")
        seat = replace(seat, block_done=block_mod.done_pieces(tree.path, seat.item, seat.block))
        if unwritten and seat.block_done:
            seat = replace(seat, block_done=tuple(
                p for p in seat.block_done if p not in seat.block.bounced))
        seat = _hand_block_to(tree, seat, limits.subagents)
    else:
        _take_block_from(tree, seat)
    launch = launch_factory(seat, tree, _instruction_file(tree, seat, wave_name, limits.subagents), debug_file)
    _rotate_logs(_logs(workspace, f"{wave_name}-{slot}"))
    # Before the process exists, so the record is there when the child registers.
    _record_seat_launch(client, seat, launch)
    child = spawn(
        launch, tree.path, tree.branch, _logs(workspace, f"{wave_name}-{slot}"), base=tree.base,
        # Built per wave under the workspace, not the worktree: a stub directory inside the
        # tree would be salvaged into the child's own branch (GRPH-818).
        shim_dir=shim_mod.build(workspace / "shim", deny=deny, allow=allow),
    )
    child.role = seat.role
    child.setup_seconds = setup_seconds
    if seat.block is not None:
        # Before `on_spawned`, which persists the child: a takeover has to read this cap.
        child.wall_clock_cap = seat.block.wall_clock(limits.child_wall_clock)
        done = seat.block_done
        observe.emit(
            "block_parent", item=seat.item or "", branch=tree.branch,
            pieces=len(seat.block.pieces), done=None if done is None else list(done),
            wall_clock=child.wall_clock_cap,
            detail=(f"{seat.item}: block of {len(seat.block.pieces)} pieces, "
                    + ("finished pieces unread" if done is None
                       else f"{len(done)} already done")
                    + f"; its parent may run {child.wall_clock_cap:.0f}s"))
    if on_spawned is not None:
        on_spawned(child)
    # Through `_roster`, not straight to the client: this is where the partition ceiling
    # is first learned, and routing around it left it None for the whole wave — so the
    # very first missed poll read as "no ceiling known" and stopped every child.
    #
    # An empty roster while unreachable means the registration window still applies, and
    # a partition lasting the whole window is recorded as never-registered rather than
    # lease-lapsed. Slightly the wrong word for the right outcome: a child with no
    # identity has no claim either way (D-i).
    try:
        await_registration(
            child,
            lambda: _roster(client, partition, fresh=True) or {},
            window=registration_window(limits, launch),
        )
    except ToolFailed:
        # GRPH-1669. The roster read answered with a tool error, so this child's
        # registration cannot be confirmed and nothing will supervise it. Stop it before the
        # error leaves: `on_spawned` already put it on the caller's record, so the caller
        # reaps it. Left running, it outlived the `gbfleet mcp` that started it with ppid 1.
        stop(child, Reason.SERVER_ERROR)
        raise
    return child


def _record_seat_launch(client: Graphban, seat: Seat, launch: Launch) -> None:
    """Tell the server what this seat is launched on (GRPH-3117).

    The instruction asks the child to repeat it, and a child that does not left its sign-offs
    reading `model undeclared`. `seat.declare` is what the caller chose, tier included; a
    seat without one is read off the launch when that names a model.

    With neither, this is still a launch (GRPH-3348). `gbfleet up` with a worker seat and a
    literal command names no model, and the supervisor that holds the minter key can record
    the host. An empty body is that host-only post: the client adds this machine. The server
    merges the host into a model already stored and does not replace it.

    Nothing is posted when the program that started this `up` says it recorded the launch
    (`seat.LAUNCH_RECORDED_ENV`). That is the outside reviewer's container: its key does not
    reach the route, its hostname is the container's, and the watcher on the host has posted
    the model and the machine with the key that minted the seat.
    """
    if os.environ.get(seat_mod.LAUNCH_RECORDED_ENV):
        return
    launched = dict(seat.declare or {})
    if launch.model and launched.get("model") != launch.model:
        launched = matrix_mod.declaration(launch.adapter, launch.model)
    if seat.code:
        client.post_seat_launch(seat.code, launched)


def _hand_block_to(tree: Worktree, seat: Seat, subagents: int | None) -> Seat:
    """Leave the block where `gbfleet piece` reads it in the parent's worktree (GRPH-2838).

    The parent's shell has no credential to read the item with, so the block, the lanes its
    subagents may run on and the run's cap are written beside the checkout. When that
    cannot be written the seat goes on with no lanes: the parent is told its pieces cannot
    be handed out, rather than told to run a command that has nothing to read.
    """
    try:
        pieces_mod.write(tree.path, seat.item or "", seat.block, seat.lanes, subagents)
    except pieces_mod.PiecesError as exc:
        observe.emit("block_pieces_unwritten", item=seat.item or "", branch=tree.branch,
                     detail=f"{seat.item}: its pieces cannot be handed to subagents: {exc}")
        return replace(seat, lanes=())
    return seat


def _take_block_from(tree: Worktree, seat: Seat) -> None:
    """Remove the block an earlier item left beside this checkout (GRPH-2838).

    A slot's worktree is used again, and `gbfleet piece` reads whatever is there: without
    this the next child in the slot could hand out the last block's pieces.
    """
    try:
        pieces_mod.clear(tree.path)
    except pieces_mod.PiecesError as exc:
        observe.emit("block_pieces_left", item=seat.item or "", branch=tree.branch,
                     detail=f"{seat.item or tree.branch}: an earlier block is still beside "
                            f"this checkout, and `gbfleet piece` would read it: {exc}")


def registration_window(limits: Limits, launch: Launch) -> float:
    """The window this child gets to register: the run's explicit limit, else what its
    adapter asked for on the launch, else `REGISTRATION_WINDOW` (GRPH-1400)."""
    if limits.registration_window is not None:
        return limits.registration_window
    if launch.registration_window is not None:
        return launch.registration_window
    return REGISTRATION_WINDOW


class ResumeBlocked(Exception):
    """The item's branch could not be checked out, so no child is started.

    `worktree` is the checkout that holds the branch, or "" when resume failed
    without naming one; `reason` is what failed then (GRPH-3329) — a fetch that
    could not reach the remote is not a checkout holding the branch. The drain
    emits `resume_blocked` and withdraws the delegation. Starting on any other
    branch is the defect this exists to close (GRPH-1785).
    """

    def __init__(self, item: str, branch: str, worktree: str = "",
                 reason: str = "") -> None:
        self.item = item
        self.branch = branch
        self.worktree = worktree
        self.reason = reason
        super().__init__(f"{item}: {self.said}; not starting on another branch")

    @property
    def said(self) -> str:
        """The branch and what blocked it, for the drain's event and exit line."""
        if self.worktree:
            return f"{self.branch} is held by {self.worktree}"
        return self.reason or f"{self.branch} is held by an unknown checkout"


def _child_is_running(child: Child) -> bool:
    running = getattr(child, "running", False)
    return bool(running() if callable(running) else running)


def _live_child_owns(path: Path, children: Sequence[Child]) -> bool:
    """True when a still-running child was started in `path`."""
    try:
        want = path.resolve()
    except OSError:
        want = Path(path)
    for child in children:
        if not _child_is_running(child):
            continue
        try:
            if Path(child.worktree).resolve() == want:
                return True
        except OSError:
            continue
    return False


def _item_unheld(row: dict | None) -> bool:
    """True when the item's row says nobody can be building it (GRPH-2066).

    No claimant and not `in_progress`. A row this supervisor could not read is not
    unheld: unknown is not settled.
    """
    if not row:
        return False
    if str(row.get("claimed_by") or "").strip():
        return False
    return str(row.get("status") or "") != "in_progress"


def _reclaim_idle_worktree(
    repo: Path, branch: str, holder: Path, children: Sequence[Child],
    *, unheld: bool = False,
) -> bool:
    """Remove `holder` when this drain may take the branch back (GRPH-1785).

    All four have to be true: it is a linked worktree of this clone, no live
    child owns it, it is clean (no change, no seat file), and its HEAD is the
    local tip of `branch`. Any one missing leaves the checkout where it is. The
    primary worktree is never removed. `git worktree remove` is not forced, and
    it keeps the branch ref.

    GRPH-2031. The HEAD need not be on the remote. Removing a clean checkout of
    the branch tip deletes no commit: they stay on `branch`, which the resume
    then checks out. Requiring a pushed tip refused a holder whose commit was
    local only, on every cycle, for as long as the drain ran.

    GRPH-2066. A seat file and nothing else, when the item is `unheld`. A child
    that an earlier `until` left running when it exited is not adopted by the next
    run (only a takeover adopts), so nothing reaps its tree when it finishes: git
    calls it clean, its HEAD is the pushed tip, and its gitignored seat file kept
    `is_dirty` true on every cycle. With nobody holding the item, no child can be
    building in it, so the seat file is removed as `reap` would and the checkout
    goes with it. Any change git sees still keeps the tree.
    """
    try:
        if holder.resolve() == Path(repo).resolve():
            return False
    except OSError:
        return False
    if _live_child_owns(holder, children):
        return False
    if wt_mod.porcelain(holder):
        return False
    seats = wt_mod.seats_present(holder)
    if seats and not unheld:
        return False
    if not wt_mod.holds_branch_tip(repo, branch, holder):
        return False
    try:
        for rel in seats:
            (Path(holder) / rel).unlink(missing_ok=True)
        if wt_mod.is_dirty(holder):
            return False
        wt_mod.remove_worktree(repo, holder)
    except (OSError, wt_mod.GitError):
        return False
    return True


def _same_path(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return wt_mod.worktree_key(a) == wt_mod.worktree_key(b)


def _shown_paths(lines: Sequence[str], limit: int = 5) -> str:
    shown = ", ".join(lines[:limit])
    if len(lines) > limit:
        shown += f", and {len(lines) - limit} more"
    return shown


def _free_resume_path(
    repo: Path, path: Path, branch: str, children: Sequence[Child],
) -> str:
    """Make `path` usable for `git worktree add <path> <branch>`, or say why not (GRPH-2048).

    "" when the path is free: absent, an empty directory, or a leftover `-resume`
    checkout of `branch` from an earlier resume that is clean, has no live child,
    and whose HEAD is the branch tip — that one is removed (never forced, the ref
    stays) so the resume re-adds it. Anything else is left where it is and the
    reason names the path and what is in it: a dirty tree, another branch, a
    running child, or a directory that is not a worktree of this clone. `git
    worktree add` on any of those fails "already exists" on every cycle.
    """
    path = Path(path)
    if not path.exists():
        return ""
    try:
        want = path.resolve()
    except OSError:
        want = path
    if want not in wt_mod.registered_worktrees(repo):
        try:
            entries = sorted(p.name for p in path.iterdir())
        except OSError as exc:
            return f"{path} already exists and cannot be read ({exc}); not resuming {branch}"
        if not entries:
            return ""
        return (
            f"{path} already exists and is not a worktree of this clone "
            f"(holds {_shown_paths(entries)}); not resuming {branch}"
        )
    on = wt_mod._git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    if on != branch:
        if not on:
            head = wt_mod._git(path, "rev-parse", "--short", "HEAD", check=False).strip()
            on = f"a detached HEAD at {head or 'an unreadable commit'}"
        return f"{path} is a leftover worktree on {on}, not {branch}; not resuming {branch}"
    if _live_child_owns(path, children):
        return f"{path} is in use by a running child; not resuming {branch} there"
    changes = wt_mod.porcelain(path) + [f"seat file {s}" for s in wt_mod.seats_present(path)]
    if changes:
        return (
            f"{path} is a leftover worktree of {branch} with uncommitted changes "
            f"({_shown_paths([c.strip() for c in changes])}); not resuming {branch}"
        )
    if not wt_mod.holds_branch_tip(repo, branch, path):
        return (
            f"{path} is a leftover worktree of {branch} whose HEAD is not the branch tip; "
            f"not resuming {branch}"
        )
    try:
        wt_mod.remove_worktree(repo, path)
    except wt_mod.GitError as exc:
        return f"{path}: could not remove the leftover worktree of {branch} ({exc})"
    return ""


def _resume_miss_once(wave: Wave, detail: str, **fields) -> None:
    """Record a resume miss, and emit it, only the first time this wave sees it (GRPH-2048).

    The drain retries the same resume every cycle. The same leftover path repeated
    hundreds of times reads as noise; once, with its reason, is what an owner acts on.
    """
    if detail in wave.resume_misses:
        return
    wave.resume_misses.append(detail)
    observe.emit("resume_miss", detail=detail, **fields)


def _worktree_in_resume_error(detail: str) -> str:
    """The path from git's 'already used by worktree at', or ""."""
    marker = "already used by worktree at "
    if marker not in detail:
        return ""
    raw = detail.split(marker, 1)[1].splitlines()[0].strip()
    if len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0]:
        raw = raw[1:-1]
    return raw.strip()


def conflict_backport_resume(repo: Path, row: dict | None) -> tuple[str, str]:
    """The branch and stable sha a conflicted backport is rebuilt from.

    ``("", "")`` when this row is not a backport conflict. ``(branch, "")``
    when it is and ``stable`` is not in this clone: the caller must not cut
    from main. An existing branch is left where the builder put it. A missing
    one is created at stable, which is the conflicted pick's base.
    """
    if not isinstance(row, dict):
        return "", ""
    column = row.get("backport")
    if not isinstance(column, dict) or str(column.get("state") or "") != "conflict":
        return "", ""
    item_id = str(row.get("id") or "").strip()
    named = str(column.get("branch") or "").strip()
    branch = named if named.startswith("backport/") else propose_mod.backport_branch(item_id)
    if not branch.startswith("backport/"):
        return "", ""
    onto = propose_mod.stable_rev(repo)
    if not onto:
        return branch, ""
    if not wt_mod.branch_exists(repo, branch):
        try:
            wt_mod._git(repo, "branch", branch, onto)
        except wt_mod.GitError:
            return branch, ""
    return branch, onto


def proposal_base(branch: str, wave_base: str) -> str:
    """The PR base. A ``backport/`` branch is proposed into ``stable``."""
    if (branch or "").startswith("backport/"):
        return propose_mod.STABLE_BRANCH
    return wave_base


#: How far the slot search walks before it says the wave has no free name (GRPH-2234).
#: A path taken by a dirty checkout uses the next slot; past this many, the spawn
#: cannot get a worktree (GRPH-2679). A test of that refusal sets this to 1.
SLOT_SEARCH_LIMIT = 1000


def _fetched_base(repo: Path, base: str) -> str:
    """Fetch `base` when it is a remote-tracking ref, and return the same ref name.

    GRPH-2778. A hold lifts when the forge says the dependency's PR merged, and the
    cut then rev-parses `origin/main`. That ref is only as fresh as the last fetch.
    Wave start fetched it once; a merge that landed later is not in it until this
    fetch. A local ref (`main`, HEAD) is not a remote-tracking name and is left alone.
    """
    ref = (base or "").strip()
    if not ref:
        return ref
    remote = wt_mod.remote_for(repo)
    if remote and ref.startswith(f"{remote}/"):
        wt_mod.refresh_ref(repo, remote, ref)
    return ref


def _start(
    wave: Wave,
    seats: Sequence[Seat],
    launch_factory: LaunchFactory,
    repo: Path,
    workspace: Path,
    wave_name: str,
    client: Graphban,
    limits: Limits,
    debug: bool = False,
    occupied: set[str] | None = None,
    items: dict | None = None,
    into: list[Child] | None = None,
    persist: Callable[[], None] | None = None,
    room: Headroom | None = None,
    base: str = "",
    ledger: Graphban | None = None,
    host: str = "",
) -> Iterable[Child]:
    """Create a worktree per seat, spawn into it, and wait for it to register.

    **A launch failure stops the wave rather than continuing down the list.** The
    failures S2 describes are adapter-shaped — a missing binary, a version mismatch, a
    child that never registers — and they are identical for every seat. Spawning three
    more children into three more worktrees to watch them fail the same way costs three
    more salvage branches and tells nobody anything new.

    **The memory gate stops the loop the same way** (GRPH-842), and for the same reason:
    if the machine has no room for this child it has none for the next one either. It is
    checked HERE, once per seat, rather than as a cap computed before the loop — a single
    reading taken up front is stale by the third child, and the sequential launch is the
    boundary where the question is actually asked.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    # GRPH-2776. The saved host id is one per machine. Two clones on that machine
    # counted slots on their own and both cut `gb/<wave>-<host>-<n>`. The clone id
    # is part of the name from here on, including the taken-name check below.
    host = wt_mod.qualify_host(repo, host)
    # Before any slot is chosen. The rev-parse inside the cut has to see the
    # origin/main this cycle fetched, and an empty slot is "behind" only against
    # that tip — measured before the fetch, the stale slot looks current.
    base = _fetched_base(repo, base)
    try:
        behind = wt_mod.slots_strictly_behind(
            repo, wt_mod.wave_prefix(wave_name), base) if base else set()
    except wt_mod.GitError:
        behind = set()
    started: list[Child] = into if into is not None else []
    planned = len(seats)
    taken = set(occupied or ())
    slot_n = 1
    # GRPH-2234. Which names the slot search found taken, and where, for the stall line.
    local_taken: set[str] = set()
    remote_taken: set[str] = set()
    resumes = list(wt_mod.choose_resume(wt_mod.orphans(repo), items or {}))

    for index, seat in enumerate(seats):
        if room is not None:
            verdict = room.allow(len(started))
            if not verdict.allowed:
                wave.gated.append(verdict.reason)
                for skipped in seats[index:]:
                    _note_unredeemed(wave, skipped, verdict.reason)
                observe.emit(
                    "memory_gated",
                    running=len(started),
                    seats_unused=planned - index,
                    available=verdict.available,
                    fits=verdict.fits,
                    per_child=limits.child_memory,
                    detail=verdict.reason,
                )
                break
        tree: Worktree | None = None
        slot = "1"
        agent_slot = f"{wave_name}-{slot}"
        try:
            # GRPH-1031. A bounce of a pushed PR is not a salvage: choose_resume skips
            # anything whose subject is not `WIP: salvaged by gbfleet`, so the next
            # spawn used to cut a sibling from main and the builder rebuilt reviewed
            # work. Bound seats know the item; resume THAT branch, merged with the
            # wave base. Unbound seats still take salvage, then a fresh cut.
            row = (items or {}).get(seat.item) if seat.item else None
            # GRPH-2622. A conflicted backport is rebuilt on `backport/<id>` from
            # stable. Resuming the item's main branch, or cutting from the wave
            # base, opens a PR into main that the merger will not land.
            resume_base = base
            # GRPH-2904. A bounce saying "start over" takes neither the recorded branch nor
            # a salvage of it below; the fresh cut is marked so that its own work is
            # continued if this child stops short of review.
            restart = wt_mod.starts_over(row, repo)
            conflict_branch, conflict_base = conflict_backport_resume(repo, row)
            if conflict_branch and not conflict_base:
                wave.resume_misses.append(
                    f"{conflict_branch}: stable is not in this clone; not cutting from main"
                )
                raise ResumeBlocked(
                    seat.item or "", conflict_branch, "",
                    reason=f"{conflict_branch}: stable is not in this clone; "
                           "not cutting from main",
                )
            if conflict_branch:
                bounced = conflict_branch
                resume_base = conflict_base
            else:
                bounced = wt_mod.bounce_branch_of(row, repo)
                if not bounced:
                    # GRPH-1390: a committed or salvaged prior attempt is continued, never
                    # rebuilt from the base. GRPH-2735: a `--late` divert whose tip descends
                    # from that attempt is the head the salvage was published on. Resuming
                    # the attested ref drops it. A divert that does not descend is named,
                    # with both tips, and the recorded branch is what continues.
                    # GRPH-3329. A released item has no bounce, so this is the only
                    # resume. A fetch that failed is not "no prior work": falling
                    # through cuts gb/<wave>-* from the base and leaves the remote
                    # commits unreviewed. A branch that is really absent still
                    # returns no branch, and the fresh cut below is the first spawn.
                    recorded = str((row or {}).get("branch") or "").strip()
                    try:
                        choice = wt_mod.prior_resume(repo, row, base, seat.item or "")
                    except wt_mod.ResumeFailed as exc:
                        wave.resume_misses.append(str(exc))
                        observe.emit(
                            "resume_miss", detail=str(exc), branch=recorded,
                            item=seat.item or "",
                        )
                        raise ResumeBlocked(
                            seat.item or "", recorded, "", reason=str(exc),
                        )
                    bounced = choice.branch
                    if bounced and choice.why:
                        observe.emit(
                            "continue_prior_branch", branch=bounced, item=seat.item,
                            detail=choice.why,
                        )
                        # The child registers on this worktree's branch. Claim copies the
                        # agent's branch onto the item (items._try_claim), so the ledger,
                        # the PR and the next salvage name the divert. This row follows now
                        # so the rest of the wave agrees. Do not post kind=moved: that
                        # marker is a non-fast-forward push the remote refused (GRPH-2479).
                        recorded = str((row or {}).get("branch") or "").strip()
                        if row is not None and recorded and recorded != bounced:
                            row["branch"] = bounced
                    elif bounced and not choice.refused:
                        observe.emit(
                            "continue_prior_branch", branch=bounced, item=seat.item,
                        )
                    if bounced:
                        for name, tip, recorded_tip, detail in choice.refused:
                            observe.emit(
                                "continue_prior_branch", branch=bounced, item=seat.item,
                                divert=name, divert_tip=tip, recorded_tip=recorded_tip,
                                detail=detail,
                            )
                if bounced and seat.item:
                    # GRPH-2832. The recorded name is a slot name every item in the slot
                    # shares. When its commits beyond the base name only another item, it
                    # is that item's branch, not this one's prior attempt: resuming it
                    # handed the child the other item's unmerged work and the push would
                    # have moved that item's PR head. Cut a free name instead, and say so.
                    foreign = wt_mod.carried_for_others(repo, bounced, resume_base,
                                                        seat.item)
                    if foreign:
                        said = (f"{bounced}: not resumed for {seat.item}; its commits beyond "
                                f"the base name only another item "
                                f"({wt_mod.describe_commits(foreign)}); cutting a free name")
                        wave.resume_misses.append(said)
                        observe.emit("resume_foreign", branch=bounced, item=seat.item,
                                     detail=said)
                        bounced = ""
            if bounced and bounced in taken:
                # GRPH-2563. Taken by this wave: never fall through to a fresh cut. A fresh
                # branch has no PR, and the item would go to review naming it, refused to
                # every reviewer as publish-pending. The item waits for its own branch.
                holder = wt_mod.worktree_holding(repo, bounced)
                raise ResumeBlocked(
                    seat.item or "", bounced,
                    "" if holder is None else str(holder),
                    reason="" if holder is not None
                    else f"{bounced} is already being built in this wave",
                )
            if bounced:
                # The slot is the branch the divert was cut from. The divert's
                # own last segment is `late` (or a sha) for every item, so two
                # resumes in one wave shared `<wave>-late-bounce` (GRPH-2735).
                # Two ordinary branches can still share that last segment
                # (`…-1` from two clones). Both then ask for
                # `<wave>-<slot>-bounce`, and the second was resume_blocked
                # while the first was being built (GRPH-3283).
                slot = wt_mod.resume_slot(bounced) or slot
                agent_slot = f"{wave_name}-{slot}"
                holder = wt_mod.worktree_holding(repo, bounced)
                if holder is not None and _reclaim_idle_worktree(
                    repo, bounced, holder, started, unheld=_item_unheld(row),
                ):
                    observe.emit(
                        "resume_reclaimed",
                        item=seat.item or "",
                        branch=bounced,
                        worktree=str(holder),
                    )
                    holder = None
                blocking = "" if holder is None else str(holder)
                reason = "" if holder is None else f"already used by worktree at {holder}"
                if holder is not None:
                    # Still checked out, and not ours to take. Do not add a second
                    # worktree for it — git will refuse — and do not start elsewhere.
                    wave.resume_misses.append(
                        f"{bounced}: already used by worktree at {holder}"
                    )
                else:
                    try:
                        # GRPH-2610: a conflict that is only generated files is regenerated
                        # from the project's generator. No generator keeps today's hand-resolve.
                        generator, generated = _regen_config(client)
                        tree = wt_mod.resume_bounced_apart(
                            repo, workspace, wave_name, slot, bounced,
                            base=resume_base, generator=generator, generated=generated,
                        )
                        wave.resumed.append(bounced)
                        taken.add(bounced)
                        _record_resume_merge(wave, client, seat.item, tree)
                    except wt_mod.ResumeFailed as exc:
                        wave.resume_misses.append(str(exc))
                        observe.emit(
                            "resume_miss", detail=str(exc), branch=bounced,
                            item=seat.item or "",
                        )
                        blocking = blocking or _worktree_in_resume_error(str(exc))
                        reason = str(exc)
                if tree is None:
                    # GRPH-1785. The item's branch was not checked out. Do not fall
                    # through to a salvage or a fresh gb/<wave>-* cut: that is how a
                    # bounced item was built on an unrelated branch. The drain emits
                    # resume_blocked and leaves the item claimable.
                    raise ResumeBlocked(seat.item or "", bounced, blocking, reason=reason)
            if tree is None:
                # Bound seats resume only the salvage that names their item. An unbound
                # seat still walks the list, skipping branches this wave already took.
                orphan = None
                while not restart:
                    candidate = wt_mod.take_resume(resumes, seat.item)
                    if candidate is None:
                        break
                    if candidate.branch in taken:
                        if seat.item:
                            break
                        continue
                    orphan = candidate
                    break
                if orphan is not None:
                    orphan = latest_head(
                        repo, orphan,
                        (items or {}).get(seat.item or (orphan.item_keys or ("",))[0]))
                    if orphan.branch in taken:
                        orphan = None
                if orphan is not None:
                    slot = wt_mod.resume_slot(orphan.branch) or slot
                    agent_slot = f"{wave_name}-{slot}"
                    target = workspace / f"{wave_name}-{slot}-resume"
                    # GRPH-2048. An earlier resume's checkout at this path, or
                    # elsewhere, holds the branch. A clean idle one is taken back;
                    # anything else is said once, with what is in it.
                    holder = wt_mod.worktree_holding(repo, orphan.branch)
                    why = ""
                    held_here = holder is not None and _same_path(holder, target)
                    if holder is not None and not held_here:
                        if _reclaim_idle_worktree(repo, orphan.branch, holder, started):
                            observe.emit(
                                "resume_reclaimed", item=seat.item or "",
                                branch=orphan.branch, worktree=str(holder),
                            )
                        else:
                            why = f"{orphan.branch}: already used by worktree at {holder}"
                    if not why:
                        why = _free_resume_path(repo, target, orphan.branch, started)
                        if not why and held_here:
                            observe.emit(
                                "resume_reclaimed", item=seat.item or "",
                                branch=orphan.branch, worktree=str(target),
                            )
                    try:
                        if why:
                            raise wt_mod.ResumeFailed(why)
                        tree = wt_mod.resume(repo, target, orphan)
                        wave.resumed.append(orphan.branch)
                        taken.add(orphan.branch)
                    except wt_mod.ResumeFailed as exc:
                        # Do not abort. Spawn from HEAD; leave the leftover ref listed.
                        _resume_miss_once(wave, str(exc), branch=orphan.branch)
            # GRPH-2496. The taken names are read ONCE per cut, not asked about one at a time:
            # a cut that walked hundreds of taken names made a claim push and a read for each.
            # A failed read is not "nothing taken"; those names are asked one by one, as before.
            # GRPH-2498: the one read lists slot claims too, and a name it shows taken gets
            # no claim push and no release push.
            listed = (wt_mod.taken_wave_names(repo, wave_name) if tree is None
                      else wt_mod.TakenNames(frozenset()))
            while tree is None:
                slot = str(slot_n)
                slot_n += 1
                agent_slot = f"{wave_name}-{slot}"
                branch = wt_mod.branch_name(wave_name, slot, host)
                # GRPH-2778. An empty slot left at an older base is not somebody
                # else's work. Fast-forward it onto the base just fetched and
                # check that out. Reusing the slot as it stands hands the child
                # the commit the dependency was not in. A slot at the current
                # base, or one with its own commits, is not in `behind` and is
                # still skipped below.
                if (branch in behind and branch not in taken
                        and branch not in listed.names
                        and wt_mod.worktree_holding(repo, branch) is None):
                    try:
                        tree = wt_mod.fast_forward_slot(
                            repo, workspace / f"{wave_name}-{slot}", branch,
                            base or "HEAD")
                        break
                    except wt_mod.PathOccupied as exc:
                        behind.discard(branch)
                        if slot_n > SLOT_SEARCH_LIMIT:
                            raise wt_mod.WorktreeUnavailable(
                                seat.item or "", exc.path,
                                f"{seat.item or agent_slot}: no worktree; {exc.path} is "
                                f"taken and no free slot path remains",
                            ) from exc
                        continue
                    except (wt_mod.SeatPathIsTracked, wt_mod.WorkspaceUnwritable):
                        raise
                    except wt_mod.BranchExists:
                        # The remote already has this name. The ref was not moved.
                        # The skip below takes the next slot.
                        behind.discard(branch)
                    except wt_mod.GitError:
                        behind.discard(branch)
                if (branch in listed.names or branch in taken
                        or wt_mod.branch_exists(repo, branch)):
                    said = listed.heads.get(branch) or listed.claims.get(branch)
                    if said and branch not in taken:
                        wave.remote_taken.append(said)
                    taken.add(branch)
                    (remote_taken if branch in listed.names else local_taken).add(branch)
                    if slot_n > SLOT_SEARCH_LIMIT:
                        raise _slots_exhausted(wave_name, local_taken, remote_taken)
                    continue
                try:
                    tree = _tree_for(repo, workspace, wave_name, slot, base=base,
                                     listed=listed, host=host)
                except wt_mod.PathOccupied as exc:
                    # The branch name is free; the directory is not. A dirty
                    # checkout, or a path that is not ours, stays put. The next
                    # slot is another path.
                    if slot_n > SLOT_SEARCH_LIMIT:
                        raise wt_mod.WorktreeUnavailable(
                            seat.item or "", exc.path,
                            f"{seat.item or agent_slot}: no worktree; {exc.path} is "
                            f"taken and no free slot path remains",
                        ) from exc
                    continue
                except wt_mod.BranchExists as exc:
                    taken.add(branch)
                    if isinstance(exc, wt_mod.RemoteBranchTaken):
                        wave.remote_taken.append(str(exc))
                        remote_taken.add(branch)
                    else:
                        local_taken.add(branch)
                    # The pre-check above caps a local collision at 1000. A remote
                    # that already has the name raises here instead, and an uncapped
                    # continue would spin for as long as every name is taken.
                    if slot_n > SLOT_SEARCH_LIMIT:
                        raise _slots_exhausted(wave_name, local_taken, remote_taken)
                    continue
                break
            if restart and tree.branch not in wave.resumed:
                wt_mod.mark_restarted(repo, tree.branch, row)
            def remember(child: Child) -> None:
                started.append(child)
                wave.spawned.append(child)
                if room is not None:
                    room.spawned()
                if persist is not None:
                    persist()
                # Asked for, and the adapter had no flag for it. Said here, once, per
                # child — the alternative is an operator reading a quiet log and
                # concluding the child is fine when nothing was ever going to be written.
                if debug and child.debug_path is None:
                    note = f"{child.adapter}: no debug flag; output sampling only"
                    if note not in wave.debug_gaps:
                        wave.debug_gaps.append(note)
                    observe.debug_gap(child.adapter, "vendor CLI has no debug flag")

            # Outside the worktree, so a vendor writing megabytes of debug output cannot
            # dirty the tree, trip salvage, or end up in a WIP commit.
            debug_file = (
                _logs(workspace, f"{wave_name}-{slot}") / "debug.log" if debug else None
            )
            # BEFORE the child starts, so the base is on the record before anything it does
            # can attest against it (GRPH-970).
            _record_cut_from(wave, client, seat.item, tree.branch, tree.base, repo=tree.repo)
            refused = _report_event(wave, ledger, seat, "spawn_start")
            if refused:
                raise NotAdmitted(
                    f"entitlement {', '.join(seat.entitlements)} not admitted: {refused[0]}",
                    said=refused[0])
            try:
                start_one(
                    tree, seat, launch_factory, client, limits, wave.partition,
                    workspace=workspace, wave_name=wave_name, slot=slot,
                    on_spawned=remember, debug_file=debug_file,
                )
            except VendorLimit as limit:
                _report_event(wave, ledger, seat, "limit_hit", limit.said or str(limit))
                raise
            except LaunchFailed as failed:
                _report_event(wave, ledger, seat, "spawn_failed",
                              f"{type(failed).__name__}: {failed}")
                raise
            except (ToolFailed, ServerUnreachable, NotPermitted):
                # GRPH-1753. A roster read that answered with an error is the wave's
                # stop (`server-error`, one FAILED line), not this seat's spawn failure.
                # Wrapping it as LaunchFailed recorded a second line and let the wave
                # continue into the same read.
                raise
            except Exception as exc:
                # GRPH-1753. seat.write raises UnrenderableSeat, and a full disk or a
                # missing binary can raise before spawn() wraps it as LaunchFailed.
                # Those killed `until` with the delegation still open. Name the class,
                # then fall into the handler below so the empty worktree is reaped.
                text = f"{type(exc).__name__}: {exc}"
                _report_event(wave, ledger, seat, "spawn_failed", text)
                raise LaunchFailed(text) from exc
            _report_event(wave, ledger, seat, "registered")
            if started:
                wave.adapters.registered(started[-1].adapter)
        except ResumeBlocked as blocked:
            wave.resume_blocked.append({
                "item": blocked.item,
                "branch": blocked.branch,
                "worktree": blocked.worktree,
                "reason": blocked.reason,
            })
            _note_unredeemed(wave, seat, str(blocked))
            continue
        except (LaunchFailed, wt_mod.GitError, wt_mod.BranchExists, SetupFailed) as exc:
            wave.failures.append(f"{agent_slot}: {exc}")
            if isinstance(exc, wt_mod.SlotsExhausted):
                wave.slots_exhausted = {
                    "wave": wave_name, "local": exc.local, "remote": exc.remote,
                    "detail": str(exc),
                }
            if isinstance(exc, NeverRegistered):
                _count_unregistered(wave, exc)
            elif isinstance(exc, ModelLimited):
                # GRPH-2665. Not `_count_unregistered`: that keys `dead` on the adapter,
                # and a Fable limit would then stop Opus. The hold is this model only.
                _note_model_limited(wave, exc)
            vendor_limit = isinstance(exc, (VendorLimit, ModelLimited))
            if tree is not None and tree.path.exists() and not any(
                c.worktree == tree.path for c in started
            ):
                # Nothing ever ran in it, so there is nothing to salvage — but reap it
                # rather than unlinking, so the one code path that removes worktrees
                # stays the one that knows about seat files.
                wave.reaped.append(wt_mod.reap(tree, keep_pids=_live_keep_pids(wave, started)))
            # The one that failed AND every one after it. Counting only the failure
            # leaves the caller to work the rest out from len(spawned), which is the
            # inference this field exists to remove — and a short list reads as
            # "nothing went wrong". The seats after this one never launched; saying
            # so with this seat's stderr would read as each of them having crashed.
            first = str(exc).splitlines()[0][:240]
            for offset, skipped in enumerate(seats[index:]):
                why = first if offset == 0 else (
                    f"wave stopped after {seat.code} failed to launch"
                )
                _note_unredeemed(wave, skipped, why)
            if vendor_limit:
                # GRPH-829. Not this slot's problem: the account is out of quota, so the next
                # child would fail identically in under a second and the one after that too.
                # Re-raised AFTER the cleanup above so the worktree is still reaped and the
                # failure still recorded — the caller decides what a wave does about it, and
                # a supervisor that quietly kept spawning would burn its whole child budget
                # on a wall it has already hit.
                # GRPH-2665. A model limit takes the same door: re-raised so `_spawn_one`
                # does not turn it into a ConfigError and cool the item toward spawn_failed.
                # The caller holds that model and keeps spawning the adapter's other tiers.
                raise exc
            break

    return started


def _slots_exhausted(wave_name: str, local: set[str], remote: set[str]) -> wt_mod.SlotsExhausted:
    """The slot search reached the cap (GRPH-2234), with where the names went."""
    return wt_mod.SlotsExhausted(
        f"no free gb/{wave_name}-* slot under 1000 "
        f"(local {len(local)}, remote {len(remote)})",
        local=len(local), remote=len(remote),
    )


def _count_unregistered(wave: Wave, exc: NeverRegistered) -> None:
    """One child of `exc.adapter` never registered; the third in a row marks it dead (GRPH-2118)."""
    dead = wave.adapters.unregistered(exc.adapter, exc.said)
    if dead:
        observe.emit("adapter_dead", adapter=exc.adapter, detail=dead,
                     streak=wave.adapters.streak.get(exc.adapter, 0))


def _note_model_limited(wave: Wave, exc: ModelLimited) -> None:
    """One child hit a model's usage limit. The third holds that model, not the adapter."""
    hold = wave.adapters.note_model_limit(
        exc.adapter, exc.model, display=exc.model, reset_text=exc.reset_text,
        reset_at=exc.reset_at, said=exc.said,
    )
    if hold is None:
        return
    observe.emit(
        "model_limited", adapter=exc.adapter, model=exc.model,
        detail=outcome_mod.hold_sentence(hold),
        streak=wave.adapters.model_streak.get((exc.adapter, (exc.model or "").casefold()), 0),
    )


def _instruction_file(tree: Worktree, seat: Seat, wave_name: str,
                      subagents: int | None = None) -> Path:
    """The child's marching orders, on disk rather than on the command line.

    The instruction carries the enrolment code, and argv is visible to every process on
    the machine via `ps`. D-k is clear that none of this is a security boundary, but
    putting a live credential somewhere every other user can read it is a different
    thing from declining to sandbox.
    """
    path = tree.path / ".gbfleet-instruction"
    path.write_text(instruction_for(seat, tree.path, tree.branch,
                                         behind_ref=tree.behind_ref,
                                         conflicts=tree.behind_conflicts,
                                         subagents=subagents),
                    encoding="utf-8")
    # This file carries the enrolment CODE, so it is the more sensitive of the two and
    # was protected by the same call that does nothing on Windows.
    if not restrict_to_owner(path):
        observe.emit(
            "credential_unrestricted",
            path=str(path),
            what="enrolment code",
            detail=(
                "could not restrict the instruction file to this user; it carries a "
                "live enrolment code and may be readable by others on this host"
            ),
        )
    return path


def _logs(workspace: Path, slot: str) -> Path:
    return workspace / "logs" / slot


#: Earlier children's logs kept per slot by `_rotate_logs` (GRPH-2787).
EARLIER_LOGS_KEPT = 5


def _rotate_logs(log_dir: Path, keep: int = EARLIER_LOGS_KEPT) -> None:
    """Move the slot's previous `stdout.log`/`stderr.log` into `earlier/` before a new child.

    GRPH-2787. A slot's log directory is reused by every child spawned on it, and `spawn`
    opens its files for writing, so the previous child's stdout was gone the moment the next
    one started. A trace of an `exited 1` grok child then read the NEXT child's result
    record and its claim of moving the item to review, and the exit-1 run's own output
    could not be shown at all. The pair is renamed with the stdout file's mtime (when the
    previous child last wrote, i.e. its exit), and only the newest `keep` pairs are kept,
    so a long drain does not grow the directory without bound. Never fatal: a rotation
    that fails leaves the files to be overwritten, as before.
    """
    try:
        stdout = log_dir / "stdout.log"
        if not stdout.exists():
            return
        earlier = log_dir / "earlier"
        earlier.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(stdout.stat().st_mtime, timezone.utc).strftime(
            "%Y%m%dT%H%M%S.%fZ")
        for name in ("stdout.log", "stderr.log"):
            src = log_dir / name
            if src.exists():
                src.replace(earlier / f"{stamp}.{name}")
        stamps = sorted(p.name[:-len(".stdout.log")] for p in earlier.glob("*.stdout.log"))
        for old in stamps[:-keep] if keep > 0 else stamps:
            for name in ("stdout.log", "stderr.log"):
                (earlier / f"{old}.{name}").unlink(missing_ok=True)
    except OSError:
        return


# Same key grammar and the same person/decision words as items.record_blocker_dependencies
# (GRPH-1530). The server clears a blocker when the named item reaches done; this pass
# clears one whose items were already done, which that transition will not see again.
# `done` is sign-off. Under `--merge` the PR is still open then, so a named item is
# not enough until its work is on the base (GRPH-2572).
_BLOCKER_KEY = re.compile(
    r"(?<![\w/.-])([A-Za-z][A-Za-z0-9]{1,3}-[RrPpAaLl]?\d+)(?![\w/.-])"
)
#: The keys above that name a request, a PRD, an agent or a line. The letter is the server's
#: (`tagging.KIND_LETTER`), and an item's key has none, so `get_item_details` can only answer
#: `not_found` for these. `PRD-10` is not one: `PRD` is also a legal project tag.
_NOT_AN_ITEM_KEY = re.compile(r"-[RPAL]\d+\Z", re.IGNORECASE)
_PERSON_OR_DECISION = re.compile(r"\b(?:person|human|owner|decision)\b", re.IGNORECASE)
_BLOCKING_FIX_SUFFIX = ": blocking fix filed on this item"
_WAIT_TAGS = frozenset({
    "wait:merge", "wait:decision", "wait:secret", "wait:access", "wait:deploy",
})
_STALE_BLOCKER_STATUSES = ("blocked", "next")


def blocker_item_keys(text: str) -> list[str]:
    """Item-key tokens in a blocker, in order, without duplicates."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _BLOCKER_KEY.finditer(text or ""):
        key = match.group(1)
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


#: Prefix of the blocker `_block` and `_leave_done` write when a done item's merge did not
#: land (GRPH-1965). The server refuses a blocker that names nothing it waits on
#: (GRPH-1960, `build.blocker_names_what_it_waits_on`); the merge reason alone names no item,
#: person or hold. Nothing lifts this block on its own, so it names the person it waits on.
MERGE_BLOCKER_PREFIX = "needs a person: merge did not land"


def _outside_item(row: object) -> bool:
    """GRPH-3050 (`until_review.outside_item`), imported late: until_review imports this
    module."""
    from .until_review import outside_item
    return outside_item(row)


def merge_blocker(reason: str) -> str:
    """The blocker text for a done item whose merge did not land (GRPH-1965)."""
    reason = (reason or "").strip()
    return f"{MERGE_BLOCKER_PREFIX} — {reason}" if reason else MERGE_BLOCKER_PREFIX


#: Same sentence `deps.HOLD_MARK` writes. Not imported: this module must not take
#: a dependency on `deps` (the hold writer imports the supervisor). A dependency
#: hold names the finished-but-unmerged item, so clearing it and the next cycle
#: writing it back is the rewrite loop GRPH-1645 measured. A hold that names a
#: linked project's item is the one exception, and only once that work has landed
#: (GRPH-2579): the other project's commit is never in this repo's base, so the
#: git re-check cannot lift it.
_DEPENDENCY_HOLD = "[gbfleet dependency hold]"

#: The blocker a drain writes while an item waits on a linked project's unlanded
#: work (GRPH-2579). Distinct from a dependency hold: that one is a same-repo git
#: check, and a cross-project commit will never appear in this repo's base.
CROSS_PROJECT_WAIT = "[gbfleet cross-project wait]"

#: Typed waits on a person. `wait:merge` is a merge, not a person, and is not here.
_PERSON_WAIT_TAGS = frozenset({
    "wait:decision", "wait:secret", "wait:access", "wait:deploy",
})


def _prd_arg_refused(exc: BaseException) -> bool:
    """An old server that has not heard of `search_items.prd_id` (GRPH-1645)."""
    text = f"{exc} {getattr(exc, 'hint', '')}".lower()
    return "prd_id" in text or "does not take" in text


def _scope_arg_refused(exc: BaseException) -> bool:
    """An old server that has not heard of a scoped `search_items` argument."""
    text = f"{exc} {getattr(exc, 'hint', '')}".lower()
    return (_prd_arg_refused(exc) or "line_id" in text or "scopes" in text)


def _filter_refused(exc: BaseException, name: str) -> bool:
    """An old server that has not heard of the `search_items` filter `name` (GRPH-3228)."""
    text = f"{exc} {getattr(exc, 'hint', '')}".lower()
    return name in text or "does not take" in text


def blocker_left_alone(text: str, tags: list | None) -> bool:
    """A person, a decision, a typed wait, a blocking-fix filing, or a fleet hold.

    A dependency hold is left alone even when every item it names is `done`: done
    is not merged, and clearing the hold lets the next cycle write the same text
    back (GRPH-1645). `clear_stale_blockers` makes one exception: a hold whose
    named item sits in a project this one live-links to, once that work has landed
    (GRPH-2579). A cross-project wait mark is left alone here; the brief sync
    clears it when the server says the wait is over.
    """
    if _DEPENDENCY_HOLD in (text or "") or CROSS_PROJECT_WAIT in (text or ""):
        return True
    if _PERSON_OR_DECISION.search(text or ""):
        return True
    if (text or "").endswith(_BLOCKING_FIX_SUFFIX):
        return True
    return any(str(tag).lower() in _WAIT_TAGS for tag in (tags or []))


def _in_prd(row: dict, prd: str | None) -> bool:
    """Keep a row the server did not label, and drop one that names another PRD.

    A page with no `prd_id` is an old full-row shape, not evidence the item is
    outside the wave. A row that names a different PRD is the server ignoring
    the filter.
    """
    if not prd:
        return True
    named = row.get("prd_id")
    return named is None or str(named) == prd


def _search_status(client: Graphban, status: str, *, prd: str | None = None) -> list[dict]:
    """Every full row in `status`. A short page is not the whole board.

    `prd` scopes the read (GRPH-1645). An old server that refuses the argument is
    re-read without it and filtered here, so a drain keeps working during the
    upgrade. The retry is one project-wide read, not one per item.
    """
    try:
        return _search_status_pages(client, status, prd=prd)
    except ToolFailed as exc:
        if prd and _prd_arg_refused(exc):
            rows = _search_status_pages(client, status, prd=None)
            return [row for row in rows if _in_prd(row, prd)]
        raise


def _search_status_pages(client: Graphban, status: str, *,
                         prd: str | None) -> list[dict]:
    rows: list[dict] = []
    offset = 0
    limit = 200
    while offset <= 5000:
        args: dict = {"status": status, "fields": "full", "limit": limit, "offset": offset}
        if prd:
            args["prd_id"] = prd
        got = client.call("search_items", **args)
        page = got.get("results") if isinstance(got, dict) else None
        if not isinstance(page, list):
            raise ToolFailed(
                "search_items", "error", f"{status} listing carried no results list")
        rows.extend(row for row in page if isinstance(row, dict))
        if not (isinstance(got, dict) and got.get("has_more")):
            break
        offset += limit
    return rows


# The two markers until_merge._is_pr_url reads: the forges a drain can merge on.
# Spelled here because until_merge imports this module.
_PR_URL_MARKERS = ("/pull/", "/merge_requests/")


def _pull_url(value) -> str:
    """A pull/merge-request URL inside `value`, or "". A string or a `{url}` dict."""
    if isinstance(value, dict):
        value = value.get("url")
    text = str(value or "")
    if any(marker in text.lower() for marker in _PR_URL_MARKERS):
        return text.strip()
    return ""


def _owner_closed_on_base(item: dict) -> bool:
    """An `owner.close` attestation with a passed `on_base` predicate (GRPH-1908).

    The owner is saying the work is already on the base, including a merge this
    drain did not record. A Verified close writes `walk_verified` and is not this.
    """
    for entry in item.get("evidence") or []:
        if not isinstance(entry, dict) or entry.get("kind") != "attestation":
            continue
        if str(entry.get("adapter") or "") != "owner.close":
            continue
        for pred in entry.get("predicates") or []:
            if (isinstance(pred, dict) and pred.get("name") == "on_base"
                    and pred.get("passed") is True):
                return True
    return False


def _names_open_pr(item: dict) -> bool:
    """A PR is recorded on the item. The caller already counted a landed merge."""
    if _pull_url(item.get("pr")) or _pull_url(item.get("github_url")):
        return True
    for entry in item.get("evidence") or []:
        if isinstance(entry, dict) and entry.get("kind") == "url" and _pull_url(entry.get("url")):
            return True
    return False


def _dependency_landed(item: dict) -> bool:
    """Whether a done item's work is on the base (GRPH-2572).

    Ledger `done` is the sign-off. A `--merge` drain writes it while the PR is
    still open, and clearing a blocker then cuts the dependent from a base that
    does not contain the work. Landed means a merge receipt, an owner close that
    records `on_base`, or no PR at all — a resolution, or a merge that never
    recorded a PR. An open PR with neither receipt stays put.
    """
    if propose_mod.merge_receipt(item) or _owner_closed_on_base(item):
        return True
    return not _names_open_pr(item)


def _names_no_item(client: Graphban, key: str) -> bool:
    """`key` is known not to be an item without asking: by its form, or because the server
    said `not_found` within `item_cache.ABSENT_S` (GRPH-3205). False means ask."""
    if _NOT_AN_ITEM_KEY.search(key):
        return True
    held = getattr(client, "item_cache", None)
    return (isinstance(held, item_cache.ItemCache)
            and held.absent(str(getattr(client, "project_id", "") or ""), key))


def _named_item(client: Graphban, key: str, cache: dict[str, dict | None],
                heard: set[str] | None = None) -> dict | None:
    """The item a blocker names, read once a sweep. `heard` collects the keys the server
    answered in this sweep; the others were answered from what this process held."""
    if key in cache:
        return cache[key]
    try:
        got, asked = item_heard(client, key)
        if asked and heard is not None:
            heard.add(key)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        held = getattr(client, "item_cache", None)
        if (isinstance(exc, ToolFailed) and exc.code == "not_found"
                and isinstance(held, item_cache.ItemCache)):
            held.note_absent(str(getattr(client, "project_id", "") or ""), key)
        cache[key] = None
        return None
    cache[key] = got if isinstance(got, dict) else None
    return cache[key]


def _named_still_landed(client: Graphban, keys: list[str],
                        cache: dict[str, dict | None], heard: set[str]) -> bool:
    """Whether every item in `keys` is done and on the base as the server says in this sweep.

    GRPH-3202. `_named_item` may be answered from an earlier pass: a done item nothing links
    to keeps its answer for `item_cache.DONE_TRUST_S`, and somebody else can reopen it in
    that time. The sweep reads the held answer every pass. When a blocker is about to be
    cleared, each named item whose answer was a held one is asked of the server, once. One
    the server answered in this sweep (`heard`) is not asked twice. An item that could not
    be read is not landed."""
    for key in keys:
        if key in heard:
            continue
        try:
            now = item_now(client, key)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            cache[key] = None
            return False
        heard.add(key)
        cache[key] = now if isinstance(now, dict) else None
        if (cache[key] is None or str(now.get("status") or "") != "done"
                or not _dependency_landed(now)):
            return False
    return True


def removed_link_status(row) -> str | None:
    """The drain sentence for one link row, or None when this row does not say gone.

    A row with no `filing` key was not looked at. `open` and an empty filing
    are a live or unreported link, not a removed one. Only a filing that says
    the link is gone becomes the drain phrase.
    """
    if not isinstance(row, dict) or "filing" not in row:
        return None
    filing = row.get("filing")
    if not isinstance(filing, str) or not filing or filing == "open":
        return None
    if "is gone" in filing:
        return "the link is gone"
    return None


def _live_out_links(client: Graphban) -> set[tuple[str, str]] | None:
    """`(from_project_id, to_project_id)` of live outbound links, or None if unread.

    None is not an empty set. An empty set means the list was read and no live
    outbound link was on it. A missing `filing`, a gone sentence, or an inbound
    row is not a link this project waits through.
    """
    allowed = getattr(client, "allowed", ())
    if "list_project_links" not in allowed:
        return None
    try:
        got = client.call("list_project_links")
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None
    rows = got.get("results") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        return None
    live: set[tuple[str, str]] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("direction") == "in":
            continue
        if row.get("filing") != "open":
            continue
        frm = str(row.get("from_project_id") or "")
        to = str(row.get("to_project_id") or "")
        if frm and to:
            live.add((frm, to))
    return live


def _hold_reaches_linked(row: dict, named: list[dict | None],
                         live: set[tuple[str, str]] | None) -> bool:
    """True when a landed dependency hold names a live-linked other project.

    Unread links, a missing project id, or a same-project name are not this.
    A same-project hold stays for the git re-check (GRPH-1645).
    """
    if not live:
        return False
    home = str(row.get("project_id") or "")
    if not home:
        return False
    for dep in named:
        if not isinstance(dep, dict):
            continue
        dep_project = str(dep.get("project_id") or "")
        if dep_project and dep_project != home and (home, dep_project) in live:
            return True
    return False


def _parked_on_person(row: dict) -> bool:
    tags = {str(tag).lower() for tag in row.get("tags") or []}
    if tags & _PERSON_WAIT_TAGS:
        return True
    return bool(_PERSON_OR_DECISION.search(str(row.get("blocker") or "")))


#: The server's refusal of a task with no type on its way to `next` (GRPH-3485): the words of
#: `backend/app/services/items.py::missing_kind_message`. `backend/tests/test_item_kind.py`
#: runs this pass against the server, so a reworded refusal fails there.
NEEDS_A_TYPE = "needs a type before it moves to next"


def _clear_blocker(client: Graphban, fields: dict) -> None:
    """Send one blocker-clearing `update_item`.

    A blocked task that leaves for `next` needs a type, and the server refuses a new one that
    has none (GRPH-3485). This pass cannot name a type and must not stop on that task every
    time it runs: the same write is sent again with `backlog`, so the stale blocker still
    clears and the type is left for a person. Any other refusal is raised as before.
    """
    try:
        client.call("update_item", **fields)
    except ToolFailed as exc:
        if fields.get("status") != "next" or NEEDS_A_TYPE not in str(exc):
            raise
        client.call("update_item", **{**fields, "status": "backlog"})


def clear_stale_blockers(client: Graphban, *, prd: str | None = None) -> list[str]:
    """Clear blockers whose named items are done and on the base. Report is the caller's.

    A planner drain holds `update_item`. A supervisor allowlist does not, and
    this returns without reading: a client that cannot write must not look like
    it checked. A blocker that names a person, a decision, or a dependency hold
    is left alone. `prd` keeps the read inside the wave (GRPH-1645).

    `done` is not enough when the named item still has an open PR (GRPH-2572).
    The blocker stays until a merge receipt or an owner-close `on_base` says the
    work is on the base. A done item with no PR still clears, as before.

    A dependency hold stays too, with one exception (GRPH-2579): every named
    item is done and landed, and at least one is in a project this one
    live-links to. A gone link is not that link. A same-project hold is not
    that hold. Links that were not read are not a reason to clear.

    A name that is not an item (a PRD, an agent, a key nobody filed) is
    unresolved, so its blocker stays, and it is not looked up again each pass
    (GRPH-3205).
    """
    allowed = getattr(client, "allowed", ())
    if "update_item" not in allowed or "search_items" not in allowed:
        return []
    if "get_item_details" not in allowed:
        return []
    cleared: list[str] = []
    seen: set[str] = set()
    named_items: dict[str, dict | None] = {}
    #: Named items the server answered in this sweep, not this process's held answer.
    heard: set[str] = set()
    live_links: set[tuple[str, str]] | None = None
    links_asked = False
    for status in _STALE_BLOCKER_STATUSES:
        for row in _search_status(client, status, prd=prd):
            item_id = str(row.get("id") or "")
            if not item_id or item_id in seen or "blocker" not in row:
                continue
            seen.add(item_id)
            text = str(row.get("blocker") or "").strip()
            if not text:
                continue
            is_hold = _DEPENDENCY_HOLD in text
            if is_hold:
                if (_PERSON_OR_DECISION.search(text)
                        or text.endswith(_BLOCKING_FIX_SUFFIX)
                        or any(str(tag).lower() in _WAIT_TAGS
                               for tag in (row.get("tags") or []))):
                    continue
            elif blocker_left_alone(text, row.get("tags")):
                continue
            if not _in_prd(row, prd):
                continue
            keys = blocker_item_keys(text)
            if not keys:
                continue
            # One name that is no item keeps the blocker, whatever the others say, so none
            # of them is read. These lookups were 16% of a box's API calls (GRPH-3205).
            if any(_names_no_item(client, key) for key in keys):
                continue
            named = [_named_item(client, key, named_items, heard) for key in keys]
            # An open PR is not on the base. Clearing on `done` alone is how a
            # dependent was rebuilt from a commit that lacked the work (GRPH-2572).
            if any(
                dep is None
                or str(dep.get("status") or "") != "done"
                or not _dependency_landed(dep)
                for dep in named
            ):
                continue
            if is_hold:
                if not links_asked:
                    links_asked = True
                    live_links = _live_out_links(client)
                if not _hold_reaches_linked(row, named, live_links):
                    continue
            # GRPH-3202. What `named` said may be held from an earlier pass. The blocker is
            # cleared on what the server says about those items now.
            if not _named_still_landed(client, keys, named_items, heard):
                continue
            fields: dict = {
                "id": item_id,
                "blocker": "",
                "evidence": [{
                    "kind": "note",
                    "detail": (
                        f"blocker cleared: {', '.join(keys)} landed"
                        if is_hold else f"blocker cleared: {', '.join(keys)} done"
                    ),
                }],
            }
            if str(row.get("status") or status) == "blocked":
                fields["status"] = "next"
            if listed_row_moved(client, row):
                # GRPH-3202. The blocker read above is the pass's shared listing; a person
                # may have replaced it since. It is cleared only while it is still that one.
                continue
            _clear_blocker(client, fields)
            cleared.append(item_id)
            observe.emit(
                "blocker_cleared", item=item_id,
                detail=f"{item_id}: blocker cleared, {', '.join(keys)} done",
            )
    return cleared


def cross_project_wait_text(keys: list[str]) -> str:
    """The blocker sentence that names the other project's items."""
    return f"waiting on {', '.join(keys)} {CROSS_PROJECT_WAIT}"


def _wait_mark_writable(text: str) -> bool:
    """An empty blocker, this mark, or a dependency hold. Not a person's words."""
    current = (text or "").strip()
    if not current or CROSS_PROJECT_WAIT in current:
        return True
    if _DEPENDENCY_HOLD in current and not _PERSON_OR_DECISION.search(current):
        return True
    return False


_WAIT_STATUSES = ("next", "backlog", "blocked", "in_progress")


def _scope_entry(scope) -> tuple[str, str] | None:
    """`(kind, key)` for a drain scope, a `scheduler.Scope`, or `{kind, scope}`."""
    if isinstance(scope, dict):
        kind = scope.get("kind")
        key = scope.get("scope") or scope.get("key")
    else:
        kind = getattr(scope, "kind", None)
        key = getattr(scope, "key", None)
    if kind in ("prd", "line") and str(key or "").strip():
        return str(kind), str(key).strip()
    return None


def _scope_payload(scopes) -> list[dict]:
    payload = []
    for scope in scopes or []:
        got = _scope_entry(scope)
        if got is not None:
            payload.append({"kind": got[0], "scope": got[1]})
    return payload


def _row_in_wait_scope(row: dict, *, line: str | None, scopes) -> bool:
    """True when `row` is inside the line or the drain scopes this pass asked for.

    A row the server labeled as another line or PRD is the server ignoring the
    filter. A row with neither label is not in the scope: an unlabeled full row
    is an item on no line and no PRD, which a scoped pass does not read.
    """
    if scopes is not None:
        prds: set[str] = set()
        lines: set[str] = set()
        for scope in scopes:
            got = _scope_entry(scope)
            if got is None:
                continue
            (prds if got[0] == "prd" else lines).add(got[1])
        if row.get("prd_id") and str(row.get("prd_id")) in prds:
            return True
        if row.get("line_id") and str(row.get("line_id")) in lines:
            return True
        return False
    if line:
        return str(row.get("line_id") or "") == str(line)
    return True


def _search_wait_batch(client: Graphban, *, line: str | None, scopes) -> list[dict]:
    """One search of the open items in this line or these drain scopes.

    The row carries `cross_project_waits` when the server says (GRPH-2614).
    That is the light read: one context on the server, not a brief per item.
    An empty scope list is no search. The project is not the default.
    """
    payload = _scope_payload(scopes) if scopes is not None else None
    if scopes is not None and not payload:
        return []
    rows: list[dict] = []
    offset = 0
    limit = 5000
    while offset <= 5000:
        args: dict = {
            "fields": "full", "limit": limit, "offset": offset,
            "cross_project_waits": True,
        }
        if payload is not None:
            args["scopes"] = payload
        elif line:
            args["line_id"] = line
        got = client.call("search_items", **args)
        page = got.get("results") if isinstance(got, dict) else None
        if not isinstance(page, list):
            raise ToolFailed(
                "search_items", "error", "wait listing carried no results list")
        rows.extend(row for row in page if isinstance(row, dict))
        if not (isinstance(got, dict) and got.get("has_more")):
            break
        offset += limit
    return rows


def _absorb_wait(client: Graphban, row: dict, status: str, item_id: str, *,
                 sentences: list[str], other: list[str], writes: list[dict],
                 brief: bool) -> bool:
    """Fold one open row into the wait pass. False means the server did not say.

    False drops every write queued so far. A row that already carries
    `cross_project_waits` is the light read. The brief is `get_item_details`,
    and a scoped pass does not open one: that call is the stall (GRPH-2614).
    """
    if status == "in_progress":
        other.append(item_id)
        return True
    details: dict | None = None
    if "cross_project_waits" in row:
        waits = row.get("cross_project_waits")
    elif not brief:
        return False
    else:
        try:
            details = client.call(
                "get_item_details", id=item_id, include_brief=True) or {}
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return False
        if not isinstance(details, dict):
            return False
        got = details.get("brief")
        if not isinstance(got, dict) or "cross_project_waits" not in got:
            return False
        waits = got.get("cross_project_waits")
    if not isinstance(waits, list):
        return False
    keys = [str(key) for key in waits if str(key).strip()]
    if "blocker" in row:
        blocker = str(row.get("blocker") or "")
    else:
        blocker = str((details or {}).get("blocker") or "")
    if keys:
        sentences.append(f"{item_id} waiting on {', '.join(keys)}")
        text = cross_project_wait_text(keys)
        if _wait_mark_writable(blocker) and blocker.strip() != text:
            fields: dict = {
                "id": item_id,
                "blocker": text,
                "evidence": [{
                    "kind": "note",
                    "detail": f"waiting on {', '.join(keys)} in a linked project",
                }],
            }
            writes.append(fields)
        elif not _parked_on_person(row) and not _wait_mark_writable(blocker):
            # Someone else's blocker already keeps it out of the drain.
            # It is still open work that is not only this wait.
            other.append(item_id)
    elif CROSS_PROJECT_WAIT in blocker:
        fields = {
            "id": item_id,
            "blocker": "",
            "evidence": [{
                "kind": "note",
                "detail": f"cross-project wait cleared on {item_id}",
            }],
        }
        if str(row.get("status") or status) == "blocked":
            fields["status"] = "next"
        writes.append(fields)
    elif not _parked_on_person(row) and str(row.get("status") or status) != "done":
        other.append(item_id)
    return True


def _finish_waits(client: Graphban, sentences: list[str], other: list[str],
                  writes: list[dict]) -> tuple[list[str], list[str]]:
    for fields in writes:
        _clear_blocker(client, fields)
    return sentences, other


def _sync_scoped_waits(client: Graphban, *, line: str | None, scopes,
                      ) -> tuple[list[str], list[str]] | None:
    """The line or drain pass: one batched read, no brief per item."""
    try:
        found = _search_wait_batch(client, line=line, scopes=scopes)
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return None
    sentences: list[str] = []
    other: list[str] = []
    writes: list[dict] = []
    seen: set[str] = set()
    grouped: dict[str, list[dict]] = {status: [] for status in _WAIT_STATUSES}
    for row in found:
        if not isinstance(row, dict) or not _row_in_wait_scope(row, line=line, scopes=scopes):
            continue
        status = str(row.get("status") or "")
        if status in grouped:
            grouped[status].append(row)
    for status in _WAIT_STATUSES:
        for row in grouped[status]:
            item_id = str(row.get("id") or "")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            if not _absorb_wait(client, row, status, item_id, sentences=sentences,
                                other=other, writes=writes, brief=False):
                return None
    return _finish_waits(client, sentences, other, writes)


def sync_cross_project_waits(
    client: Graphban, *, prd: str | None = None, line: str | None = None,
    scopes=None,
) -> tuple[list[str], list[str]] | None:
    """Write or clear the cross-project wait mark from each item's wait field.

    Returns `(sentences, other_open_ids)`, or None when the field was not
    read. None is not an empty wait list: a row with no `cross_project_waits`
    field is a server that does not say, and that must not clear a mark or
    report the drain as waiting. A person's blocker is left in place; the
    sentence is still returned so the drain can name the wait.

    `other_open_ids` are next, backlog, blocked, and in-progress items that are
    not this wait and not parked on a person. Empty means the open build work
    this pass saw is the wait, or there was none.

    `line` reads that line only. `scopes` reads a drain record's PRDs and lines
    only; an empty list reads nothing, which is not the project. Neither opens
    `get_item_details`. A `prd` with neither is the brief pass this function
    had before those runs existed (GRPH-2614).
    """
    allowed = getattr(client, "allowed", ())
    if "update_item" not in allowed or "search_items" not in allowed:
        return None
    if scopes is not None or line:
        return _sync_scoped_waits(client, line=None if scopes is not None else line,
                                  scopes=scopes)
    if "get_item_details" not in allowed:
        return None
    sentences: list[str] = []
    other: list[str] = []
    writes: list[dict] = []
    seen: set[str] = set()
    for status in _WAIT_STATUSES:
        try:
            rows = _search_status(client, status, prd=prd)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("id") or "")
            if not item_id or item_id in seen or not _in_prd(row, prd):
                continue
            seen.add(item_id)
            if not _absorb_wait(client, row, status, item_id, sentences=sentences,
                                other=other, writes=writes, brief=True):
                return None
    return _finish_waits(client, sentences, other, writes)


def watch_tick(
    wave: Wave,
    children: list[Child],
    limits: Limits,
    client: Graphban,
    *,
    debug: bool = False,
    persist: Callable[[], None] | None = None,
    base_branch: str = "",
    scope_prd: str | None = None,
    repo: Path | None = None,
) -> None:
    """One pass of the watch loop: keep the lease, then wall-clock, output, disowned.

    Shared by `up`'s `_wait_out` and `gbfleet mcp` (P30 D6). Silence is a report, not
    a kill — a long `run_tests` is legitimate quiet. The kill conditions stay the
    PRD-22 four (wall-clock, never-registered, seat-gone, lease-lapsed), plus the
    planner's `stop`.

    The keep-alive is first, before `_roster` (GRPH-1116, which is the fix GRPH-1069
    asked for). `fleet_status` requeues an agent whose presence has lapsed, and a
    child blocked in one tool call does not heartbeat itself. Posting `kind=lease`
    while the pid is alive keeps that requeue from firing across a call longer than
    the presence TTL, and it does not write a `released` attempt. Once the process
    has exited, nothing here posts, and the server clock requeues within one TTL.
    """
    keep_leases(wave, children, client)
    piece_report.keep(wave, children, client)
    roster = _roster(client, wave.partition)
    note_requeued_offline(wave, roster)
    _remember_holdings(children, wave.partition)
    note_batch_holders(children, client, roster)

    for child in children:
        if not child.running:
            continue
        cap = child.wall_clock_cap if child.wall_clock_cap is not None else limits.child_wall_clock
        if time.monotonic() - child.started_at > cap:
            stop(child, Reason.WALL_CLOCK)
            wave.failures.append(
                f"{child.adapter} pid {child.pid}: over {cap:.0f}s, stopped"
            )

    _watch_output(wave, children, limits, debug=debug)
    _enforce_the_lease(wave, children)
    if roster is not None:
        _catch_the_disowned(wave, children, roster, limits)
    # Before the reap, so a child whose item is already done does not get another tick
    # in which to push. The reap that follows still salvages what it left; the push of
    # that salvage is the guarded one (GRPH-1053).
    _stop_landed_children(wave, children, client)
    # Reap first so the exit post can carry the diff shape computed against the base
    # after salvage. Reporting first would store a null shape that a later post can
    # fill, but the ordinary path should not need two posts to say what the child did.
    #
    # Safe for the spend reading below (GRPH-834), whose own comment used to claim the
    # opposite: `stdout_text` reads `<workspace>/logs/<slot>/stdout.log`, and `reap`
    # removes `<workspace>/<slot>` — the worktree, a SIBLING of the log directory rather
    # than its parent. Measured on a real wave: both children's logs were still readable
    # after their worktrees were gone.
    _reap_exited(wave, children, client, base_branch=base_branch)
    # And then publish for the children the reap skipped because they are STILL ALIVE
    # (GRPH-987). A bound seat keeps running after it moves its item to review, so waiting for
    # the reap left the branch local for the rest of that run — long enough for a reviewer in
    # any other checkout to be handed the item and bounce it for a reason that is not the diff.
    # A bound_only seat (GRPH-1089) is told to exit at that moment instead of reviewing. This
    # publish still has to land before that exit: the flag changes what the child does next,
    # not whether its branch is on the remote when a reviewer arrives.
    #
    # The order is not cosmetic. `_reap_exited` owns a child that has EXITED and does the
    # fuller job — salvage, touchpoints, receipts, and the same exit line and observe record
    # `_reap_all` writes. `_reap_all` skips a child already reaped. Giving the publish the
    # first turn put three local git calls ahead of the reap, which was enough wall time for
    # a child to die mid-tick and be taken by the wrong one of the two. A child that exits
    # during this tick belongs to the reap.
    _publish_in_review(wave, children, client)
    # And propose for the children that pushed their OWN branch while still holding the claim
    # (GRPH-2758). The publish above pushes on the transition to review; this opens the draft on
    # the child's push, so CI can attest suite_green before the child exits instead of the child
    # waiting on a run the reap had not started yet. After the reap and the publish, so a child
    # that exits during this tick is still the reap's.
    _propose_on_push(wave, children, client, base_branch=base_branch)
    _report_exits(children, client, wave)
    _keep_pr_labels(children, client, repo=repo)
    # GRPH-1530. Each drain pass, not a separate command: a blocker that names
    # only done items is cleared here, and one that names a person or a decision
    # is left. A client that cannot write skips the read.
    try:
        clear_stale_blockers(client, prd=scope_prd)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("blocker_clear_failed", detail=str(exc))
    if persist is not None:
        persist()


#: GRPH-3488. Seconds between label passes. A pass reads each named task from Graphban once.
LABEL_PASS_S = 60.0
#: Seconds one pass may spend on Graphban reads and GitHub writes. watch_tick also stops
#: overrunning children, so a slow server must not hold that up.
LABEL_PASS_BUDGET_S = 5.0
_label_pass_at: float | None = None
_label_state: dict = {}


def _keep_pr_labels(children: Sequence[Child], client: Graphban | None,
                    repo: Path | None = None) -> None:
    """Make the labels on each open pull request follow its tasks (GRPH-3488).

    Once per `LABEL_PASS_S`. It does not read GitHub: it works from the open listing the
    drain last read to propose or merge (`propose.open_prs_stored`), and calls GitHub only
    for a pull request whose labels differ from its tasks. A pass where nothing differs
    makes no GitHub call at all. So a pull request is seen here after the drain's next
    read of the open listing, not before. Reported in the drain log, never fatal: nothing
    here can delay proposing, reviewing or merging.

    `repo` is the drain's `--repo`. With no children the old fallback was `Path.cwd()`, which
    may not be the repository.
    """
    global _label_pass_at
    from . import pr_labels

    # GRPH-3692. Off, or a client that cannot read tasks: no GitHub call, no task read, and
    # no claim on the pass another drain could make.
    if (client is None or not pr_labels.enabled()
            or "get_item_details" not in (getattr(client, "allowed", None) or ())):
        return
    now = time.monotonic()
    incomplete = _label_state.get("done") is False
    if (not incomplete and _label_pass_at is not None
            and now - _label_pass_at < LABEL_PASS_S):
        return
    if not incomplete:
        for key in ("cache", "cursor", "done"):  # `applied` and `prefixes` outlive a pass
            _label_state.pop(key, None)
    _label_pass_at = now
    try:
        from . import github_etags
        from .state import repo_root

        if repo is None:
            repo = _repo_of(children[0]) if children else repo_root(Path.cwd())
        if propose_mod.on_gitlab(repo):
            return
        rows, _label_state["version"] = propose_mod.open_prs_stored(repo)
        if not rows:
            _label_state["done"] = True
            _label_state["cursor"] = 0
            return
        project = str(getattr(client, "project_id", "") or "")
        deadline = now + LABEL_PASS_BUDGET_S
        repository = "\n".join((github_etags._remote(repo) or str(Path(repo).resolve()),
                                str(getattr(client, "base_url", "") or ""), project))
        with pr_labels.shared(repository, _label_state, 2 * LABEL_PASS_S) as mine:
            if not mine:
                _label_state["done"] = True
                _label_state["cursor"] = 0
                return
            for line in pr_labels.reconcile(lambda *a: propose_mod._gh(repo, *a), client, rows,
                                            project, state=_label_state, deadline=deadline):
                print(f"gbfleet: {line}", flush=True)
    except Exception as exc:  # noqa: BLE001 — a label is never worth a stopped drain
        print(f"gbfleet: labels not checked ({exc})", flush=True)


def _release_held_items(wave: Wave, child: Child, client: Graphban | None,
                        skip: set[str] = frozenset()) -> None:
    """Release items the child held so `choose_resume` can pick up the salvage branch (GRPH-850).

    A child that dies (wall_clock / reap / stop) leaves its items `in_progress` / `claimed_by`
    set to the dead agent. `choose_resume` skips `in_progress` unconditionally, so the salvage
    branch sits orphaned while a fresh spawn cuts from main — losing the work just salvaged.

    Called from `_reap_exited` after the git salvage, so the branch is committed before the
    ledger row is freed. `until`'s planner client and mcp/`up`'s `SPAWN_READS` both include
    `release_item`. A pure `ALLOWED_TOOLS` supervisor client does not, and the call is
    skipped — the row stays stuck until `fleet_status` calls `requeue_offline_items`.

    Idempotent: a second call finds nothing to release. A failed release is reported, never
    fatal — the salvage is already committed, and the row will be freed by the offline requeue.
    """
    if not client or not child.held_items:
        return
    if "release_item" not in client.allowed:
        return
    agent_id = child.agent_id
    if not agent_id:
        return
    for item_id in child.held_items:
        if item_id in skip:
            continue
        # GRPH-949: read the lease BEFORE releasing it. `held_items` is what the roster said
        # at registration; by reap the child may have handed the item to review, or the
        # lease lapsed and a sibling claimed it. Releasing someone else's lease is refused by
        # the server, and one wave logged seven FAILED lines for leases that had simply
        # moved on — noise that buried the real failures beside them.
        holder = _lease_holder(client, item_id)
        if holder is not None and holder != agent_id:
            _note_lease_moved(wave, item_id, agent_id, holder)
            continue
        try:
            client.call("release_item", id=item_id, agent_id=agent_id)
            child.gave_back = [*(getattr(child, "gave_back", None) or []), item_id]
        except ToolFailed as exc:
            # The read above can be unavailable (no `get_item_details` on this client) or
            # stale by a heartbeat. The server's own refusal says the same thing it would
            # have: the lease is not ours, which is information, not a failure.
            if "not the lease holder" in str(exc):
                _note_lease_moved(wave, item_id, agent_id, "")
            else:
                wave.failures.append(f"{child.branch}: release_item {item_id} failed ({exc})")
        except (NotPermitted, ServerUnreachable) as exc:
            wave.failures.append(f"{child.branch}: release_item {item_id} failed ({exc})")


_PUSH_MARKERS = ("gbfleet: committed ", "gbfleet: head is ")
_CUT_MARKER = "gbfleet: branch cut from "
_SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)


def _note_sha(detail: str, marker: str) -> str:
    idx = detail.find(marker)
    if idx < 0:
        return ""
    # The last marker in the note wins: a head tail is appended after other text.
    found = ""
    start = 0
    while True:
        idx = detail.find(marker, start)
        if idx < 0:
            break
        m = _SHA_RE.search(detail[idx + len(marker):])
        if m:
            found = m.group(1).lower()
        start = idx + len(marker)
    return found


def _pushed_heads(evidence) -> list[str]:
    bases: list[str] = []
    for e in evidence or []:
        if isinstance(e, dict):
            sha = _note_sha(str(e.get("detail") or ""), _CUT_MARKER)
            if sha:
                bases.append(sha)
    out: list[str] = []
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        sha = ""
        for marker in _PUSH_MARKERS:
            sha = _note_sha(detail, marker) or sha
        if sha and not any(propose_mod.same_commit(sha, base) for base in bases):
            out.append(sha)
    return out


def _suite_at(evidence, commit: str) -> bool:
    """Any suite_green predicate, passed or failed, bound exactly to `commit`."""
    for e in evidence or []:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        if str(e.get("commit") or "") != commit:
            continue
        preds = [p for p in (e.get("predicates") or []) if isinstance(p, dict)]
        names = [p.get("name") for p in preds]
        if names and all(n == "ci_in_progress" for n in names):
            continue
        if any(p.get("name") == "suite_green" for p in preds):
            return True
    return False


def awaiting_own_ci(row: dict | None) -> bool:
    """Whether this item is waiting on CI for its own pushed head (GRPH-2637).

    Canonical predicate is ``items.awaiting_own_ci``. Fleet cannot import the
    service, so the reap and the drain read this copy: a newest push that is not
    the cut-from base, no suite_green (pass or fail) at that commit, and an older
    commit CI already judged. A first push with no CI history is not a wait.
    """
    if not isinstance(row, dict):
        return False
    evidence = row.get("evidence") or []
    pushed_all = _pushed_heads(evidence)
    if not pushed_all:
        return False
    pushed = pushed_all[-1]
    if _suite_at(evidence, pushed):
        return False
    for e in evidence:
        if not isinstance(e, dict) or e.get("kind") != "attestation":
            continue
        commit = str(e.get("commit") or "")
        if not commit or propose_mod.same_commit(commit, pushed):
            continue
        preds = e.get("predicates") or []
        names = [p.get("name") for p in preds if isinstance(p, dict)]
        if names and all(n == "ci_in_progress" for n in names):
            continue
        if any(isinstance(p, dict) and p.get("name") == "suite_green" for p in preds):
            return True
    recorded = str(row.get("head_commit") or "").strip()
    if (recorded and not propose_mod.same_commit(recorded, pushed)
            and _suite_at(evidence, recorded)):
        return True
    return False


#: GRPH-3581. The note that says an exited child's item waits on CI. The server reads it too
#: (`items.ci_wait_open`), so it survives a drain restart and the offline requeue.
CI_WAIT_MARKER = "gbfleet: waiting on CI for head "
#: How long a head CI never reports holds its item before the drain offers it again.
CI_WAIT_LIMIT_S = 2 * 60 * 60
_CI_WAIT_RE = re.compile(
    re.escape(CI_WAIT_MARKER) + r"([0-9a-f]{7,40}) until (\d+), held by (\S+?)[;.]")


def ci_wait(row: dict | None) -> dict | None:
    """The newest CI-wait note on `row` as `{head, until, holder}`, or None.

    `head` is the newest push named after that note (the supervisor may merge main into the
    branch), else the head the note names.
    """
    if not isinstance(row, dict):
        return None
    found: dict | None = None
    bases: list[str] = []
    for e in row.get("evidence") or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if _CUT_MARKER in detail:
            sha = _SHA_RE.search(detail.split(_CUT_MARKER, 1)[1])
            if sha:
                bases.append(sha.group(1))
        got = _CI_WAIT_RE.search(detail)
        if got:
            found = {"head": got.group(1), "until": int(got.group(2)), "holder": got.group(3)}
        elif found is not None:
            for sha in _pushed_heads([e]):
                if not any(propose_mod.same_commit(sha, base) for base in bases):
                    found["head"] = sha
    return found


def _wait_for_ci(client: Graphban, child: Child, item_id: str, head: str, *,
                 pending: bool = False) -> bool:
    """Keep `item_id` for CI instead of releasing it. False when nothing says CI will answer.

    Pending checks identify a first run. With no checks visible, only a migration or
    prior CI evidence warrants a wait.
    """
    try:
        row = client.call("get_item_details", id=item_id)
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return False
    if (not isinstance(row, dict) or row.get("status") != "in_progress"
            or row.get("claimed_by") != child.agent_id):
        return False
    # A verdict can land between reading the checks (or a review refusal) and this read.
    # Write the same note in either order so the drain settles green and names red jobs.
    migration = any(_MIGRATION_TOUCHPOINT in (t or "") for t in row.get("touchpoints") or [])
    seen_ci = any(
        isinstance(e, dict) and e.get("kind") == "attestation"
        and any(isinstance(p, dict) and p.get("name") in ("suite_green", "ci_in_progress")
                for p in e.get("predicates") or [])
        for e in row.get("evidence") or [])
    if not (pending or migration or seen_ci):
        return False
    detail = (f"{CI_WAIT_MARKER}{head} until {int(time.time()) + CI_WAIT_LIMIT_S}, held by "
              f"{child.agent_id}; its child exited before CI answered, so no second child "
              "is started while the run is out (GRPH-3581)")
    try:
        client.call("update_item", id=item_id, evidence=[{"kind": "note", "detail": detail}])
    except (ToolFailed, NotPermitted, ServerUnreachable):
        return False
    observe.emit("ci_wait", item=item_id, commit=head,
                 detail=f"{item_id}: waiting on CI at {head[:12]}")
    return True


def _kept_for_own_ci(client: Graphban, child: Child, items: list[str] | None = None) -> set[str]:
    """Held items whose evidence says the builder is waiting on its own push.

    No evidence, an unreadable row, or a verdict at the new head: empty, and the
    caller releases as before.
    """
    if "get_item_details" not in client.allowed:
        return set()
    kept: set[str] = set()
    for item_id in (child.held_items if items is None else items):
        try:
            got = client.call("get_item_details", id=item_id)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            continue
        if awaiting_own_ci(got):
            kept.add(item_id)
    return kept


def _ensure_pr_for_ci_wait(wave: Wave, client: Graphban | None, repo: Path,
                           branch: str, item_id: str, head: str, *,
                           child: Child | None = None) -> None:
    """An exited child's item waits on CI, so a PR must carry its head (GRPH-3722).

    CI runs only on a pull request. `_propose_on_push` normally opens the draft while the
    child runs; when a batch mate's push was missed (or the child exited before a tick saw
    it), a later item was kept waiting on a head no PR carried and could never move to
    review. `propose_branch` opens the draft or reports the PR already there; when it
    cannot open one, one line names the item and why so the wait is never silent.

    The branch is measured against that item's own declaration before the draft is opened
    (GRPH-949). `_reap_exited` calls `_exit_to_review` before `_measure`, and
    `propose_branch` refuses only a finding already recorded on `wave.undeclared`. The
    review gate reads items in `review`; this item is still `in_progress`, so the
    measurement happens here. A file outside the declaration is logged as the refusal
    `_refuse_proposal` names, on one line that also names the item. An unreadable diff
    withholds the draft, and the line says the touchpoints were not measured.

    A host whose measured capabilities do not include ``gh`` does not open the draft
    (GRPH-2599). The same gate `_propose_on_push` and `_publish` already apply: the
    pull request is handed to the next host of this record that declares ``gh``, and
    one line names the item and that reason. Measuring and proposing here would call
    the forge on a push-only host.
    """
    got = wave.proposed.get(branch)
    if got is not None and got.url:
        return
    # GRPH-2599. The call. A measured list without `gh` still waits on CI.
    # Opening the PR is the next host of this record that declares `gh`.
    if not propose_mod.opens_prs(wave.capabilities):
        wave.pr_handoff[branch] = propose_mod.NO_GH_HANDOFF
        wave.failures.append(
            f"{item_id}: waiting for CI at {head[:12]} with no PR for {branch}; "
            f"{propose_mod.NO_GH_HANDOFF}")
        return
    if child is not None and _undeclared_before_push_propose(
            wave, child, repo, client, branch=branch, items=[item_id]):
        # Unreadable: `_undeclared_before_push_propose` withholds and records nothing
        # on `wave.undeclared`. `propose_branch` would then open the draft.
        if not (wave.undeclared.get(branch) or []):
            # `_undeclared_before_push_propose` already noted the branch. This wait is
            # about one item, so that note is replaced by the line that names it.
            prefix = f"{branch}: touchpoints not measured"
            wave.failures = [line for line in wave.failures if not line.startswith(prefix)]
            wave.failures.append(
                f"{item_id}: waiting for CI at {head[:12]} with no PR for {branch}; "
                "not opened (touchpoints not measured)")
            return
    before = len(wave.failures)
    try:
        propose_branch(wave, repo, branch, [item_id], client=client)
    except Exception as exc:  # noqa: BLE001 — a failed proposal is reported, never fatal
        wave.failures.append(
            f"{item_id}: waiting for CI at {head[:12]} with no PR for {branch}; "
            f"could not open one ({exc})")
        return
    got = wave.proposed.get(branch)
    if got is not None and got.url:
        return
    reason = (got.reason if got is not None else "") or "gh opened no PR"
    # `_open_pr` appends "<branch>: <reason>" and a touchpoint refusal appends
    # "<branch>: not proposed — <reason>". Replace either with the line that names the
    # item waiting on the head, so this is one line and says which item is stuck.
    generic = f"{branch}: {reason}"
    named = f"{branch}: not proposed — {reason}"
    wave.failures[before:] = [
        line for line in wave.failures[before:] if line not in (generic, named)]
    wave.failures.append(
        f"{item_id}: waiting for CI at {head[:12]} with no PR for {branch}; "
        f"could not open one ({reason})")


def _exit_to_review(wave: Wave, child: Child, tree: Worktree,
                    client: Graphban | None, *, salvaged: bool = False) -> set[str]:
    """Move a finished child's items to review when its branch is committed and CI-green (GRPH-1391).

    A child that ran out of wall clock rerunning the full suites exited with a complete build
    and the item `in_progress`; releasing it sent the item back to `next` to be rebuilt. The
    green CI run on the pushed head (it carries the Postgres shards) is the receipt instead.
    Returns the items moved or kept in progress while the ledger awaits CI. GitHub checks
    can be green before the ledger receives suite_green (GRPH-3581). Never fatal.

    A batch child's later items are built on branches of their own (GRPH-2644): each item
    is judged by the commits and CI of the branch it was built on, never the first item's.
    """
    moved: set[str] = set()
    kept_all: set[str] = set()
    if not client or not child.held_items or not child.agent_id:
        return moved
    if "update_item" not in client.allowed:
        return moved
    repo = tree.repo
    try:
        own = _batch_mate_branches(child, repo)
    except Exception as exc:  # noqa: BLE001 — unreadable refs fall back to the child's branch
        _note_once(wave, f"{child.branch}: batch branches unreadable ({exc})")
        own = {}
    groups: dict[str, list[str]] = {}
    for item_id in child.held_items:
        branch = own.get(item_id, child.branch)
        groups.setdefault(branch, []).append(item_id)
    for branch, branch_items in groups.items():
        try:
            if not wt_mod.commits_beyond_base(repo, branch, child.base):
                continue
            head = _branch_head(repo, branch)
            if not head:
                continue
            state, at, _ = propose_mod.ci_rollup(repo, branch)
        except Exception as exc:  # noqa: BLE001 — unreadable CI is "not green", never fatal
            _note_once(wave, f"{branch}: CI state unreadable ({exc})")
            continue
        if state != "green" or at != head:
            # The call. Returning empty here releases a builder that is waiting on CI
            # for the head it just pushed, and the drain starts another child.
            kept = _kept_for_own_ci(client, child, items=branch_items)
            # GRPH-3581. A salvaged tree is unfinished work and is rebuilt, not waited on.
            for item_id in branch_items:
                if (not salvaged and _lease_holder(client, item_id) == child.agent_id
                        and not block_unfinished(client, repo, branch, item_id)
                        and _wait_for_ci(client, child, item_id, head,
                                         pending=state == "pending" and at == head)):
                    kept.add(item_id)
            for item_id in kept:
                _ensure_pr_for_ci_wait(
                    wave, client, repo, branch, item_id, head, child=child)
            kept_all.update(kept)
            continue
        for item_id in branch_items:
            if _lease_holder(client, item_id) != child.agent_id:
                continue
            unfinished = block_unfinished(client, repo, branch, item_id)
            if unfinished:
                # GRPH-2839. Green CI on a half-reworked block is not a finished block: released,
                # so the next parent carries on with the pieces that are left.
                observe.emit("block_unfinished", item=item_id, branch=branch,
                             detail=unfinished)
                continue
            try:
                client.call("update_item", id=item_id, status="review", agent_id=child.agent_id,
                            evidence=[{"kind": "note", "detail":
                                       f"gbfleet: child exited with {branch} committed, "
                                       f"pushed and CI green at {head[:12]}; moved to review"}])
                moved.add(item_id)
            except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
                if (not salvaged and isinstance(exc, ToolFailed)
                        and "build.engine_evidence" in str(exc) and "waiting for CI" in str(exc)
                        and _wait_for_ci(client, child, item_id, head)):
                    _ensure_pr_for_ci_wait(
                        wave, client, repo, branch, item_id, head, child=child)
                    moved.add(item_id)
                    continue
                wave.failures.append(f"{branch}: move {item_id} to review failed ({exc})")
    return moved | kept_all


def _lease_holder(client: Graphban, item_id: str) -> str | None:
    """Who holds `item_id` now: an agent id, "" for nobody, None when this client cannot say."""
    if "get_item_details" not in client.allowed:
        return None
    try:
        got = client.call("get_item_details", id=item_id)
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return None
    if not isinstance(got, dict):
        return None
    return str(got.get("claimed_by") or "")


def _note_lease_moved(wave: Wave, item_id: str, agent_id: str, holder: str) -> None:
    """Record, once per item, that a reaped child no longer held what it registered with."""
    if any(line.startswith(f"{item_id}:") for line in wave.lease_moved):
        return
    where = f"held by {holder}" if holder else "no longer held by it"
    wave.lease_moved.append(f"{item_id}: not released for {agent_id}; lease {where}")


def note_requeued_offline(wave: Wave, roster: dict | None) -> None:
    """GRPH-2675: count the claims the server's offline sweep cleared on this roster read.

    The holder may have been a live builder gone quiet, so each release is a line the pass
    summary prints, not silence. Deduped per item: the sweep is idempotent, but several reads
    in one pass can report the same freed row before it is claimed again. The holder and the
    full detail are on the server's `claim_requeued_offline` event.
    """
    if wave is None or not isinstance(roster, dict):
        return
    for item_id in roster.get("requeued") or []:
        if not item_id:
            continue
        if any(line.startswith(f"{item_id}:") for line in wave.requeued_offline):
            continue
        wave.requeued_offline.append(f"{item_id}: claim cleared by requeue_offline_items")
        observe.emit("claim_requeued_offline", item=item_id)


def _live_keep_pids(wave: Wave, children: list[Child]) -> tuple[int, ...]:
    """Pids of children still running, from both lists this reap can see.

    `reap_stragglers` hands `_reap_all` only the children that have exited
    (GRPH-3289). Their worktrees are swept by cwd, and with an empty keep list
    that sweep has nobody to protect: a live sibling's helper whose cwd is
    inside the tree being removed is signalled. The running children are on
    `wave.spawned` even when this call was not given them. `children` is unioned
    in because a caller can be reaping from a list that is not the wave's yet.
    Descendants of these pids are kept by the sweep; this is only the roots.

    A wave stand-in that never recorded spawns (the piece-report call test)
    has no `spawned`. That is "this object does not carry the list", and the
    children argument is then the whole set — not a crash before the reap.
    """
    seen: set[int] = set()
    ordered: list[int] = []
    spawned = getattr(wave, "spawned", ()) or ()
    for child in (*children, *spawned):
        if not child.running:
            continue
        pid = child.pid
        if pid > 0 and pid not in seen:
            seen.add(pid)
            ordered.append(pid)
    return tuple(ordered)


def _reap_exited(wave: Wave, children: list[Child], client: Graphban | None = None,
                 *, base_branch: str = "") -> None:
    """Salvage a child's work onto its branch as soon as it exits (PRD-38 walk finding).

    `_reap_all` has always done this — `worktree.reap` salvages whatever the worker left
    uncommitted, and the comment there says so — but it runs at the END of a wave, which only
    the `up` surface has. On `gbfleet mcp` a child could exit, be stopped, and leave its
    worktree sitting there uncommitted forever: the branch stayed at its base, the reviewer
    (who reads the BRANCH, PRD-17 D3) saw nothing, and `touchpoints.measure` diffed to empty.

    Measured on the deployed instance: six children across two harnesses produced exactly the
    right text and not one commit, and the first telemetry cell to cross the sample floor read
    0/5 because of it. The children were doing their job. This surface was not doing its half.

    Same shape as the fix P30 D6 made for `watch_tick` itself: a thing that existed only in
    `up` and was missing from the surface a planner actually drives.
    """
    for child in children:
        if child.running or child.reaped:
            continue
        piece_report.final(wave, child, client)
        child.reaped = True
        # GRPH-2795. Its last calls moved its items after any list this pass read.
        item_cache.distrust(client)
        try:
            # Resolving the repo is inside the guard with the reap itself: a Child rebuilt
            # around a pid (adopt) or assembled by hand may name a worktree that is gone, and
            # the supervisor must report that rather than die inside its own watch loop.
            tree = Worktree(path=child.worktree, branch=child.branch, repo=_repo_of(child),
                            base=child.base)
            held = _salvage_items(child)
            reaped = wt_mod.reap_held(tree, child.adapter, held,
                                      keep_pids=_live_keep_pids(wave, children),
                                      marker=child.marker)
        except Exception as exc:  # noqa: BLE001 — a failed reap is reported, never fatal
            wave.failures.append(f"{child.branch}: reap failed ({exc})")
            continue
        wave.reaped.append(reaped)
        child.diff_shape = reaped.diff_shape
        # GRPH-850: release the child's held items so `choose_resume` can pick up the
        # salvage branch. Without this, the row stays `in_progress` / `claimed_by=<dead>`
        # and a fresh spawn cuts from main, losing the work just salvaged. mcp/`up` pass
        # SPAWN_READS (includes release_item); until passes the planner client.
        _release_held_items(wave, child, client,
                            skip=_exit_to_review(
                                wave, child, tree, client,
                                salvaged=bool(reaped.salvage and reaped.salvage.committed)))
        # Measured AFTER the salvage, deliberately, exactly as `_reap_all` does: measuring
        # first would miss the work that was most at risk of being lost.
        try:
            git_paths = _measure(wave, tree)
        except (ValueError, OSError) as exc:
            wave.failures.append(f"{child.branch}: {exc}")
            git_paths = None
        if git_paths is not None:
            wave.touched[child.branch] = tp_mod.including_stream(
                child.adapter, git_paths, child.stdout_text())
        _note_touchpoints(wave, child, client)
        _note_staleness(wave, tree, client)
        own = _batch_mate_branches(child, tree.repo)
        _gate_reaped_mates(wave, child, tree.repo, own, client)
        salvaged = reaped.disposition is wt_mod.Disposition.SALVAGED
        _publish(wave, tree, client=client, child=child,
                 propose_prs=not salvaged, base_branch=base_branch)
        if salvaged:
            commit = reaped.salvage.commit if reaped.salvage else ""
            target, why = wave.diverted.get(tree.branch, (tree.branch, ""))
            _note_salvage(wave, client, tree.repo, target, held, reaped.siblings,
                          commit or "", base=tree.base, reason=why)
        else:
            _note_batch_salvage(wave, client, tree, reaped)
        _record_build_outcome(wave, client, tree, held, reaped, batch=own)
        _record_reaped(wave, child, reaped)


def _declared_into(wave: Wave, items: dict) -> dict:
    """Stash the declaration snapshot on the wave and hand the map straight back.

    A pass-through so `until` records the same operand `up` does at the same moment —
    two call sites reading items and only one remembering what they said is how the
    check would quietly cover half the fleet.
    """
    wave.declared.update({k: list((v or {}).get("touchpoints") or [])
                          for k, v in (items or {}).items()})
    return items


def _note_staleness(wave: Wave, tree: Worktree, client: Graphban | None = None) -> None:
    """How far the trunk moved while this child worked (GRPH-786).

    The supervisor is the only party that can answer this. The server has no git; the
    reviewer sees a branch and a diff and no indication of what the diff is against; and the
    child was cut from HEAD at spawn and never looked again. Two agents can each be green on
    their own base and conflict on merge — measured here three times in one afternoon, twice
    as a red trunk and once as a branch testing a role that no longer existed.

    Fetches the trunk once per wave before measuring, because a remote-tracking ref is only
    as fresh as the last fetch and a check that never fetched would report every branch as
    current. Rebasing somebody's work is not the supervisor's call. Since GRPH-949 a branch
    that is behind is still pushed; since GRPH-1087 it is proposed unless the missed commits
    share a file with it or `git merge-tree --write-tree` conflicts (`_classify_behind`).
    """
    if wave.stale_unmeasured or not tree.base:
        return
    remote = wt_mod.remote_for(tree.repo)
    ref = wt_mod.default_ref(tree.repo, remote)
    if not ref:
        wave.stale_unmeasured = "no remote default branch to compare against"
        return
    if not wave.stale and not wt_mod.refresh_ref(tree.repo, remote, ref):
        wave.stale_unmeasured = f"could not fetch {ref}"
        return
    # The branch's earlier finding is dropped first, and only here, where a new measurement
    # replaces it (GRPH-2839). One drain holds one wave across every attempt at an item, so a
    # conflict the next attempt had merged away still refused the PR and sent the item back.
    for found in (wave.stale, wave.behind_clean, wave.behind_block, wave.behind_merge,
                  wave.behind_conflict):
        found.pop(tree.branch, None)
    behind = wt_mod.behind_ref(tree.repo, tree.base, ref)
    if behind:
        wave.stale[tree.branch] = (behind, ref)
        _classify_behind(wave, tree, behind, ref, client)


def _classify_behind(wave: Wave, tree: Worktree, behind: int, ref: str,
                     client: Graphban | None = None) -> None:
    """What being `behind` commits behind `ref` does to the proposal (GRPH-1087, GRPH-1236).

    The count in `wave.stale` stays either way — the BEHIND line is how far the trunk
    moved, and that fact does not go away because the merge is clean. What changes is
    the proposal:

    1. `git merge-tree --write-tree ref branch` reports a conflict: refuse, and record
       the conflicted files so `propose_branch` can send the item back to `next`.
    2. It merges clean but the missed commits (`base`..`ref`) change a file the branch
       also changes: `propose_branch` merges `ref` in first, so the reviewer reads the
       head that will actually merge. Refusing this case left items `done` with no PR.
    3. Clean and no shared files: record "N behind ref, no shared files, merges clean"
       for the PR body and the BEHIND line, and propose as is.

    A check that cannot be asked is a refusal, not a clean note: an empty file list we
    failed to compute is how "1 behind, overlapping" would be proposed.
    """
    shared = wt_mod.shared_with_missed(tree.repo, tree.base, ref, tree.branch)
    if shared is None:
        wave.behind_block[tree.branch] = (
            f"{behind} commit(s) behind {ref}; could not list the files those "
            "commits change, so not proposing"
        )
        return
    conflicts = wt_mod.conflicted_paths(tree.repo, ref, tree.branch)
    if conflicts is None:
        wave.behind_block[tree.branch] = (
            f"{behind} commit(s) behind {ref}; merge-tree could not be asked, "
            "so not proposing"
        )
        return
    if conflicts:
        # GRPH-2610: a conflict that is only generated files is regenerated on the merge,
        # not sent back for a hand-merge. Any other file keeps today's refusal. No generator,
        # or a read that failed, leaves the conflict where it was.
        generator, patterns = _regen_config(client)
        if generator and all(wt_mod.path_matches(p, patterns) for p in conflicts):
            wave.behind_merge[tree.branch] = (behind, ref, list(conflicts))
            return
        wave.behind_block[tree.branch] = (
            f"{behind} commit(s) behind {ref}; merge-tree conflicts in {_shown(conflicts)}"
        )
        wave.behind_conflict[tree.branch] = (ref, conflicts)
        return
    if shared:
        wave.behind_merge[tree.branch] = (behind, ref, shared)
        return
    wave.behind_clean[tree.branch] = (
        f"{behind} behind {ref}, no shared files, merges clean"
    )


def _shown(paths: list[str]) -> str:
    return ", ".join(paths[:5]) + (f" (+{len(paths) - 5} more)" if len(paths) > 5 else "")


def _signed_off_commit(client: Graphban | None, items: list[str]) -> str:
    """The commit a standing `fleet.sign_off` names on any of `items`, or "" (GRPH-1501)."""
    call = getattr(client, "call", None)
    if call is None:
        # No client, or one that cannot read items: no sign-off is known, which is not a pass.
        return ""
    for item_id in items:
        try:
            details = call("get_item_details", id=item_id)
        except (ToolFailed, NotPermitted, ServerUnreachable, ProtocolError):
            continue
        if isinstance(details, dict):
            commit = propose_mod.reviewed_commit(details)
            if commit:
                return commit
    return ""


def _merge_behind(wave: Wave, repo: Path, branch: str, base: str, items: list[str], *,
                  client: Graphban | None) -> None:
    """Bring a clean-but-overlapping branch up to date before it is proposed (GRPH-1236).

    A real merge commit, never a rebase and never a force-push. The branch's pushed commits
    keep their shas, and the push is a fast-forward. On success the note goes where the
    clean note goes, in the PR body and on the BEHIND line, and that is how the reviewer
    knows the head they sign off includes `ref`. If the merge or the push fails, the branch is
    refused with that reason, as it was before this existed.
    """
    pending = wave.behind_merge.pop(branch, None)
    if pending is None:
        return
    behind, ref, shared = pending
    signed = _signed_off_commit(client, items)
    if signed:
        # GRPH-1501: a sign-off vouches for `signed`. Merging the base now moves the head the
        # merge step compares against it, voids the review, and sends the item back to `next`.
        wave.behind_clean[branch] = (
            f"{behind} behind {ref}, shares {_shown(shared)}; not merged because the item is "
            f"signed off at {signed[:12]} — re-review is needed to take the base in"
        )
        return
    if len(items) > 1:
        # Split per item (GRPH-1086): each item's commits are replayed onto the current
        # trunk, so no per-item branch is behind. A merge commit here would name no item
        # and stop the split.
        wave.behind_clean[branch] = (
            f"{behind} behind {ref}, shares {_shown(shared)}, merges clean; "
            "each item is replayed onto it"
        )
        return
    if _keep_green_head(wave, client, repo, branch, behind, ref, shared, items):
        return
    refusal = (f"{behind} commit(s) behind {ref}; missed commits also change "
               f"{_shown(shared)}")
    generator, patterns = _regen_config(client)
    merged = wt_mod.merge_ref_into(repo, branch, ref, generator=generator, generated=patterns)
    if not merged.ok:
        wave.behind_block[branch] = f"{refusal}; {merged.reason}"
        # A generator that did not rewrite the file sends the item back with that reason.
        # A real conflict never reaches here: `_classify_behind` only routes generated
        # conflicts onto this merge.
        if str(merged.reason or "").startswith("regeneration failed"):
            wave.behind_conflict[branch] = (ref, list(shared))
        return
    pushed = wt_mod.push_branch(repo, branch, base)
    if not pushed.ok:
        wave.behind_block[branch] = (
            f"{refusal}; merged {ref} locally but the push failed: "
            f"{pushed.reason or 'not pushed'}"
        )
        return
    wave.published[branch] = pushed
    note = (f"merged {ref}@{merged.ref_sha[:12]} into the branch before proposing "
            f"({behind} behind; shared files: {_shown(shared)})")
    wave.behind_clean[branch] = note
    for item_id in items:
        # `commit` is the merge commit just pushed (GRPH-2429): the head CI will attest and
        # the reviewer will read. Without it that head is known to nobody but git.
        _observe(wave, client, item_id, "trunk merge not recorded",
                 kind="merged_trunk", branch=branch, reason=note, commit=merged.sha or None)


def _keep_green_head(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                     behind: int, ref: str, shared: list, items: list[str]) -> bool:
    """Leave a head CI already passed where it is (GRPH-3582). True when it was kept.

    A merge commit here moves the head, the `suite_green` on it is lost and every check runs
    again. The merge is not dropped, only moved: the note is recorded on the item, and the
    merge step reads it and updates the branch before merging (`propose.kept_green`). So a
    head is kept only when that note landed. False, and the trunk is merged in as before,
    for a head with no passing `suite_green`, any conflict (generated files included), or a
    ledger that cannot be read or written.
    """
    if client is None or not items:
        return False
    item_id = items[0]
    try:
        head = _branch_head(repo, branch)
        details = client.call("get_item_details", id=item_id)
        if not head or not isinstance(details, dict) or not any(
                propose_mod.same_commit(head, c) for c in propose_mod.green_commits(details)):
            return False
        if wt_mod.conflicted_paths(repo, ref, branch) != []:
            return False
        note = (f"{behind} behind {ref}, shares {_shown(shared)}, merges clean; "
                f"{propose_mod.KEPT_GREEN} {head[:12]} so its suite_green stands. The merge "
                "step updates the branch and waits for CI before merging")
        client.post_observation(item_id=item_id, kind="merged_trunk", branch=branch,
                                reason=note)
    except Exception as exc:  # noqa: BLE001 — unread or unrecorded: merge as before
        _note_once(wave, f"{branch}: green head not kept ({exc})")
        return False
    wave.behind_clean[branch] = note
    return True


def _send_back_conflicted(wave: Wave, client: Graphban | None, items: list[str],
                          branch: str) -> None:
    """A branch that conflicts with the trunk goes back to `next`, not on to `done` (GRPH-1236).

    Withholding the PR on its own left the item going to review and sign-off with nothing to
    merge. The server moves the item. This client may not call `update_item`, and the
    observation is the route it has. The reason is the next attempt's resume brief.
    """
    found = wave.behind_conflict.get(branch)
    if found is None:
        return
    ref, files = found
    block = wave.behind_block.get(branch) or ""
    if "regeneration failed" in block:
        # The generator ran and did not produce a clean file. The reason is the receipt.
        brief = block
    else:
        brief = (
            f"Branch {branch} conflicts with {ref} ({_shown(files)}). Next attempt: resume "
            f"from {branch}, `git merge {ref}` (no rebase, no force-push), resolve keeping "
            "both sides, rerun tests, hand to review."
        )
    for item_id in items:
        _observe(wave, client, item_id, "conflict send-back not recorded",
                 kind="behind_conflict", branch=branch, reason=brief)


def _measure(wave: Wave, tree: Worktree) -> list[str]:
    """`touchpoints.measure`, remembering which commit it measured from (GRPH-2888)."""
    wave.measured_from.pop(tree.branch, None)
    measured = tp_mod.measure(tree)
    wave.measured_from[tree.branch] = tp_mod.own_base(tree)
    wave.measured_tree[tree.branch] = tree
    return measured


def _gate_symbols(wave: Wave, branch: str, declared: list[str]) -> list[str] | None:
    """`diff_symbols` for `branch` when a declaration names a symbol, else None (GRPH-2958).

    A failed read is None and noted: the file-level comparison then stands, as before."""
    if not any("::" in (d or "") for d in declared):
        return None
    tree = wave.measured_tree.get(branch)
    if tree is None:
        return None
    try:
        symbols = tp_mod.diff_symbols(tree)
    except Exception as exc:  # noqa: BLE001 — an unread diff falls back to the file
        _note_once(wave, f"{branch}: changed symbols not read for the gate ({exc})")
        return None
    if symbols is None:
        _note_once(wave, f"{branch}: changed symbols not read for the gate")
    return symbols


def _from_base(wave: Wave, branch: str) -> str:
    """What a hold message adds to say its base, or "" when none was recorded."""
    base = wave.measured_from.get(branch) or ""
    return f" (measured from {base[:12]})" if base else ""


def _held_for_undeclared(wave: Wave, child: Child, repo: Path, items: list[str],
                         client: Graphban | None) -> bool:
    """Whether a RUNNING child's item in `review` was sent back for undeclared files (GRPH-1591).

    The PR gate (`_refuse_proposal`) runs at reap. A bound seat moves its item to review and
    keeps working as a reviewer, so `_publish_in_review` pushed the branch and released the
    item to `claim_review` while the gate had not yet looked. On GRPH-1587 the gate then
    refused the PR for a stray `NewProjectWizard.tsx-E`, and the item sat in `review` with
    no PR and no CI run until a planner diffed the branch by hand.

    So the gate is applied here, the moment the item reaches review, against the item's
    declaration as it stands now (`_note_touchpoints` re-reads it). A refusal is posted as
    `undeclared_held`: the server returns the item to `in_progress` for its builder and
    queues a directive naming the files, and the branch is neither pushed nor released.
    Under `build.undeclared_files = warn` the PR is opened anyway, so nothing is held.
    """
    tree = Worktree(path=child.worktree, branch=child.branch, repo=repo, base=child.base)
    try:
        measured = _measure(wave, tree)
    except (ValueError, OSError) as exc:
        _note_once(wave, f"{child.branch}: touchpoints not measured before review ({exc})")
        return False
    wave.touched[child.branch] = tp_mod.including_stream(
        child.adapter, measured, child.stdout_text())
    _note_touchpoints(wave, child, client)
    missing = wave.undeclared.get(child.branch) or []
    mode, observing = _undeclared_rule(client)
    if missing and observing:
        # GRPH-1778: observing, so nothing is held; what a hold would have done is posted.
        if mode == "hold":
            _post_would_have(wave, client, items, UNDECLARED_RULE, "would_hold",
                             child, "would have held: " + _shown(missing))
        return False
    if not missing or _undeclared_mode(client) == "warn":
        return False
    _hold_undeclared(wave, client, items, child.branch, missing, in_review=set(items))
    return True


def _hold_undeclared(wave: Wave, client: Graphban | None, items: list[str], branch: str,
                     missing: list[str], *, in_review: set[str] | None = None) -> None:
    """Post `undeclared_held` for each item on a branch the touchpoint gate refused (GRPH-1591).

    The reason is what the builder reads — as a directive while it is alive, as the resume
    brief (`bounce_reason`) once it is not — so it names the files and both ways out.

    Posted once per REVIEW EPISODE, not once per file list. A recorded hold takes the item
    out of review, so a branch already held for these files is held again whenever one of
    its items is in review now: its builder moved it back without fixing the branch, and
    without a second hold it would sit in review with no PR, which is this bug again.
    `in_review` is the caller's read of that; None means "not read", and the reap gate then
    reads it itself, posting anyway when it cannot (a duplicate hold costs a note; a missed
    one strands the item). A hold the server refused is not reposted for the same list: the
    item never left review, so every tick would otherwise post it again.
    """
    key = tuple(missing)
    if wave.undeclared_held.get(branch) == key:
        if branch in wave.undeclared_hold_refused:
            return
        if in_review is None:
            in_review = _ids_in_review(client)
        if in_review is not None and not set(items) & in_review:
            return
    wave.undeclared_held[branch] = key
    wave.undeclared_hold_refused.discard(branch)
    refused_before = wave.observations_refused
    ids = ", ".join(items)
    brief = (
        f"Branch {branch} changed file(s) outside every declared touchpoint: "
        f"{_shown(missing)}{_from_base(wave, branch)}. No PR is opened for it, "
        f"so {ids} cannot be reviewed. "
        "Remove the file(s) from the branch and commit, or, if they belong to the item, "
        "declare them with update_item(touchpoints=[...]) and a note; run "
        "`gbfleet check-touchpoints` and move the item to review again."
    )
    observe.emit("wait", branch=branch, kind="review_held_undeclared", detail=brief)
    for item_id in items:
        _observe(wave, client, item_id, "undeclared hold not recorded",
                 kind="undeclared_held", branch=branch, reason=brief)
    if wave.observations_refused != refused_before:
        wave.undeclared_hold_refused.add(branch)


def _note_touchpoints(wave: Wave, child: Child, client: Graphban | None = None) -> None:
    """Compare what this child CHANGED against what its items DECLARE (GRPH-785).

    The declaration is RE-READ here, per item on the branch (`_branch_items`, GRPH-1079), with
    `get_item_details` (GRPH-1025).
    Comparing against the delegation-time snapshot punished a child for widening its own
    declaration: `update_item(touchpoints=...)` unions into the item, the snapshot never saw
    it, and on wave p48c every branch was refused — one on its own declared test files. The
    snapshot is the fallback when the read fails, and the branch is then named in
    `declared_unread` so the report says which operand was used: an unreadable item must not
    turn silently into either a pass or a refusal with no reason.

    Known consequence, accepted: a child that writes its measured paths back before reap
    (gbagent's `coord.record_measured` does, and the worker instruction's DECLARE asks every
    child to) can never trip this. That is fine. Once a path is on the item the server's
    partition sees it, and `touchpoints.overlaps` — which needs no declaration at all — still
    catches two branches changing one file. What this check is left to catch is the case it
    exists for: a child that changed a file nobody declared and did not say so.

    Both findings are recorded on the wave and printed by `report`. The supervisor writes
    nothing to the ledger with them — what "collides" means belongs to the server — but an
    UNDECLARED branch is not proposed as a PR (GRPH-949, `_refuse_proposal`).

    The branch's earlier finding is dropped first (GRPH-2888). A running child is measured
    at its push and again at reap, and a finding that only ever got set outlived the head it
    was about: a branch measured clean at reap was refused for what an earlier head changed.
    """
    wave.undeclared.pop(child.branch, None)
    measured = wave.touched.get(child.branch) or []
    if not measured:
        return
    # Before the comparison, so an older roster's missing history is part of the operand
    # and not a note written after the branch was already judged against too little.
    history = _restore_authored(child, client)
    declared: list[str] = []
    unread: list[str] = []
    if history:
        unread.append(history)
    # A batch's later items are on branches of their own (GRPH-2644): their declarations are
    # not this branch's operand, and a stray file here is not theirs to answer for. They are
    # gated on their own branches (`_gate_batch_mates`), never judged on this one.
    items = [i for i in _branch_items(child) if i not in _batch_mates(child)]
    for item_id in items:
        now, why = _declared_now(client, item_id)
        if now is None:
            unread.append(f"{item_id}: {why}")
            now = list(wave.declared.get(item_id) or [])
        declared += now
    if unread:
        wave.declared_unread[child.branch] = "; ".join(unread)
    if declared:
        _undeclared_on(wave, client, child, child.branch, measured, declared, items)
    # Recomputed over every branch measured so far, so the last reap holds the whole wave's
    # answer — a pairwise check at each reap would miss the pair reaped either side of it.
    wave.collided = tp_mod.overlaps(wave.touched)


def _undeclared_on(wave: Wave, client: Graphban | None, child, branch: str,
                   measured: list[str], declared: list[str], items: list[str]) -> list[str]:
    """The files `branch` changed outside `declared`, the generated ones let through.

    Recorded in `wave.undeclared[branch]` and returned. `_note_touchpoints` asks it for the
    child's own branch against every item that can be on it; `_gate_batch_mates` asks it
    for a later batch item's own branch against that item alone (GRPH-2562).
    """
    missing = tp_mod.undeclared(measured, declared, _gate_symbols(wave, branch, declared))
    # GRPH-1778: an observing loosening applies the pre-rule list, and says what the
    # configured one would have let through. `_unread` is for check-touchpoints, which
    # has to say the rule was not read; the hold already logged that inside the read.
    missing, generated, would = split_generated(missing, client)
    if would:
        _post_would_have(wave, client, items, GENERATED_RULE,
                         "would_allow", child,
                         "would have let through: " + ", ".join(would[:8]),
                         branch=branch)
    if generated:
        # GRPH-1352: the repo's own generators rewrite these on any migration or test
        # change. They are mechanical, so they warn and do not block the proposal.
        observe.emit("generated_files_allowed", branch=branch,
                     detail=", ".join(generated))
    if missing:
        wave.undeclared[branch] = missing
        # A wait naming the files, so the planner can widen the touchpoints.
        observe.emit("wait", branch=branch, kind="proposal_held_undeclared",
                     detail="held back from a PR: changed file(s) outside every "
                            "declared touchpoint: " + ", ".join(missing[:8])
                            + _from_base(wave, branch))
    return missing


#: Files the repo's generators rewrite on any migration, test or AGENTS.md change (GRPH-1352,
#: GRPH-1375). Matched by prefix/name, not listed one by one: `scripts/gen_subagents.py` writes
#: ~58 files and a hand list drifted to 5. A test compares this against the generator's own
#: output, so a new generated path fails there rather than holding a PR back silently.
GENERATED_EXACT = frozenset({
    "AGENTS.md", "backend/tests/shard_weights.json", ".cursor/rules/graphban.mdc",
})
GENERATED_PREFIXES = (
    ".claude/agents/", ".codex/agents/", ".cursor/agents/", ".cursor/plugins/graphban/",
    ".claude/skills/", ".agents/skills/",
)


#: GRPH-1424: the project's `build.generated_files` rule, `paths` param.
GENERATED_RULE = "build.generated_files"
DEFAULT_GENERATED = tuple(sorted(GENERATED_EXACT)) + GENERATED_PREFIXES
#: GRPH-2610. The command that rewrites generated files on merge or rebase.
SHARED_FILES_RULE = "plan.shared_files"


def _toggle_params(toggle: dict) -> dict:
    params = toggle.get("params")
    if isinstance(params, dict) and "value" in params:
        params = params.get("value")
    return params if isinstance(params, dict) else {}


def _toggle_on(toggle: dict) -> bool:
    """A toggle that does not say `on` is the platform default, which is on."""
    on = toggle.get("on")
    if isinstance(on, dict):
        return bool(on.get("value"))
    if isinstance(on, bool):
        return on
    return True


def _regen_config(client: Graphban | None) -> tuple[str, tuple[str, ...]]:
    """`(generator, generated-file patterns)` for a merge or rebase (GRPH-2610).

    A failed read returns `("", ())`: a read that did not happen never rewrites a file.
    An empty generator does the same, and the conflict stays for a hand-resolve.
    When the generator is set, the patterns are the project's `build.generated_files`
    list when that rule was read and is on — an empty list included, which means the
    project named no generated file (GRPH-2086). A rule that is absent falls back to
    the built-in list. Observing or off skips the project's list: those paths are not
    regenerated.
    """
    allowed = getattr(client, "allowed", None)
    if client is None or not hasattr(client, "call"):
        return "", ()
    if allowed is not None and "get_rule_toggles" not in allowed:
        return "", ()
    try:
        got = client.call("get_rule_toggles")
    except Exception:  # noqa: BLE001 — a failed read must not rewrite files
        return "", ()
    if not isinstance(got, dict):
        return "", ()
    toggles = {t.get("rule_id"): t for t in (got.get("toggles") or []) if isinstance(t, dict)}
    shared = toggles.get(SHARED_FILES_RULE)
    generator = ""
    if isinstance(shared, dict) and not _is_observing(shared) and _toggle_on(shared):
        gen = _toggle_params(shared).get("generator")
        if isinstance(gen, str):
            generator = gen.strip()
    if not generator:
        return "", ()
    generated = toggles.get(GENERATED_RULE)
    if not isinstance(generated, dict):
        return generator, DEFAULT_GENERATED
    if _is_observing(generated) or not _toggle_on(generated):
        return generator, ()
    paths = _toggle_params(generated).get("paths")
    if isinstance(paths, list) and all(isinstance(p, str) for p in paths):
        return generator, tuple(paths)
    return "", ()


def generated_paths(client: Graphban | None) -> tuple[str, ...]:
    """The paths the undeclared-file hold ignores: the project's resolved
    `build.generated_files` rule. When it cannot be read — no client, the server does not
    answer, or the pack does not carry the rule — today's list is used and that is logged."""
    return _generated_rule(client)[0]


def _is_observing(toggle: dict) -> bool:
    return toggle.get("state") == "observing"


def _post_would_have(wave: Wave, client: Graphban | None, items: list[str], rule_id: str,
                     outcome: str, child, reason: str, *, branch: str = "") -> None:
    """GRPH-1778 (P91 D5): an observing supervisor rule applied the pre-rule behaviour; post
    what it would have done, per item, with the branch head. Never fatal. `branch` is the
    branch judged when it is not the child's own (a later batch item's, GRPH-2562)."""
    branch = branch or child.branch
    commit = ""
    wt = getattr(child, "worktree", None)
    if wt:
        commit = _branch_head(Path(wt), branch)
    for item_id in items:
        _observe(wave, client, item_id, "would-have outcome not recorded",
                 kind="rule_would_have", rule_id=rule_id, outcome=outcome,
                 branch=branch, commit=commit or None, reason=reason)


def _generated_rule(client: Graphban | None) -> tuple[tuple[str, ...], bool, str]:
    """(configured paths, whether the rule is observing, why it was not read).

    The third value is "" when the project's list was read. An observing rule was
    read: the third value stays "" and the caller still applies the built-in list,
    because the loosening is not adopted yet. `generated_paths` returns the first
    value, which is the configured list even while observing — the hold must not
    use that alone.
    """
    why = ""
    allowed = getattr(client, "allowed", None)
    if client is None:
        why = "no server client"
    elif allowed is not None and "get_rule_toggles" not in allowed:
        why = "this client may not call get_rule_toggles"
    else:
        try:
            got = client.call("get_rule_toggles")
        except Exception as exc:  # noqa: BLE001 - any failed read falls back, and says so
            got = None
            why = f"get_rule_toggles failed: {exc}"
        else:
            for t in (got or {}).get("toggles") or []:
                if t.get("rule_id") == GENERATED_RULE:
                    params = t.get("params")
                    params = params.get("value") if isinstance(params, dict) and "value" in params else params
                    paths = (params or {}).get("paths") if isinstance(params, dict) else None
                    if isinstance(paths, list) and all(isinstance(x, str) for x in paths):
                        return tuple(paths), _is_observing(t), ""
                    why = f"{GENERATED_RULE} has no readable `paths`"
                    break
            else:
                why = f"{GENERATED_RULE} is not in the server's rule toggles"
    observe.emit("generated_files_rule_unread", detail=f"{why}; using the built-in list")
    return DEFAULT_GENERATED, False, why


def is_generated(path: str, paths: tuple[str, ...] | list[str] | None = None) -> bool:
    """Whether `path` matches an entry of `paths` (default: the built-in list). An entry is an
    exact path, a prefix ending `/`, or a glob (`*`, `**`)."""
    import fnmatch
    for entry in (DEFAULT_GENERATED if paths is None else paths):
        if path == entry or (entry.endswith("/") and path.startswith(entry)):
            return True
        if any(c in entry for c in "*?[") and fnmatch.fnmatchcase(path, entry):
            return True
    return False


def split_generated(files, client: Graphban | None
                    ) -> tuple[list[str], list[str], list[str]]:
    """`(held, allowed, would_have)`: split undeclared `files` by `build.generated_files`.

    The one rule both the PR-time undeclared-file hold (`_undeclared_on`) and the merge
    check (`propose._outside_files`) apply, so the two cannot disagree again (GRPH-3727).
    `allowed` are the files the active list lets through; `held` is everything else.
    An observing project list applies the built-in list instead, and `would_have` names
    what the configured list would have let through (GRPH-1778). A rule that could not be
    read already logs `generated_files_rule_unread` inside `_generated_rule` and uses the
    built-in list.
    """
    configured, observing, _unread = _generated_rule(client)
    active = DEFAULT_GENERATED if observing else configured
    would_have = ([f for f in files if is_generated(f, configured)
                   and not is_generated(f, active)] if observing else [])
    allowed = [f for f in files if is_generated(f, active)]
    held = [f for f in files if not is_generated(f, active)]
    return held, allowed, would_have


def latest_head(repo: Path, orphan, row: dict | None):
    """The orphan, moved to the item's recorded branch when that branch contains it (GRPH-1352).

    A later child may have built on the salvage and pushed; resuming the salvage itself
    would redo its commits. Only a branch that carries the salvage commit replaces it.
    """
    branch = str((row or {}).get("branch") or "").strip()
    if not branch or branch == orphan.branch or not orphan.commit:
        return orphan
    try:
        wt_mod._ensure_local_branch(repo, branch)
    except wt_mod.ResumeFailed:
        return orphan
    if wt_mod.is_ancestor(repo, orphan.commit, wt_mod.branch_rev(repo, branch)):
        return replace(orphan, branch=branch)
    return orphan


def _restore_authored(child, client) -> str:
    """Fill `ever_held` from the ledger when the roster never recorded it (GRPH-1085).

    An older children file has no `ever_held`. The live roster only knows what the child
    holds now, so items it already handed to review are gone from that reading and the
    branch is judged against too few declarations. Those items name this agent as
    `built_by`. That read is the fallback, and only the fallback: a roster that recorded
    the list, even an empty one, is the history and is not second-guessed.

    Returns "" when the history is known. A non-empty string is why it is not, for the
    caller to record — an unreadable authorship must not look like a child that held
    only what it holds now.
    """
    if getattr(child, "ever_held_known", True):
        return ""
    agent = str(getattr(child, "agent_id", None) or "").strip()
    authored, why = _authored_by(client, agent)
    if authored is None:
        return f"ever_held was not in the roster and authorship could not be read ({why})"
    seen = getattr(child, "ever_held", None)
    if not isinstance(seen, list):
        child.ever_held = []
        seen = child.ever_held
    for item_id in authored:
        if item_id not in seen:
            seen.append(item_id)
    child.ever_held_known = True
    return ""


def _authored_by(client, agent_id: str) -> tuple[list[str] | None, str]:
    """Item ids whose `built_by` is `agent_id`, or (None, why that list was not read).

    `[]` means the listing was read and this agent authored nothing in it. None means
    it was not read, or it does not report authorship. A lean page carries no `built_by`,
    and a missing field is not "nobody built this".
    """
    if not agent_id:
        return None, "the adopted child has no agent id"
    if client is None:
        return None, "no client to read items with"
    allowed = getattr(client, "allowed", None)
    if allowed is not None and "search_items" not in allowed:
        return None, "this client may not list items"
    try:
        payload = client.call("search_items", fields="full", limit=10_000)
    except Exception as exc:  # noqa: BLE001 — any failed read is reported, not treated as none
        return None, str(exc) or type(exc).__name__
    if not isinstance(payload, dict):
        return None, "item listing was not a record"
    if payload.get("has_more"):
        return None, "item listing was truncated"
    fields = payload.get("fields")
    if isinstance(fields, list) and "built_by" not in fields:
        return None, "the listing does not report built_by"
    rows = payload.get("results")
    if not isinstance(rows, list):
        return None, "item listing carried no results list"
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or "built_by" not in row:
            return None, "a row did not report built_by"
        if str(row.get("built_by") or "") != agent_id:
            continue
        item_id = str(row.get("id") or "").strip()
        if item_id and item_id not in out:
            out.append(item_id)
    return out, ""


def _branch_items(child) -> list[str]:
    """Every item whose work can be on this child's branch, bound item first (GRPH-1079).

    Not `held_items` alone: that is the roster's LAST non-empty reading. A bound child builds
    X, moves it to `review` (so it no longer holds X), and keeps claiming — at reap it holds
    Y and Z, and X's own files were compared against Y's and Z's declarations and refused.
    So: the seat's bound item, every item the roster ever read it holding, and what it holds
    now. Not live roster holdings either: `_roster` is overwritten after `release_item`, so
    at reap the live view is empty.

    `getattr` because a Child rebuilt by hand may carry only `held_items`. `adopt`
    restores `ever_held` from the roster; a file that predates the field is filled by
    `_restore_authored` before this runs, from items this agent authored.
    """
    ids: list[str] = []
    assigned = getattr(child, "assigned", None)
    if isinstance(assigned, dict):
        ids.append(str(assigned.get("item") or "").strip())
    ids += [str(i) for i in (getattr(child, "ever_held", None) or [])]
    ids += [str(i) for i in (child.held_items or [])]
    out: list[str] = []
    for i in ids:
        if i and i not in out:
            out.append(i)
    return out


def _declared_now(client: Graphban | None, item_id: str) -> tuple[list[str] | None, str]:
    """`item_id`'s touchpoints as the ledger holds them now, or (None, why it could not say).

    `[]` is an answer — the item was read and declares nothing — and None is not, which is the
    whole point of returning both: the caller falls back to the snapshot only on None.
    """
    if client is None:
        return None, "no client to read the item with"
    allowed = getattr(client, "allowed", None)
    if allowed is not None and "get_item_details" not in allowed:
        return None, "this client may not read items"
    try:
        got = client.call("get_item_details", id=item_id)
    except Exception as exc:  # noqa: BLE001 — any failed read falls back, and says so
        return None, str(exc) or type(exc).__name__
    if not isinstance(got, dict):
        return None, "item details were not a record"
    return [str(p) for p in (got.get("touchpoints") or [])], ""


#: What `exit_meaning` says when this supervisor saw an item in `review` whose branch it could
#: not make readable (GRPH-987). A bounce for "not on origin" is not a verdict on the diff, but
#: it is recorded as one against the builder's vendor and model, and the builder's own attempt
#: row is the one place this process can say so.
REVIEW_UNREADABLE = "review unreadable"


def _ids_in_review(client: Graphban | None) -> set[str] | None:
    """Every item id the ledger reads `review`, or None when it could not be asked.

    None is NOT the empty set, and the difference is the whole point: both decide "publish
    nothing" here, but only one is a fact about the board. A supervisor whose client may not
    read items, or whose server stopped answering, would otherwise report a wave in which
    nothing was ever awaiting review.

    `fields="lean"` on purpose. This runs on every watch tick beside `_roster`, and the only
    thing the early publish needs is the id — `until` already reads the full review rows for
    its own purposes and this is not that read.
    """
    if client is None or "search_items" not in client.allowed:
        return None
    try:
        payload = client.call("search_items", status="review", fields="lean", limit=10_000)
    except (NotPermitted, ToolFailed, ServerUnreachable, ProtocolError):
        # All four of `client`'s errors, because this runs on every watch tick: a reply this
        # process cannot parse must cost one observation, not the wave.
        return None
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    return {str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")}


def _salvage_items(child: Child) -> list[str]:
    """The items this child's salvage belongs to, originating item first (GRPH-1053).

    A bound seat's `assigned.item` is the item the seat was minted for. `held_items` is
    what the roster last said, which can be a cluster, empty, or a neighbour's id that
    the seat happened to be holding. The worker branch is that originating item's. The
    others keep the sibling branches `reap_held` already cuts, and they are not renamed
    onto the first one.
    """
    held = [str(i) for i in (child.held_items or []) if i]
    origin = ""
    assigned = child.assigned if isinstance(child.assigned, dict) else None
    if assigned is not None:
        origin = str(assigned.get("item") or "").strip()
    if not origin:
        return held
    return [origin, *[i for i in held if i != origin]]


def _remember_landed_unread(wave: Wave, item: str, reason: str) -> None:
    """One line per wave. A push that could not be checked is not "nothing had landed"."""
    if wave.landed_unmeasured or not reason:
        return
    wave.landed_unmeasured = (
        f"{item}: landed-commit check did not run ({reason})" if item else reason
    )


def _landed_commits(repo: Path, client: Graphban | None,
                    item_id: str) -> tuple[list[str], str]:
    """Commits of `item_id` that are already in the trunk, and why that could not be read.

    `([], "")` is a real answer: the item was read, or there is no trunk to be in, and
    nothing of it has landed. A non-empty reason means the list is not that answer.
    The caller must not hand it to `salvage_push_target` as an empty list. An empty
    list is what an unfetched sha becomes after a read that did happen (`reaches`
    returns None and the sha is left out). A refused read is not that, and treating
    it as one pushes a rework onto the branch a fix already uses.

    Only an evidence entry that carries a `commit` counts. A cut-from note names a sha
    in prose and is not a landed fix. An entry that names a different branch is someone
    else's attestation. A commit this clone has never fetched is not "missing": `reaches`
    returns None and it is left out, so a fresh clone does not divert every salvage.
    """
    if client is None or not item_id:
        return [], ""
    allowed = getattr(client, "allowed", None)
    if allowed is not None and "get_item_details" not in allowed:
        return [], "this client may not read items"
    try:
        got = client.call("get_item_details", id=item_id)
    except NotPermitted:
        return [], "not permitted to read the item"
    except (ToolFailed, ServerUnreachable, ProtocolError) as exc:
        return [], str(exc)
    except Exception as exc:  # noqa: BLE001 — a stand-in client, or a failure this list does not name
        return [], str(exc)
    if not isinstance(got, dict):
        return [], "item details were not a record"
    remote = wt_mod.remote_for(repo)
    trunk = wt_mod.default_ref(repo, remote) if remote else ""
    if not trunk:
        return [], ""
    branch = str(got.get("branch") or "").strip()
    evidence = got.get("evidence") or []
    if not isinstance(evidence, list):
        return [], ""
    seen: list[str] = []
    landed: list[str] = []
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        commit = str(entry.get("commit") or "").strip()
        if not commit or commit in seen:
            continue
        named = str(entry.get("branch") or "").strip()
        if named and branch and named != branch:
            continue
        seen.append(commit)
        if wt_mod.reaches(repo, trunk, commit) is True:
            landed.append(commit)
    return landed, ""


def _push_target(wave: Wave, repo: Path, branch: str, base: str, item: str,
                 client: Graphban | None) -> tuple[str, str]:
    """Where `branch` may be pushed. An empty reason means `branch` itself is safe.

    A refused or unreachable `get_item_details` is not "nothing has landed". Passing
    `landed=[]` in that case is the path an unfetched sha takes, and it is how `up`
    pushed a non-salvage rework onto the branch the fix already uses (GRPH-1053).
    `None` is the other argument: the read did not happen.
    """
    if not item:
        return branch, ""
    landed, unread = _landed_commits(repo, client, item)
    if unread:
        _remember_landed_unread(wave, item, unread)
        target, reason = wt_mod.salvage_push_target(repo, branch, base, None, item=item)
        # In `failures` only when the push was turned aside. An ordinary publish that
        # could not be checked is `LANDED unmeasured` in the report, not a failed wave.
        # The dangerous one — a tip that would move a ref already in the trunk — is
        # both, because that is the push that overwrites a landed fix.
        if reason and wave.landed_unmeasured and wave.landed_unmeasured not in wave.failures:
            wave.failures.append(wave.landed_unmeasured)
        return target, reason
    return wt_mod.salvage_push_target(repo, branch, base, landed, item=item)


def _ids_with_status(client: Graphban | None, status: str) -> set[str] | None:
    """Item ids the ledger reads as `status`, or None when it could not be asked.

    None is not the empty set. The fake that ignores the status argument and always
    returns `review` is filtered here, so a child in review is not treated as done.
    """
    if client is None or "search_items" not in getattr(client, "allowed", ()):
        return None
    try:
        payload = client.call("search_items", status=status, fields="lean", limit=10_000)
    except (NotPermitted, ToolFailed, ServerUnreachable, ProtocolError):
        return None
    except Exception:  # noqa: BLE001 — one unread tick, not a dead wave
        return None
    if not isinstance(payload, dict):
        return None
    rows = payload.get("results") or []
    if not isinstance(rows, list):
        return None
    return {
        str(row["id"]) for row in rows
        if isinstance(row, dict) and row.get("id") and row.get("status") == status
    }


def _stop_landed_children(wave: Wave, children: list[Child],
                          client: Graphban | None) -> None:
    """Stop a running child whose originating item is already `done` (GRPH-1053).

    `review` is not this. The child stays up to publish the revision (GRPH-987) and to
    review other work (PRD-39). A push that would move a branch past a commit already
    in the trunk is refused by the push guard, not by killing the process.

    Unreadable is not "nothing is done". The child is left running and the wave says
    the check did not run.
    """
    running = [child for child in children if child.running]
    if not running:
        return
    done = _ids_with_status(client, "done")
    if done is None:
        _remember_landed_unread(
            wave, "",
            "could not read which items are done, so a child whose fix has landed "
            "was not stopped",
        )
        return
    if not done:
        return
    for child in running:
        ids = _salvage_items(child)
        hit = [i for i in ids if i in done]
        if not hit:
            continue
        stop(child, Reason.ITEM_LANDED)
        wave.failures.append(
            f"{child.branch}: stopped; {hit[0]} is done and a later push would "
            "move its branch"
        )


def _publish_in_review(wave: Wave, children: Sequence[Child],
                       client: Graphban | None) -> None:
    """Push a RUNNING child's branch the moment one of its items reaches `review` (GRPH-987).

    `_publish` runs at reap, and reap runs when the child EXITS. A bound seat does not exit
    when it finishes building: it is told to review other work in the same process (PRD-39
    D-h), so the branch it committed stayed local for the rest of that run while its item sat
    in `review` advertising it. Wave p47f lost exactly that race — `gb/p47f-1` at `63b46358`
    was bounced by a cursor-agent reviewer for "not on origin", and minutes later
    `origin/gb/p47f-1` was the same sha and the reviewer's own clone fetched it fine.

    The item's status is the signal, not the existence of commits. Pushing a branch a child is
    still building would publish half-work; a child says it is done by moving the item, and
    that is what this waits for.

    **A push here is not a proposal.** `_propose` stays at reap because the refusals that
    decide whether a branch may be proposed at all — UNDECLARED files (GRPH-949) and a base
    the trunk has moved past (GRPH-786) — are measured there, and neither measurement exists
    yet. An early push puts the work where a reviewer can read it and asks nobody to merge it.

    Cheap by construction: the ledger is not asked until some running child has a commit beyond
    its base that this wave has not already published, so an idle tick costs two local git calls
    and no network.
    """
    pending = [c for c in children
               if c.running and c.base and c.branch and c.worktree is not None]
    if not pending:
        return
    # GRPH-2562: a batch worker's later items are on branches of their own, and are gated
    # there (`_gate_batch_mates`), never against the first item's branch.
    mates: dict[str, dict[str, str]] = {}
    mates_due = False
    for child in pending:
        try:
            own = _batch_mate_branches(child, _repo_of(child))
        except Exception:  # noqa: BLE001 — an unreadable repo is reported below
            own = {}
        if own:
            mates[child.branch] = own
            mates_due = mates_due or any(
                (head := _branch_head(_repo_of(child), b))
                and wave.review_publish_tried.get(b) != head for b in own.values())
    unpublished = []
    for child in pending:
        try:
            repo = _repo_of(child)
            # Nothing beyond the base is nothing to publish, so it is also nothing to ask the
            # ledger about. Without this gate a wave of freshly cut children read the review
            # queue on every poll interval and found nothing to do with it.
            if not wt_mod.commits_beyond_base(repo, child.branch, child.base):
                continue
            head = _branch_head(repo, child.branch)
        except Exception as exc:  # noqa: BLE001 — reported, never fatal to the watch loop
            _note_once(wave, f"{child.branch}: could not resolve its tree ({exc})")
            continue
        if not head or wave.review_publish_tried.get(child.branch) == head:
            continue
        unpublished.append((child, repo, head))
    if not unpublished and not mates_due:
        return

    in_review = _ids_in_review(client)
    if in_review is None:
        wave.review_unmeasured = ("this supervisor may not read items, or the server did not "
                                  "answer, so an item awaiting review could not be published "
                                  "early")
        return
    if not in_review:
        return

    for child in pending:
        if child.branch in mates:
            _gate_batch_mates(wave, child, _repo_of(child), mates[child.branch],
                              in_review, client)
    for child, repo, head in unpublished:
        own = mates.get(child.branch) or {}
        items = [i for i in (child.held_items or []) if i and i in in_review and i not in own]
        if not items:
            continue
        if _held_for_undeclared(wave, child, repo, items, client):
            # Not marked tried: the builder fixes the branch (or only its declaration, which
            # moves no head) and moves the item to review again, and that is re-judged here.
            continue
        if any([_held_for_block(wave, client, repo, child.branch, i) for i in items]):
            continue  # GRPH-2839. Not marked tried, for the same reason.
        wave.review_publish_tried[child.branch] = head
        origin = _salvage_items(child)
        item = next((i for i in origin if i in items), items[0])
        try:
            target, divert_reason = _push_target(
                wave, repo, child.branch, child.base, item, client)
        except wt_mod.GitError as exc:
            _note_once(wave, f"{child.branch}: not pushed ({exc})")
            wave.review_unreadable[child.branch] = list(items)
            continue
        if divert_reason:
            # The original ref is the one a landed fix already uses. Pushing this tip
            # onto it moves that ref. The rework goes to a side branch, which is not a
            # proposal and does not release the item: a reviewer fetching the original
            # must still see the landed commit.
            try:
                pushed = wt_mod.push_branch(repo, target, child.base)
            except Exception as exc:  # noqa: BLE001 — a failed publish is reported, never fatal
                _note_once(wave, f"{child.branch}: publish on review failed ({exc})")
                wave.review_unreadable[child.branch] = list(items)
                continue
            wave.published[target] = pushed
            wave.diverted[child.branch] = (target, divert_reason)
            if pushed.ok:
                _record_salvage_receipt(
                    wave, client, [item], target, _branch_head(repo, target),
                    reason=divert_reason)
                _note_once(wave, f"{child.branch}: diverted to {target} ({divert_reason})")
            else:
                wave.review_unreadable[child.branch] = list(items)
                if not pushed.skipped:
                    _note_once(wave, f"{child.branch}: {pushed.reason}")
            continue
        capped, owner, later = _first_item_tip(repo, child.branch, child.base, child)
        try:
            if capped:
                pushed = wt_mod.push_commit(repo, capped, child.branch)
            else:
                pushed = wt_mod.push_branch(repo, child.branch, child.base)
                pushed = _move_if_rejected(wave, client, repo, child.branch, item, pushed)
        except Exception as exc:  # noqa: BLE001 — a failed publish is reported, never fatal
            _note_once(wave, f"{child.branch}: publish on review failed ({exc})")
            wave.review_unreadable[child.branch] = list(items)
            continue
        wave.published[pushed.branch if pushed.moved_from else child.branch] = pushed
        if capped:
            _note_once(wave, _capped_line(child.branch, owner, capped, later))
            if pushed.ok and owner not in items:
                # GRPH-1407. What is in review is a LATER item, and its commits are not on
                # this ref — that is the point. Saying "published" would hand its reviewer
                # the first item's diff. Its own branch is cut and proposed at reap.
                wave.review_unreadable[child.branch] = list(items)
                continue
        if pushed.ok:
            wave.published_in_review[child.branch] = head
            wave.review_unreadable.pop(child.branch, None)
            for i in items:
                _note_block_pieces(wave, client, repo, child.branch, i)
            # The release, and only on a real push: `publish_pending` withholds the item from
            # `claim_review` until this lands, so posting it for a branch that did not reach
            # the remote would hand a reviewer exactly the 404 it exists to prevent.
            if client is not None and child.seat_id:
                client.post_attempt(enrolment_id=child.seat_id, branch_published=True)
        else:
            # `skipped` is a real outcome and not a failure — a branch at its base has nothing
            # to publish, and there is no remote is the honest answer where there is none. Both
            # still leave an item in `review` that only this machine can read, which is the
            # exposure worth recording and is not the same claim as a clean publish.
            wave.review_unreadable[child.branch] = list(items)
            if not pushed.skipped:
                _note_once(wave, f"{child.branch}: {pushed.reason}")
            _block_unpushable(client, items, pushed, in_review)


#: How long a running child's committed-but-unpushed head is left before `ls-remote` is asked
#: again (GRPH-2758). A push moves no local ref, so the ask cannot be gated on the head alone;
#: this bounds the polling to one ask per revision per interval instead of one per watch tick.
#: CI takes minutes, so a few seconds of detection latency costs nothing beside the run.
PUSH_PROPOSE_RECHECK_SECONDS = 10.0

#: The default `build.engine_evidence` trigger path. An item whose touchpoints name it is the
#: migration item that cannot move to review without a full Postgres receipt or `suite_green`
#: on its head — the item class the push-proposal exists for (GRPH-2758).
_MIGRATION_TOUCHPOINT = "alembic/versions/"


def _propose_on_push(wave: Wave, children: Sequence[Child], client: Graphban | None,
                     *, base_branch: str = "") -> None:
    """Open a draft PR the moment a RUNNING child's own push lands (GRPH-2758).

    The loop this breaks: a migration item cannot move to review without `suite_green` at its
    head or a full local Postgres receipt; CI runs only on a pull request; and the reap opened
    the PR only when the child EXITED. So a child that pushed and waited watched a CI run that
    could not start until its wall clock, or reran the ~38-minute full suite locally that CI
    would run again on the PR. Each rule was right alone; nothing applied them in order to a
    child still holding its claim.

    Here the child's push is the signal — the branch is on the remote at the child's own head —
    and the draft is opened while the claim is still held, so CI can attest `suite_green` while
    the child waits. Undeclared files are measured before that draft opens, so a branch the
    reap gate would withhold does not start CI. Behind-ness is still classified at reap, and
    the merge gates still guard the landing. The reap path is untouched: a child that never
    pushed is proposed there as before, and a branch this already proposed reads "already
    proposed" at reap rather than opening a sibling.

    Cheap by construction: the remote is not asked until a running child has a commit beyond
    its base that has not been push-proposed, and then at most once per revision per
    `PUSH_PROPOSE_RECHECK_SECONDS`. The ledger is asked only for children whose push landed.

    Each batch item is proposed on the branch it was built on (GRPH-3722). The child's own
    branch is the first item's; a later item is on `_batch_mate_branches` and used to be
    skipped here because only `child.branch` was read, so its head never got a PR and CI
    never ran for it.
    """
    pending = [c for c in children
               if c.running and c.base and c.branch and c.worktree is not None]
    if not pending:
        return
    landed = []
    for child in pending:
        try:
            repo = _repo_of(child)
            own = _batch_mate_branches(child, repo)
        except Exception as exc:  # noqa: BLE001 — reported, never fatal to the watch loop
            _note_once(wave, f"{child.branch}: could not resolve its tree ({exc})")
            continue
        branches = [child.branch]
        for branch in own.values():
            if branch and branch not in branches:
                branches.append(branch)
        for branch in branches:
            try:
                if not wt_mod.commits_beyond_base(repo, branch, child.base):
                    continue
                head = _branch_head(repo, branch)
            except Exception as exc:  # noqa: BLE001 — reported, never fatal to the watch loop
                _note_once(wave, f"{branch}: could not resolve its tree ({exc})")
                continue
            if not head or wave.proposed_on_push.get(branch) == head:
                continue
            asked = wave.push_propose_asked.get(branch)
            if (asked and asked[0] == head
                    and time.monotonic() - asked[1] < PUSH_PROPOSE_RECHECK_SECONDS):
                continue
            try:
                remote = wt_mod.remote_name(repo, branch)
            except Exception:  # noqa: BLE001  # nosec B112 — an unread remote is not a push
                continue
            wave.push_propose_asked[branch] = (head, time.monotonic())
            if not remote.known or not remote.exists:
                continue  # committed but not pushed yet; ask again after the interval
            if not propose_mod.same_commit(remote.sha, head):
                continue  # the remote carries a different head; not this child's push to propose
            landed.append((child, repo, branch, head, own))
    if not landed:
        return
    in_progress = _ids_with_status(client, "in_progress")
    if in_progress is None:
        # A client that cannot read items cannot tell a held claim from a handed-over one.
        # The reap still proposes; nothing here reads an unread board as an empty one.
        return
    for child, repo, branch, head, own in landed:
        items = _push_propose_items(child, branch, own, in_progress)
        if not items:
            continue
        if not propose_mod.opens_prs(wave.capabilities):
            wave.pr_handoff[branch] = propose_mod.NO_GH_HANDOFF
            continue
        if _undeclared_before_push_propose(wave, child, repo, client,
                                           branch=branch, items=items):
            # The child is still building and may still declare. Opening the draft now
            # would hand CI a branch the reap gate would have withheld (GRPH-949).
            continue
        if any(block_unfinished(client, repo, branch, i) for i in items):
            # GRPH-2839. A block gets its PR when every piece is done, not at its first push.
            # Asked again after the recheck interval; the reap says it out loud.
            continue
        if _behind_before_push_propose(wave, child, repo, client, branch=branch):
            # An earlier attempt was refused for being behind, and this head is not clear of
            # it yet. Its child holds the claim and is resolving it: a send-back now would
            # take that claim away. The reap classifies the branch again and says so.
            continue
        base = proposal_base(branch, base_branch)
        propose_branch(wave, repo, branch, items, client=client, base_override=base)
        got = wave.proposed.get(branch)
        if got is not None and got.url:
            first = wave.proposed_on_push.get(branch) != head
            wave.proposed_on_push[branch] = head
            if first:
                _note_push_ci_wait(wave, client, items, branch, head)


def _push_propose_items(child: Child, branch: str, own: dict[str, str],
                        in_progress: set[str]) -> list[str]:
    """The in-progress items that belong on `branch` for push-proposal (GRPH-3722).

    The child's branch is the first item's: batch mates are kept out of it (GRPH-2644).
    A mate's branch carries that mate alone. A batch child's roster reading can name only
    the seat it matched, so the batch item list is an operand too: otherwise the item whose
    branch was pushed is invisible when its seat is not the one the roster lists.
    """
    held = [str(i) for i in (child.held_items or []) if i]
    if branch == child.branch:
        batch_items = [str(i) for i, _ in tuple(getattr(child, "batch", None) or ()) if i]
        candidates = list(dict.fromkeys([*batch_items, *held]))
        mates = set(own)
        return [i for i in candidates if i in in_progress and i not in mates]
    return [i for i, b in own.items() if b == branch and i in in_progress]


def _behind_before_push_propose(wave: Wave, child: Child, repo: Path,
                                client: Graphban | None, *, branch: str = "") -> bool:
    """Whether an earlier attempt's behind finding still holds a running child's push (GRPH-2839).

    A resumed branch is on the remote the moment its child starts, so the push-propose runs
    before the child has done anything, with whatever the last attempt's reap recorded. Only
    a branch with such a finding is measured again; a first push stays classified at reap.
    Counted from the trunk commit the branch holds now (`own_base`), so a merge the child
    made itself clears it. A branch that needs the trunk merged in waits for the reap, since
    the child is still writing this tree.
    """
    branch = branch or child.branch
    if branch not in wave.stale:
        return False
    tree = Worktree(path=child.worktree, branch=branch, repo=repo, base=child.base)
    _note_staleness(wave, replace(tree, base=tp_mod.own_base(tree)), client)
    return branch in wave.stale and branch not in wave.behind_clean


def _undeclared_before_push_propose(wave: Wave, child: Child, repo: Path,
                                    client: Graphban | None, *, branch: str = "",
                                    items: list[str] | None = None) -> bool:
    """Whether a running child's pushed branch changed a file nobody declared (GRPH-2758).

    Measured here, against the declaration as it stands now, because `propose_branch`
    only refuses undeclared files that a prior measurement recorded. Opening the draft
    without that measurement would start CI on a branch the reap gate exists to withhold.
    A live worktree is not merged with the trunk here: the child is still writing it.

    A batch mate's branch is measured and compared with that item's declaration alone
    (GRPH-3722), exactly as `_gate_batch_mates` does for the running gate.
    """
    branch = branch or child.branch
    tree = Worktree(path=child.worktree, branch=branch, repo=repo, base=child.base)
    try:
        measured = _measure(wave, tree)
    except (ValueError, OSError) as exc:
        _note_once(wave, f"{branch}: touchpoints not measured before push-propose ({exc})")
        return True  # unread is not a clean declaration
    if branch == child.branch:
        wave.touched[branch] = tp_mod.including_stream(
            child.adapter, measured, child.stdout_text())
        _note_touchpoints(wave, child, client)
        missing = wave.undeclared.get(branch) or []
    else:
        wave.touched[branch] = measured
        wave.undeclared.pop(branch, None)
        declared: list[str] = []
        for item_id in (items or []):
            now, why = _declared_now(client, item_id)
            if now is None:
                wave.declared_unread[branch] = f"{item_id}: {why}"
                now = list(wave.declared.get(item_id) or [])
            declared += now
        missing = (_undeclared_on(wave, client, child, branch, measured, declared, items or [])
                   if declared else [])
    if not missing:
        return False
    return _undeclared_mode(client) != "warn"


def _note_push_ci_wait(wave: Wave, client: Graphban | None, items: list[str],
                       branch: str, head: str) -> None:
    """Tell a migration item's builder that CI is running on its pushed head (GRPH-2758).

    The child that pushed is waiting on `suite_green`; without this it cannot tell a run that
    is coming from one that will never start, and the observed failure was rerunning the full
    suite locally to satisfy `build.engine_evidence`. The note says the draft is open, CI is
    running on this head, and the wait is the receipt — not a local rerun.

    Posted through `update_item` where the client holds it (the drain's planner); a pure
    supervisor client still records the `pr_opened` receipt via `propose_branch`, and the
    delegation brief already names CI's `suite_green` as the Postgres proof. Only migration
    items are told to wait: they are the class `build.engine_evidence` gates, and the advice
    would be wrong for an `agent_full` item whose proof is its own local runs.
    """
    if client is None or "update_item" not in getattr(client, "allowed", ()):
        return
    for item_id in items:
        try:
            row = client.call("get_item_details", id=item_id)
        except (ToolFailed, NotPermitted, ServerUnreachable):
            continue
        touchpoints = (row or {}).get("touchpoints") or []
        if not any(_MIGRATION_TOUCHPOINT in (t or "") for t in touchpoints):
            continue
        note = (f"gbfleet: draft PR opened for `{branch}` at {head[:12]} while you hold the "
                "claim; CI is running on this head. Wait for suite_green here rather than "
                "running the full suite locally — the claim is kept while CI reports.")
        try:
            client.call("update_item", id=item_id,
                        evidence=[{"kind": "note", "detail": note}])
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            wave.failures.append(f"{branch}: CI-wait note not recorded on {item_id} ({exc})")


def _batch_mates(child) -> set[str]:
    """The LATER items of a batch child — each is built on a branch of its own (GRPH-2644).

    None of them is judged on the child's branch, which is the FIRST item's: their work is
    not on it, so its gate, its proposal and its merge-main are not theirs to answer for.
    Empty for a child that is not a batch. The branch each is built on is `_batch_mate_branches`.
    """
    return {str(i) for i, _ in tuple(getattr(child, "batch", None) or ())[1:] if i}


def _batch_mate_branches(child, repo: Path) -> dict[str, str]:
    """Each LATER item of a batch child -> the branch it is built on (GRPH-2562).

    A batch worker is known to the supervisor by its first item, so `child.branch` is that
    item's. Every later item was cut its own branch off it (`worktree.cut_batch_branches`):
    `item_branch(child.branch, item)`, or the next free `-N` name when that one was checked
    out elsewhere. The canonical ref still exists in that case — another worktree holds it —
    so a name another checkout holds is not this worker's. The local refs are read for the
    name actually cut; when none is free the canonical name is returned, which is the one
    the worker was told to cut.
    Empty for a child that is not a batch.
    """
    later = [str(i) for i, _ in tuple(getattr(child, "batch", None) or ())[1:] if i]
    if not later or not child.branch:
        return {}
    try:
        refs = wt_mod._git(repo, "for-each-ref", "--format=%(refname:short)",
                           f"refs/heads/{child.branch}{wt_mod.ITEM_BRANCH_SEP}*").split()
    except Exception:  # noqa: BLE001 — unreadable refs fall back to the canonical names
        refs = []
    out: dict[str, str] = {}
    for item in later:
        want = wt_mod.item_branch(child.branch, item)
        # The canonical name, when this worker can use it. One another checkout holds was
        # left alone by `cut_batch_branches`, which cut `<want>-N` instead.
        if want in refs and _branch_free_for(repo, child, want):
            out[item] = want
            continue
        cut = sorted(
            r for r in refs
            if r != want and wt_mod.batch_item_on(child.branch, r) == item
            and _branch_free_for(repo, child, r))
        out[item] = cut[0] if cut else want
    return out


def _branch_free_for(repo: Path, child, name: str) -> bool:
    """True when `name` is not checked out in a worktree other than this child's.

    `cut_batch_branches` will not send a worker onto a branch another checkout holds, and
    cuts `<name>-N` instead. That held ref is still in `for-each-ref`, so treating "the
    ref exists" as "this is the branch" records the later item on somebody else's checkout.
    Unreadable worktree state does not hide a name: the caller then keeps the canonical one.
    """
    try:
        holder = wt_mod.worktree_holding(repo, name)
    except Exception:  # noqa: BLE001 — an unreadable list must not drop the canonical name
        return True
    if holder is None:
        return True
    wt = getattr(child, "worktree", None)
    if wt is None:
        return False
    try:
        return holder.resolve() == Path(wt).resolve()
    except OSError:
        return False


def _gate_batch_mates(wave: Wave, child: Child, repo: Path, own: dict[str, str],
                      in_review: set[str], client: Graphban | None) -> None:
    """The touchpoint gate for a batch child's later items in `review`, each on ITS branch.

    GRPH-2562. The gate used to run on the child's own branch — the first item's — for every
    item the child held, so a later item was held for files only the first item changed,
    and the `undeclared_held` it posted pointed the item's `branch` at the first item's.
    No PR opened for the later item's own branch and the drain waited on nothing.

    Here each later item's branch is measured on its own and compared with that item's
    declaration alone. A refusal is posted on that item with ITS branch. A pass pushes that
    branch (`_push_batch_mate`, GRPH-3623): `_publish` pushes only the first item's, so a
    rework of a later item that already had a PR never left the clone. Opening the PR stays
    with the drain (`until_merge._pr_opened`).
    """
    mode, observing = _undeclared_rule(client)
    for item, branch in own.items():
        if item not in in_review:
            continue
        head = _branch_head(repo, branch)
        if not head or wave.review_publish_tried.get(branch) == head:
            continue
        tree = Worktree(path=child.worktree, branch=branch, repo=repo, base=child.base)
        try:
            measured = _measure(wave, tree)
        except (ValueError, OSError) as exc:
            _note_once(wave, f"{branch}: touchpoints not measured before review ({exc})")
            continue
        wave.touched[branch] = measured
        wave.undeclared.pop(branch, None)
        declared, why = _declared_now(client, item)
        if declared is None:
            wave.declared_unread[branch] = f"{item}: {why}"
            declared = list(wave.declared.get(item) or [])
        missing = (_undeclared_on(wave, client, child, branch, measured, declared, [item])
                   if declared else [])
        if missing and observing:
            if mode == "hold":
                _post_would_have(wave, client, [item], UNDECLARED_RULE, "would_hold",
                                 child, "would have held: " + _shown(missing), branch=branch)
            missing = []
        if missing and _undeclared_mode(client) != "warn":
            # Not marked tried: the builder fixes the branch and moves the item again.
            _hold_undeclared(wave, client, [item], branch, missing, in_review={item})
            continue
        if _held_for_block(wave, client, repo, branch, item):
            continue  # Not marked tried, as in `_publish_in_review`.
        wave.review_publish_tried[branch] = head
        _push_batch_mate(wave, client, repo, branch, child.base, item, in_review)


def _push_batch_mate(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                     base: str, item: str, in_review: set[str]) -> None:
    """Push a later batch item's own branch once it is in `review` (GRPH-3623).

    Never forced. A branch the remote refuses is named on its item, not moved to a free
    name: the item's PR is on this name.
    """
    try:
        target, divert_reason = _push_target(wave, repo, branch, base, item, client)
        pushed = wt_mod.push_branch(repo, target, base)
    except Exception as exc:  # noqa: BLE001 — a failed publish is reported, never fatal
        _note_once(wave, f"{branch}: publish on review failed ({exc})")
        wave.review_unreadable[branch] = [item]
        return
    wave.published[target] = pushed
    if divert_reason:
        wave.diverted[branch] = (target, divert_reason)
        _note_once(wave, f"{branch}: diverted to {target} ({divert_reason})")
        if pushed.ok:
            _record_salvage_receipt(wave, client, [item], target, _branch_head(repo, target),
                                    reason=divert_reason)
            return
    if pushed.ok:
        wave.review_unreadable.pop(branch, None)
        return
    if pushed.skipped:
        return
    wave.review_unreadable[branch] = [item]
    _note_once(wave, f"{branch}: {pushed.reason}")
    _observe(wave, client, item, "unpushed branch not recorded", kind="unpushed",
             branch=branch, reason=pushed.reason)
    _block_unpushable(client, [item], pushed, in_review)


def _gate_reaped_mates(wave: Wave, child: Child, repo: Path, own: dict[str, str],
                       client: Graphban | None) -> None:
    """Gate a batch child's later items on their OWN branches at reap (GRPH-2644).

    The running gate (`_publish_in_review` → `_gate_batch_mates`) only runs while the child is
    alive. A mate that reached `review` as the worker exited would otherwise never be gated on
    its own branch, and the lead's gate is not its gate. Each mate in review is measured on its
    own branch against its own declaration, exactly as the running gate does: a pass posts
    nothing, a stray file is held on that mate's branch — never on the first item's. A head the
    running gate already judged is skipped (`review_publish_tried`), so this is idempotent.
    """
    if not own:
        return
    in_review = _ids_in_review(client)
    if in_review is None:
        return
    _gate_batch_mates(wave, child, repo, own, in_review, client)


def _move_if_rejected(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                      item: str, pushed: wt_mod.Pushed) -> wt_mod.Pushed:
    """A push the remote refused as non-fast-forward goes out under a free name (GRPH-2479).

    The name on the remote carries another item's commits — two drains in separate clones
    cut the same `gb/<wave>-N`, and the other pushed first. Forcing would destroy that
    item's work, and blocking the item for a person stranded GRPH-2455 for hours. So the
    tip is pushed under `move_to_free_name`'s name and the item's branch is pointed there
    (`kind="moved"`), and the wave goes on. Anything that is not a rejection, or a move
    that itself failed, is returned as it was and reported the old way.
    """
    if not (pushed.rejected and item):
        return pushed
    try:
        moved = wt_mod.move_to_free_name(repo, branch, item)
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        _note_once(wave, f"{branch}: {pushed.reason}; moving it to a free name failed ({exc})")
        return pushed
    if not moved.ok:
        _note_once(wave, f"{branch}: {pushed.reason}; moving it to a free name failed: "
                         f"{moved.reason}")
        return pushed
    wave.moved[branch] = moved.branch
    reason = (f"{branch} on {moved.remote} carries another item's commits (the push was "
              f"refused as non-fast-forward); pushed as {moved.branch}")
    observe.emit("branch_moved", item=item, branch=branch, detail=f"{item}: {reason}")
    _observe(wave, client, item, "branch move not recorded", kind="moved",
             branch=moved.branch, commit=_branch_head(repo, moved.branch) or None,
             reason=reason)
    return moved


def _block_unpushable(client: Graphban | None, items: Sequence[str], pushed: wt_mod.Pushed,
                      in_review: set[str] | None = None) -> None:
    """Block items in review whose push the token may never make (GRPH-2824).

    `until` does this for a review row with no PR. A rework whose item already has one is
    not on that path: its new head stays local and the row waits on CI for ever. Only an
    item the ledger reads `review` is touched, and only by a client that may write it.
    """
    if (client is None or pushed.ok or not wt_mod.needs_workflow_scope(pushed.reason)
            or "update_item" not in (getattr(client, "allowed", None) or frozenset())):
        return
    from .until_merge import block_unpushable
    if in_review is None:
        in_review = _ids_in_review(client) or set()
    for item in items:
        if item in in_review:
            block_unpushable(client, item, pushed.branch, pushed.reason)


def _first_item_tip(repo: Path, branch: str, base: str,
                    child: Child) -> tuple[str, str, list[str]]:
    """`(sha, owner, later)` when `branch` carries more than one item's commits (GRPH-1407).

    `sha` is the last commit of the leading run that belongs to `owner`. The shared branch
    is the first item's: its `branch` field names it and its reviewer reads it. Pushing the
    tip would put the next item's commits under that name — the p59h reviewer bounced
    GRPH-1359 for exactly that. `("", "", [])` when the branch is one item's, or the
    history cannot be read, and the branch is pushed as it is.
    """
    if not base:
        return "", "", []
    try:
        owner, last, later = wt_mod.first_item_run(repo, branch, base, _branch_items(child))
    except Exception:  # noqa: BLE001 — unreadable history pushes as before
        return "", "", []
    if not (owner and last and later):
        return "", "", []
    return last, owner, later


def _capped_line(branch: str, owner: str, sha: str, later: list[str]) -> str:
    return (f"{branch}: carries commits for {owner} and {', '.join(later)}; pushed only "
            f"{owner}'s ({sha[:12]}), the rest go on a branch per item at reap")


def _note_once(wave: Wave, line: str) -> None:
    """Append a failure line unless this BRANCH already has one.

    Deduped per branch rather than per message, and that is a deliberate loss: the watch tick
    runs every poll interval and these conditions do not change between ticks, so an unguarded
    append turns one refused push into a page of identical FAILED lines — which is how the real
    failure beside them gets buried. `_note_lease_moved` dedupes per item for the same reason.
    A second, different complaint about one branch's publish waits for the report.
    """
    branch = line.split(":", 1)[0]
    if any(f.startswith(f"{branch}:") for f in wave.failures):
        return
    wave.failures.append(line)


def _publish(wave: Wave, tree: Worktree, *, client: Graphban | None = None,
             child: Child | None = None, propose_prs: bool = True,
             base_branch: str = "") -> str:
    """Put the child's branch where the reviewer can read it (GRPH-750).

    Returns the ref that was pushed — `tree.branch`, or a side branch when pushing the
    original would move a commit that is already in the trunk (GRPH-1053). "" when the
    push did not happen. The caller receipts a salvage onto that ref, not onto every
    item the child held.

    A step AFTER the reap rather than part of salvage. Salvage commits, which the supervisor
    owes the work; this reaches outside the machine, which is a different kind of act and is
    reported separately.

    Found by re-walking PRD-38 criterion 17 after #639: the child's work was committed at
    `6df78dc7` on its branch and the reviewer still bounced it — correctly — because that
    branch existed only in the checkout the supervisor ran against. Nothing in this package
    had ever run `git push`. On one machine that is invisible; with a reviewer on another
    machine reading the remote, the PRD-17 D3 handoff pointed somewhere it could not reach.
    """
    # Takes the `Worktree`, not the Child, because the reap has already REMOVED the
    # directory by the time this runs — resolving the repo from a path that no longer
    # exists is how the first version of this failed every wave.
    target = tree.branch
    # Computed from the child's branch, before a rejected push renames it.
    # A backport seat is proposed into stable. Every other branch keeps the
    # wave base, and the call below still passes that name: the integration
    # --base pin reads `base_override=base_branch`.
    base_branch = proposal_base(tree.branch, base_branch)
    divert_reason = ""
    item = ""
    if child is not None:
        ids = _salvage_items(child)
        item = ids[0] if ids else ""
    if item:
        try:
            target, divert_reason = _push_target(
                wave, tree.repo, tree.branch, tree.base, item, client)
        except wt_mod.GitError as exc:
            wave.failures.append(f"{tree.branch}: not pushed ({exc})")
            return ""
    capped, owner, later = ("", "", [])
    if not divert_reason and child is not None:
        capped, owner, later = _first_item_tip(tree.repo, tree.branch, tree.base, child)
    try:
        if capped:
            pushed = wt_mod.push_commit(tree.repo, capped, target)
        else:
            pushed = wt_mod.push_branch(tree.repo, target, tree.base)
            if not divert_reason:
                pushed = _move_if_rejected(wave, client, tree.repo, target, item, pushed)
    except Exception as exc:  # noqa: BLE001 — a failed publish is reported, never fatal
        wave.failures.append(f"{target}: publish failed ({exc})")
        return ""
    if pushed.moved_from:
        # GRPH-2479. The PR, the published receipt and the return all name the new ref:
        # the old one is another item's.
        target = pushed.branch
        tree = replace(tree, branch=target)
    if capped:
        wave.failures.append(_capped_line(target, owner, capped, later))
    wave.published[target] = pushed
    if not pushed.ok and not pushed.skipped:
        wave.failures.append(f"{target}: {pushed.reason}")
        _block_unpushable(client, [item] if item else [], pushed)
    # A diverted push is not the branch the seat advertised, and it is not a PR. Saying
    # "published" about the original ref would hand a reviewer a tip that moved past the
    # fix, which is the push this guard exists to refuse.
    if divert_reason:
        wave.diverted[tree.branch] = (target, divert_reason)
        wave.failures.append(f"{tree.branch}: diverted to {target} ({divert_reason})")
        if propose_prs and item:
            _record_salvage_receipt(
                wave, client, [item], target, _branch_head(tree.repo, target),
                reason=divert_reason)
        return target
    # GRPH-754: tell the server the work is now readable. Until this lands the server withholds
    # the item from `claim_review`, so a reviewer can no longer be handed an item whose branch
    # it will fetch a 404 for — measured on the deployed instance, twice. Only on a real push:
    # saying "published" about a branch that skipped would re-open the window it closes.
    if pushed.ok and client is not None and child is not None and child.seat_id:
        client.post_attempt(enrolment_id=child.seat_id, branch_published=True)
    if pushed.ok and propose_prs:
        # GRPH-2599. The call. A measured list without `gh` still pushed, above.
        # Opening the PR is the next host of this record that declares `gh`.
        if not propose_mod.opens_prs(wave.capabilities):
            wave.pr_handoff[target] = propose_mod.NO_GH_HANDOFF
        else:
            _propose(wave, tree, client=client, child=child, base_override=base_branch)
    return target if pushed.ok else ""


def _propose(wave: Wave, tree: Worktree, *, client: Graphban | None,
             child: Child | None, base_override: str = "") -> None:
    """Open a draft PR for the branch just published (GRPH-804).

    The other half of "done does not mean merged". GRPH-798 HOLDS an item whose dependency is
    not in the base; nothing made that hold clear, because nothing proposed the merge. On the
    reported wave the item that reached `done` had no PR while the one that only reached
    `review` did — the more complete item was the one that went missing.

    After the push and never instead of it. A PR for a branch that is not on the remote is a
    PR for nothing, and the push is the step that can actually fail.
    """
    propose_branch(wave, tree.repo, tree.branch, _proposal_items(tree, child),
                   client=client, base_override=base_override)


def _proposal_items(tree: Worktree, child: Child | None) -> list[str]:
    """The items this branch is proposed for: every one a commit on it names (GRPH-1407).

    `held_items` alone is the roster's LAST reading. A bound worker that built A, moved A to
    review and then built B on the same branch holds only B at reap, and the branch was
    proposed as B's: one PR titled for B carrying A's files. Every item the child ever held
    and a commit names goes in, so `propose_branch` splits the branch one PR per item. An
    item it held and never committed for stays out — `split_by_item` would refuse the whole
    branch for it.

    One named is enough (GRPH-1657). A bound child built GRPH-1562, then was handed GRPH-933
    by `claim_next` and released it unbuilt; at reap `held_items` was [GRPH-933], and the
    branch was proposed for an item it carries nothing for and withheld as "carries commits
    for GRPH-1562". With none named, the old reading stands, and the single-item gate in
    `propose_branch` refuses a branch carrying another item's commits.
    """
    # A batch's later items are proposed on their own branches, never on this one (GRPH-2644):
    # keeping them out of the fallback too, so a lead whose commits name no item does not
    # propose — and so hold or merge-main — a mate on the lead's branch for the lead's files.
    mates = _batch_mates(child) if child is not None else set()
    held = [i for i in ((child.held_items if child else []) or []) if i and i not in mates]
    if child is None or not tree.base:
        return held
    known = [i for i in _branch_items(child) if i not in mates]
    named: list[str] = []
    for _sha, ids in wt_mod.attributed_commits(tree.repo, tree.branch, tree.base, known):
        named += [i for i in ids if i in known and i not in named]
    if named:
        return [i for i in known if i in named]
    return held


def _branch_head(repo: Path, branch: str) -> str:
    try:
        return wt_mod._git(repo, "rev-parse", branch).strip()
    except Exception:  # noqa: BLE001 — receipt is best-effort
        return ""


def _observe(wave: Wave, client: Graphban | None, item_id: str, failure: str,
             **payload) -> None:
    """Post one fact to the observations route (GRPH-975). Never fatal.

    The supervisor client may not call `update_item` (PRD-22 §4). These receipts used to,
    and every wave logged `not recorded` while `sign_off` reported the base uncompared.
    `post_observation` raises on a refusal — telemetry's post swallows one, and a swallowed
    base is the defect — so this except is what puts the reason on the wave. There is no
    fallback call: a fallback would be the forbidden tool, and the test that drives the
    real client would stay green while production kept failing.
    """
    if client is None or not item_id:
        return
    try:
        client.post_observation(item_id=item_id, **payload)
    except Exception as exc:  # noqa: BLE001 — a wave is not broken by a missing receipt
        note_refused(wave, item_id, failure, exc)


def _record_salvage_receipt(wave: Wave, client: Graphban | None, items: list[str],
                            branch: str, commit: str, *, reason: str = "") -> None:
    """Name the salvage on the item without opening a PR (GRPH-926).

    GRPH-830 still holds: the work must be findable from the item. A `/pull/` URL was
    the wrong receipt — those drafts were mergeable and titled `WIP: salvaged by gbfleet`.
    `reason` is set when the push went to a side branch so the original ref was not moved.

    The server composes the note. This sends the branch, the commit and the reason.
    """
    if client is None or not items:
        return
    for item_id in items:
        _observe(wave, client, item_id, "salvage not recorded",
                 kind="salvage", branch=branch, commit=commit or None,
                 reason=reason or None)


def _record_resume_merge(wave: Wave, client, item_id: str | None, tree: Worktree) -> None:
    """Evidence note: main merged into a resumed branch, or why it was not (GRPH-1440)."""
    if tree.behind_conflicts:
        note = (f"{tree.branch} is behind {tree.behind_ref} with conflicts in "
                f"{_shown(tree.behind_conflicts)}; not merged, the child resolves them first")
    elif tree.merged_ref:
        note = (f"merged {tree.merged_ref}@{tree.merged_ref_sha[:12]} into {tree.branch} "
                "before resuming")
    else:
        return
    if client is None or not item_id:
        return
    head = _branch_head(tree.repo, tree.branch) if tree.merged_ref else ""
    _observe(wave, client, item_id, "resume merge not recorded",
             kind="merged_trunk", branch=tree.branch, reason=note, commit=head or None)


def _record_cut_from(wave: Wave, client, item_id: str | None, branch: str, base: str,
                     *, repo: Path | str | None = None) -> None:
    """Tell the ledger which commit this branch started at (GRPH-970).

    The one fact about a child that the child is the worst possible source for. A reviewer
    that attests the base of its own branch has vouched for a tree containing none of the
    item's work, and on the p47-ui wave one did exactly that: GRPH-954 reached `done` on a
    sign_off naming `7ea90ebe`, its own base, with every gate predicate passing and no commit
    for the item on any ref. `sign_off` refuses that now — but only if somebody recorded the
    base, and only the supervisor that cut the tree knows it.

    A NOTE, and not the attestation it wants to be. Writing `kind: attestation` needs the
    `gate` scope, and a supervisor runs on whatever `GBFLEET_API_KEY` holds — `["read",
    "write"]` on every wave measured here. The attestation would have been refused, the
    wave would have logged a failure nobody reads, and the gate would have found no base
    and reported "not compared" for ever. The server writes the note from the facts posted
    here (`fleet.record_observation`); this client still may not call `update_item`.
    `items.CUT_FROM_MARKER` is the other half of the pair.

    Never fatal. A wave is not broken by a missing receipt — but unlike the salvage note, the
    absence is visible: `sign_off` reports that no base was compared rather than passing
    silently, so a lost receipt degrades to the old behaviour and says so.

    The note says "carries none of this item's work" only when the branch head IS the
    base (GRPH-2832). A resumed branch holds commits beyond it, and on GRPH-2823 those were
    another item's while the note said the opposite. Those commits go in `reason`, and the
    server names them in the note instead. The base stays the base either way: `sign_off`
    still refuses to attest it.
    """
    if client is None or not item_id or not base:
        return
    beyond = _commits_beyond(repo, branch, base, item_id) if repo is not None else []
    extra = {"reason": wt_mod.describe_commits(beyond, limit=8)} if beyond else {}
    _observe(wave, client, item_id, "base not recorded",
             kind="cut_from", branch=branch, base=base, **extra)


def _commits_beyond(repo: Path | str, branch: str, base: str,
                    item: str) -> list[tuple[str, list[str]]]:
    """`[(sha, ids)]` on `branch`'s first-parent line beyond `base`, oldest first.

    The ids are read with `item`'s project tag; a commit naming none still counts. `[]`
    when the head is the base, or when the history cannot be read.
    """
    try:
        rows = wt_mod.attributed_commits(repo, branch, base, [item])
        if rows:
            return rows
        # No project tag on `item` reads nothing above; the commits are still beyond it.
        out = wt_mod._git(repo, "rev-list", "--first-parent", "--reverse",
                          f"{base}..{branch}", check=False)
    except (OSError, wt_mod.GitError):
        return []
    return [(sha, []) for sha in out.split() if sha]


UNDECLARED_RULE = "build.undeclared_files"


def _undeclared_rule(client: Graphban | None) -> tuple[str, bool]:
    """(configured mode, whether the rule is observing). Anything unreadable — no client, a
    client not allowed the tool, a server without the rule — is `hold`, not observing."""
    if client is None:
        return "hold", False
    try:
        got = client.call("get_rule_toggles")
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return "hold", False
    for t in (got or {}).get("toggles") or []:
        if t.get("rule_id") == UNDECLARED_RULE:
            params = t.get("params")
            value = params.get("value") if isinstance(params, dict) else None
            mode = (value or {}).get("mode") if isinstance(value, dict) else None
            return ("warn" if mode == "warn" else "hold"), _is_observing(t)
    return "hold", False


def _undeclared_mode(client: Graphban | None) -> str:
    """The project's `build.undeclared_files` mode (GRPH-1425): `hold` or `warn`. Anything
    unreadable — no client, a client not allowed the tool, a server without the rule — is
    `hold`, today's behaviour: a hold is never loosened by not knowing. While the rule is
    observing (GRPH-1778) it holds nothing, so it reads `warn`."""
    mode, observing = _undeclared_rule(client)
    return "warn" if observing else mode


def _refuse_proposal(wave: Wave, branch: str, *, undeclared_mode: str = "hold") -> str:
    """Why this branch must not be proposed as a PR, or "" (GRPH-949, GRPH-1087).

    UNDECLARED and BEHIND were recorded and printed and never acted on, so one wave proposed
    a branch that changed nine undeclared files (App.tsx among them) and another three
    commits behind the trunk. A PR is a request to merge; asking for one on a branch whose
    partition was wrong hands the reviewer a question the supervisor already had the answer
    to. Rebasing is not the supervisor's call.

    Being behind is not itself that answer (GRPH-1087). A trunk that landed unrelated
    commits during the build merges clean and shares no files, and refusing it made the
    guard mostly refuse work that needed no rebase. Refuse the behind-ness only when
    `_classify_behind` recorded a block, or when staleness was recorded and nobody
    classified it — an unclassified stale mark is not a clean merge.
    """
    reasons = []
    missing = wave.undeclared.get(branch) or []
    if missing and undeclared_mode != "warn":
        shown = ", ".join(missing[:5]) + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else "")
        reasons.append(f"changed file(s) outside every declared touchpoint: {shown}"
                       f"{_from_base(wave, branch)} "
                       "(declare them with update_item(touchpoints=[...]) and a note; "
                       "`gbfleet check-touchpoints` runs this gate before the child exits)")
    stale = wave.stale.get(branch)
    if stale and branch not in wave.behind_clean:
        block = wave.behind_block.get(branch)
        if block:
            reasons.append(block)
        else:
            behind, ref = stale
            reasons.append(f"{behind} commit(s) behind {ref}; rebase before proposing")
    return "; ".join(reasons)


def propose_branch(wave: Wave, repo: Path, branch: str, items: list[str], *,
                   client: Graphban | None,
                   base_override: str = "") -> None:
    """The branch, the items it served, and a draft PR joining them.

    Split out of `_propose` for the salvage path (GRPH-830), which has a repo, a branch and a
    list of items but no `Worktree` — by the time a takeover runs, the tree is gone — and no
    `Child`, because the process it belonged to is dead.

    `base_override` (GRPH-847) targets the PR at a non-default base (e.g. an integration
    branch for stacked slices). Empty means the remote's default ref.

    A salvage subject is not proposed (GRPH-926). Push already happened; the item gets a
    note naming the commit. Opening a PR here is how `WIP: salvaged by gbfleet` drafts
    became mergeable.
    """
    remote = wt_mod.remote_for(repo)
    base = base_override or (wt_mod.default_ref(repo, remote) if remote else "")
    subj = propose_mod.subject(repo, branch, base)
    if wt_mod.is_salvage_subject(subj):
        wave.proposed[branch] = propose_mod.Proposed(
            branch=branch, skipped=True,
            reason="salvage commit is not proposed as a PR")
        for n, item in enumerate(items):
            # GRPH-948: every item after the first was salvaged onto a branch of its own by
            # `reap_held`, and that is the branch its receipt names and its resume reads.
            own = wt_mod.item_branch(branch, item)
            if n and wt_mod.branch_exists(repo, own):
                _publish_item_branch(wave, repo, own, base)
            else:
                own = branch
            _record_salvage_receipt(wave, client, [item], own, _branch_head(repo, own))
        return
    # GRPH-1022: the tip is not the whole branch. A resumed worktree's real commit on top of
    # another item's salvage reads clean above; judged commit by commit it does not.
    buried = wt_mod.salvage_refusal(wt_mod.branch_history(repo, branch, base, items), items)
    if buried:
        wave.proposed[branch] = propose_mod.Proposed(branch=branch, skipped=True, reason=buried)
        wave.unproposed[branch] = buried
        wave.failures.append(f"{branch}: not proposed — {buried}")
        _record_withheld(wave, client, items, branch, buried)
        return
    _merge_behind(wave, repo, branch, base, items, client=client)
    undeclared_mode = _undeclared_mode(client) if wave.undeclared.get(branch) else "hold"
    refused = _refuse_proposal(wave, branch, undeclared_mode=undeclared_mode)
    if not refused and undeclared_mode == "warn":
        _warn_undeclared(wave, client, items, branch)
    if refused:
        # Pushed already, so the work is readable; only the merge request is withheld.
        wave.proposed[branch] = propose_mod.Proposed(branch=branch, skipped=True, reason=refused)
        wave.unproposed[branch] = refused
        wave.failures.append(f"{branch}: not proposed — {refused}")
        _record_withheld(wave, client, items, branch, refused)
        missing = wave.undeclared.get(branch) or []
        if missing and undeclared_mode != "warn":
            # GRPH-1591: without this the item went on to `review` with no PR to review.
            _hold_undeclared(wave, client, items, branch, missing)
        _send_back_conflicted(wave, client, items, branch)
        return
    unfinished = "; ".join(filter(None, (
        block_unfinished(client, repo, branch, i) for i in items)))
    if unfinished:
        wave.proposed[branch] = propose_mod.Proposed(
            branch=branch, skipped=True, reason=unfinished)
        wave.unproposed[branch] = unfinished
        wave.failures.append(f"{branch}: not proposed — {unfinished}")
        _record_withheld(wave, client, items, branch, unfinished)
        in_review = _ids_in_review(client) or set()
        for i in items:
            if i in in_review:
                _held_for_block(wave, client, repo, branch, i)
        return
    if len(items) > 1:
        _propose_per_item(wave, repo, branch, items, base, client=client)
        return
    mixed = _carries_another_item(repo, branch, base, items)
    if mixed:
        # GRPH-1407. Proposed under one item's title, this was PR #1388: titled for
        # GRPH-1399 and carrying GRPH-1359's files, merged as one.
        wave.proposed[branch] = propose_mod.Proposed(branch=branch, skipped=True, reason=mixed)
        wave.unproposed[branch] = mixed
        wave.failures.append(f"{branch}: not proposed — {mixed}")
        _record_withheld(wave, client, items, branch, mixed)
        return
    _open_pr(wave, repo, branch, items, base, subj, client=client)


def _read_block(client: Graphban | None, item: str) -> "block_mod.Block | None":
    """The block `item` is, read from the ledger now, or None for a plain item (GRPH-2839).

    Raises `BlockUnreadable` when the record cannot be read. An item nobody can read answers
    None, as `_recorded_merge` does: most items are plain, and a ledger that did not answer
    must not withhold every PR. The drain asks again before it staffs a reviewer.
    """
    if client is None or not item or "get_item_details" not in (
            getattr(client, "allowed", frozenset()) or frozenset()):
        return None
    try:
        details = client.call("get_item_details", id=item)
    except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
        observe.emit("block_unread", item=item,
                     detail=f"{item}: not read, so whether it is an unfinished block is not "
                            f"known: {exc}")
        return None
    return block_mod.block_of(details if isinstance(details, dict) else None)


def block_unfinished(client: Graphban | None, repo: Path, branch: str, item: str) -> str:
    """Why `item` is a block that may not have its PR yet, or "" (GRPH-2839)."""
    try:
        block = _read_block(client, item)
    except block_mod.BlockUnreadable as exc:
        return f"{item}'s block record cannot be read ({exc})"
    if block is None:
        return ""
    return block_mod.unfinished_reason(repo, item, block, branch)


def _held_for_block(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                    item: str) -> bool:
    """Whether an item in `review` is an unfinished block, which is sent back (GRPH-2839).

    The server returns it to `in_progress` for its parent, with the unfinished pieces named.
    """
    why = block_unfinished(client, repo, branch, item)
    if not why:
        wave.block_held.pop(item, None)
        return False
    head = _branch_head(repo, branch) or ""
    if wave.block_held.get(item) != head:
        wave.block_held[item] = head
        observe.emit("wait", item=item, branch=branch, kind="block_held", detail=why)
        _observe(wave, client, item, "block hold not recorded",
                 kind="block_held", branch=branch, reason=why)
    return True


def _note_block_pieces(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                       item: str) -> str:
    """Say on the item which commits delivered each piece of its block (GRPH-2839).

    Returns that line, or "" for a plain item. The reviewer reads the block piece by piece
    from it. Posted once per head.
    """
    try:
        block = _read_block(client, item)
    except block_mod.BlockUnreadable:
        return ""
    if block is None:
        return ""
    commits = block_mod.piece_commits(repo, item, block, branch)
    if commits is None:
        return ""
    line = block_mod.pieces_line(block, commits)
    head = _branch_head(repo, branch) or ""
    if wave.block_noted.get(item) != head:
        wave.block_noted[item] = head
        _observe(wave, client, item, "block pieces not recorded",
                 kind="block_pieces", branch=branch, reason=line)
    return line


def _carries_another_item(repo: Path, branch: str, base: str, items: list[str]) -> str:
    """Why a one-item proposal of `branch` would carry another item's work, or "".

    Names the proposed item, the other item(s), and the commits attributed to them, so
    whoever splits it by hand knows which commit goes where.
    """
    if len(items) != 1 or not base:
        return ""
    item = items[0]
    foreign = wt_mod.foreign_commits(repo, branch, base, item)
    if not foreign:
        return ""
    others: list[str] = []
    for _sha, ids in foreign:
        others += [i for i in ids if i not in others]
    shas = ", ".join(sha[:12] for sha, _ in foreign)
    return (f"proposed for {item} but carries commits for {', '.join(others)} ({shas}); "
            f"one PR per item, so {item}'s commits go on a branch of their own")


@dataclass(frozen=True)
class Recovered:
    """What `recover_branch` did with a salvaged-but-real branch (GRPH-1022)."""

    branch: str
    item: str
    #: The branch the rebased commits were put on, or "" when nothing was cut.
    recovered: str = ""
    url: str = ""
    #: Why it was refused or not proposed. "" with a url is the success.
    reason: str = ""
    #: Source commits replayed, oldest first.
    commits: tuple[str, ...] = ()
    salvages: tuple[str, ...] = ()
    dry_run: bool = False


def recover_branch(repo: Path, branch: str, item: str, *, base: str = "",
                   dry_run: bool = False) -> Recovered:
    """Rebase `branch` onto the trunk and propose it for `item` (GRPH-1022).

    The route back for work that ended on a salvage branch. GRPH-926 is untouched: no reap,
    takeover or wave ever proposes a salvage. This is a person naming the item a branch's
    work belongs to and asking for it to be reviewed, which is the act the automatic path
    must never perform on its own.

    The branch is judged by every commit from where it left the trunk to its tip, never by
    its tip subject. One that names more than one item is refused and the reason names
    them — `gb/p47c-1`, GRPH-981's finished work on top of GRPH-961's salvage, is that case.
    The source branch is never moved: the commits are replayed onto the trunk on a new
    `gb/recover--<item>` branch, which is what is pushed and proposed. The PR is titled from
    the first real commit, never from a `WIP: salvaged` subject, and its body lists every
    salvage commit it carries, because none of them was ever reviewed.
    """
    remote = wt_mod.remote_for(repo)
    base = base or (wt_mod.default_ref(repo, remote) if remote else "")
    if not base:
        return Recovered(branch, item, reason="no trunk to rebase onto (no remote default ref; "
                                              "pass --base)")
    if not item:
        return Recovered(branch, item, reason="name the item this branch's work belongs to")
    tip = wt_mod._commit_sha(repo, branch)
    if not tip and remote:
        tip = wt_mod._commit_sha(repo, f"{remote}/{branch}")
    if not tip:
        return Recovered(branch, item, reason=f"{branch} is not a branch this clone has")
    cut = wt_mod._git(repo, "merge-base", base, tip, check=False).strip()
    if not cut:
        return Recovered(branch, item, reason=f"{branch} shares no history with {base}")
    history = wt_mod.branch_history(repo, tip, cut, [item])
    commits = tuple(sha for sha, _ in history.commits)
    salvages = tuple(sha for sha, _ in history.salvages)
    if not commits:
        return Recovered(branch, item, reason=f"{branch} carries nothing beyond {base}")
    if len(history.items) > 1:
        return Recovered(
            branch, item, commits=commits, salvages=salvages,
            reason=(f"{branch}'s commits name more than one item "
                    f"({', '.join(history.items)}); one PR per item, so split it by hand "
                    f"before recovering any of it"))
    if dry_run:
        return Recovered(branch, item, commits=commits, salvages=salvages, dry_run=True)
    sha, why = propose_mod.replay_onto(repo, base, list(commits), item=item)
    if why:
        return Recovered(branch, item, commits=commits, salvages=salvages,
                         reason=f"does not rebase onto {base}: {why}")
    name = f"{wt_mod.BRANCH_PREFIX}recover{wt_mod.ITEM_BRANCH_SEP}{item}"
    if wt_mod.branch_exists(repo, name) and wt_mod._commit_sha(repo, name) != sha:
        name = f"{name}-{sha[:8]}"
    if not wt_mod.branch_exists(repo, name):
        wt_mod._git(repo, "branch", name, sha)
    pushed = wt_mod.push_branch(repo, name, base)
    if not pushed.ok:
        return Recovered(branch, item, recovered=name, commits=commits, salvages=salvages,
                         reason=f"rebased onto {name} but not pushed: {pushed.reason}")
    real = history.real_subjects
    subj = real[0] if real else f"recovered salvaged work from {branch}"
    title, body = propose_mod.describe(name, [item], subj, attest=True)
    body = body.rstrip() + "\n\n" + (
        f"Recovered from `{branch}` at `{tip[:12]}` by `gbfleet recover`, replayed onto "
        f"`{base}` ({len(commits)} commit(s)). The source branch was not moved.\n")
    if salvages:
        body += ("\nCarries salvage commit(s) " + ", ".join(f"`{s[:12]}`" for s in salvages)
                 + ": work a reap committed when its child stopped, which nobody has "
                   "reviewed. Read every commit, not only the last.\n")
    got = propose_mod.propose(repo, name, base, title=title, body=body, head=sha, items=[item])
    return Recovered(branch, item, recovered=name, url=got.url, commits=commits,
                     salvages=salvages, reason="" if got.url else (got.reason or "not proposed"))


def _recorded_merge(client: Graphban | None, item_id: str) -> str:
    """What a `done` item's recorded merge names, or "" (GRPH-1709).

    Asked before a reap opens a PR: the receipt says the work landed, so a PR for it asks a
    person to merge something already on the trunk, and the merge loop proposes that PR again
    on every later cycle. Only `done` counts — an item bounced back to `next` keeps its
    receipt (evidence only appends) and its rework is exactly the work that still needs a PR.

    Every client that reaches a proposal holds the read (`SPAWN_READS` on `up`/`mcp`,
    `PLANNER_TOOLS` on `until`); one that does not is asked nothing, the way `_ids_in_review`
    asks nothing of it, and the head-keyed check in `propose` — which needs no ledger at all —
    is what still covers that case. Anything unreadable is "", which proposes as before
    rather than dropping work because a ledger did not answer.
    """
    if client is None or not item_id:
        return ""
    allowed = getattr(client, "allowed", frozenset()) or frozenset()
    if "get_item_details" not in allowed:
        return ""
    try:
        item = client.call("get_item_details", id=item_id) or {}
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return ""
    if str(item.get("status") or "") != "done":
        return ""
    return propose_mod.merge_receipt(item)


def _open_pr(wave: Wave, repo: Path, branch: str, items: list[str], base: str, subj: str, *,
             client: Graphban | None, attest: bool = False) -> None:
    """One draft PR for one branch carrying at most one item, and the receipt on that item.

    `attest` writes `Attests: <item>` into the body. The per-item split asks for it; a
    single-item branch does not, and its body stays the one it had.
    """
    for item_id in items:
        receipt = _recorded_merge(client, item_id)
        if receipt:
            wave.proposed[branch] = propose_mod.Proposed(
                branch=branch, skipped=True,
                reason=f"{item_id} is done and its merge is recorded ({receipt}); not opening "
                       "another PR for work already on the trunk")
            return
    # GRPH-1419: title from the build commit, not the newest follow-up fix.
    subj = propose_mod.title_subject(repo, branch, base) or subj
    title, body = propose_mod.describe(branch, items, subj, attest=attest)
    note = wave.behind_clean.get(branch)
    if note:
        # The same sentence the BEHIND line prints (GRPH-1087). The reviewer reads the
        # PR, not the supervisor's stdout, so a clean-but-behind branch that says so
        # only in the log is a branch whose staleness the reviewer never sees.
        body = body.rstrip() + "\n\n" + note + "\n"
    for item_id in items:
        pieces = _note_block_pieces(wave, client, repo, branch, item_id)
        if pieces:
            body = body.rstrip() + f"\n\nBlock pieces and their commits: {pieces}\n"
    from . import pr_labels
    tasks, read_note = (pr_labels.tasks_for(client, items) if pr_labels.enabled()
                        else ([], ""))
    got = propose_mod.propose(repo, branch, base, title=title, body=body,
                              head=_branch_head(repo, branch) or "", items=items,
                              tasks=tasks)
    note = "; ".join(n for n in (got.labels_note, read_note) if n)
    if note:
        got = replace(got, labels_note=note)
    wave.proposed[branch] = got
    if got.labels_note:
        # GRPH-3487: reported, never fatal. The PR is open; a person can add the labels.
        print(f"gbfleet: {branch}: {got.url} {got.labels_note}", flush=True)
    if got.reason and not got.url:
        # Reported, never fatal: the work is committed and pushed by now, and a PR nobody
        # could open is a thing for a person to finish rather than a broken wave.
        wave.failures.append(f"{branch}: {got.reason}")
    if not (got.url and client is not None and items):
        return
    # Recorded on the ITEM, because that is where a reviewer looks and where the ledger's own
    # PR-cooldown reads from (`items.pr_linked_at`). Starting that clock is the intended
    # effect: `done` should not be claimable the same minute the PR appeared.
    for item_id in items:
        # The server writes the url receipt and starts `pr_linked_at`. Sending the URL as
        # an evidence array would be `update_item`, which this client may not call.
        _observe(wave, client, item_id, "PR opened but not recorded",
                 kind="pr_opened", branch=branch, url=got.url)
    _note_merged_before(wave, client, items, branch, got)


def merged_before_note(got: propose_mod.Proposed) -> str:
    """The sentence an item carries when its new PR follows one that already merged.

    GRPH-2834. A bounce that lands after the item's PR merged leaves the reviewed work on
    the trunk and the rework on the same branch. Without this the item named only the
    merged PR, and a reader could not tell the bounced work had already landed.
    """
    if not (got.url and got.merged_before):
        return ""
    return (f"PR {got.merged_before} for this branch had already merged, so the work it "
            f"carried is on the trunk; any bounce after that merge is reworked on top of "
            f"it, and the commits beyond it are proposed as {got.url}")


def _note_merged_before(wave: Wave, client: Graphban | None, items: list[str],
                        branch: str, got: propose_mod.Proposed) -> None:
    """Say on each item that its new PR follows a merged one (GRPH-2834). Never fatal."""
    note = merged_before_note(got)
    if not note:
        return
    observe.emit("wait", branch=branch, kind="proposed_after_merged_pr", detail=note)
    for item_id in items:
        # `merged_trunk` is the one free-prose note kind about a merge into the trunk.
        # No commit: a head marker here would read as an attestation of this head.
        _observe(wave, client, item_id, "merged-before note not recorded",
                 kind="merged_trunk", branch=branch, reason=note)


def _warn_undeclared(wave: Wave, client: Graphban | None, items: list[str],
                     branch: str) -> None:
    """`build.undeclared_files = warn` (GRPH-1425): the PR is opened, and the files are said
    on the wave and on each item. The merge-time `covering` check still refuses a merge with a
    file no signed-off item covers."""
    missing = wave.undeclared.get(branch) or []
    if not missing:
        return
    shown = ", ".join(missing[:8]) + (f" (+{len(missing) - 8} more)" if len(missing) > 8 else "")
    observe.emit("wait", branch=branch, kind="proposal_warned_undeclared",
                 detail="PR opened despite changed file(s) outside every declared "
                        "touchpoint (build.undeclared_files = warn): " + shown)
    if client is None:
        return
    for item_id in items:
        _observe(wave, client, item_id, "undeclared-files warning not recorded",
                 kind="undeclared_warned", branch=branch, reason=shown)


def _record_withheld(wave: Wave, client: Graphban | None, items: list[str], branch: str,
                     reason: str) -> None:
    """Say on the ITEM that its branch was pushed and its PR withheld, and why (GRPH-1025).

    The reason used to exist only in the wave's end-of-run failures, so a whole wave went by
    with items reaching `done` and nothing on main, and the one line that explained it was
    invisible until the supervisor exited. The item is where a reviewer and a planner look.
    """
    if client is None or not items:
        return
    for item_id in items:
        _observe(wave, client, item_id, "withheld PR not recorded",
                 kind="withheld", branch=branch, reason=reason)


def _publish_item_branch(wave: Wave, repo: Path, name: str, base: str) -> bool:
    try:
        pushed = wt_mod.push_branch(repo, name, base)
    except Exception as exc:  # noqa: BLE001 — reported, never fatal
        wave.failures.append(f"{name}: publish failed ({exc})")
        return False
    wave.published[name] = pushed
    if not pushed.ok and not pushed.skipped:
        wave.failures.append(f"{name}: {pushed.reason}")
    return pushed.ok


def _refuse_mixed(wave: Wave, branch: str, items: list[str], why: str, *,
                  client: Graphban | None) -> None:
    """The branch stays pushed and no PR is opened. The reason names the commit when
    one commit is why (GRPH-1086)."""
    reason = (f"carries {len(items)} items ({', '.join(items)}) and {why}; "
              "one PR per item, so split it by hand")
    wave.proposed[branch] = propose_mod.Proposed(branch=branch, skipped=True, reason=reason)
    wave.unproposed[branch] = reason
    wave.failures.append(f"{branch}: not proposed — {reason}")
    _record_withheld(wave, client, items, branch, reason)


def _propose_per_item(wave: Wave, repo: Path, branch: str, items: list[str], base: str, *,
                      client: Graphban | None) -> None:
    """One branch and one PR per item, each cut from the base (GRPH-948, GRPH-1086).

    A cluster claim is a scheduling unit, not a delivery unit. The reported child built
    four items on one branch and the one PR it became carried all of them. Stacking the
    PRs still left the later branch containing the earlier item's commits, so one merge
    carried unreviewed work.

    Each item's own commits are replayed onto the base and proposed against the base.
    The body carries `Attests:` for that item alone. A commit that names no item, names
    two, or will not apply without another item's commit refuses the whole branch:
    opening the ones that did apply would merge part of a history that does not separate.
    """
    blocks, why = propose_mod.split_by_item(repo, branch, base, items)
    if why:
        _refuse_mixed(wave, branch, items, why, client=client)
        return
    cut: list[tuple[str, str, str]] = []
    for item, shas in blocks:
        sha, err = propose_mod.replay_onto(repo, base, shas, item=item)
        if err:
            _refuse_mixed(wave, branch, items, err, client=client)
            return
        name = wt_mod.item_branch(branch, item)
        if wt_mod.branch_exists(repo, name) and _branch_head(repo, name) != sha:
            # Never moved: an existing branch at another commit is somebody's work.
            _refuse_mixed(wave, branch, items, f"{name} exists at another commit", client=client)
            return
        cut.append((item, name, sha))
    for item, name, sha in cut:
        if wt_mod.branch_exists(repo, name):
            continue
        try:
            wt_mod._git(repo, "branch", name, sha)
        except wt_mod.GitError as exc:
            wave.failures.append(f"{name}: could not be cut ({exc}); {item} not proposed")
            return
    wave.proposed[branch] = propose_mod.Proposed(
        branch=branch, skipped=True,
        reason=f"split into {len(cut)} per-item branches, one PR each")
    for item, name, _sha in cut:
        if not _publish_item_branch(wave, repo, name, base):
            wave.failures.append(f"{name}: not published, so {item} was not proposed")
            return
        _open_pr(wave, repo, name, [item], base, propose_mod.subject(repo, name, base),
                 client=client, attest=True)


def _note_salvage(wave: Wave, client: Graphban | None, repo: Path, branch: str,
                  items: list[str], siblings, commit: str, *, base: str = "",
                  reason: str = "") -> None:
    """One receipt per item, on that item's own branch.

    Later items never inherit the first item's branch. A sibling that was not cut is a
    failure, not a fallback onto the primary — that fallback is how one salvage was
    attached to every id the child held (GRPH-1053).
    """
    if not items:
        return
    sibling = {item: name for item, name in (siblings or ())}
    for index, item in enumerate(items):
        if index == 0:
            name, sha, why = branch, commit, reason
        else:
            name = sibling.get(item, "")
            if not name:
                wave.failures.append(
                    f"{item}: not recorded on {branch}; that branch is {items[0]}'s salvage"
                )
                continue
            sha = _branch_head(repo, name)
            why = ""
            try:
                pushed = wt_mod.push_branch(repo, name, base)
            except Exception as exc:  # noqa: BLE001 — the commit is local; the push is the report
                wave.failures.append(f"{name}: publish failed ({exc})")
            else:
                wave.published[name] = pushed
                if not pushed.ok and not pushed.skipped:
                    wave.failures.append(f"{name}: {pushed.reason}")
        _record_salvage_receipt(wave, client, [item], name, sha or "", reason=why)


def _note_batch_salvage(wave: Wave, client: Graphban | None, tree: Worktree,
                        reaped: wt_mod.Reaped) -> None:
    """A batch worker stopped on a LATER item's own branch (GRPH-2453): publish and receipt
    that item's salvage on that branch.

    `worktree.reap_held` committed it there, named for that item, and reported the first
    item's branch as it is. Nothing is recorded on the first item: its branch carries none
    of it. Nothing to do for any other reap, whose `siblings` are a salvage's.
    """
    if reaped.salvage is not None:
        return
    for item, name in reaped.siblings or ():
        _publish_item_branch(wave, tree.repo, name, tree.base)
        _record_salvage_receipt(wave, client, [item], name,
                                _branch_head(tree.repo, name) or "")


def publish_salvaged(wave: Wave, repo: Path, salvaged: list, *,
                     client: Graphban | None, base_branch: str = "") -> None:
    """Push what a takeover recovered, and say on the item that it exists (GRPH-830).

    Adopting a stranded worktree already worked — the commit is made and the note is printed.
    What did not work was the step after: one measured takeover salvaged 614 insertions across
    exactly one item's touchpoints and left them on a LOCAL branch nothing pointed at. The item
    was re-delegated minutes later, branched from `main`, and rebuilt every line. The work was
    recovered and lost in the same move, and only somebody reading local refs could tell.

    Push is still required. A draft PR is not (GRPH-926): salvage subjects were landing as
    mergeable `WIP: salvaged by gbfleet` PRs. The item gets a note naming the branch and
    commit instead. A PR is for shipped work with a real title.

    Never fatal. This runs at the very start of a wave, on the crash path, and a takeover that
    refused to proceed because a push failed would strand the next wave too.

    `base_branch` is accepted and unused: the salvage path no longer proposes a PR, and
    callers still pass it. Dropping the argument would be a different kind of break.
    """
    del base_branch  # kept on the signature; salvage is not a PR
    for row in salvaged:
        items = [str(i) for i in (row.items or []) if i]
        branch = row.branch
        target = branch
        divert_reason = ""
        item = items[0] if items else ""
        if len(items) > 1:
            wave.failures.append(
                f"{branch}: salvage names {', '.join(items)}; not stamped onto one branch"
            )
        if item:
            try:
                target, divert_reason = _push_target(
                    wave, Path(repo), branch, row.base, item, client)
            except wt_mod.GitError as exc:
                wave.failures.append(f"{branch}: not pushed ({exc})")
                continue
        try:
            pushed = wt_mod.push_branch(repo, target, row.base)
        except Exception as exc:  # noqa: BLE001
            wave.failures.append(f"{branch}: salvaged but not published ({exc})")
            continue
        wave.published[target] = pushed
        if not pushed.ok:
            if not pushed.skipped:
                wave.failures.append(f"{target}: salvaged but not published "
                                     f"({pushed.reason})")
            continue
        if divert_reason:
            wave.diverted[branch] = (target, divert_reason)
            wave.failures.append(f"{branch}: diverted to {target} ({divert_reason})")
        named = target if divert_reason else branch
        observe.emit("adopt", detail=f"{named}: published salvaged work"
                                     + (f" for {item}" if item else ""))
        # One item on this ref. The rest were not built onto it, and a receipt that
        # names them here is the wrong-item attachment this exists to stop.
        _record_salvage_receipt(
            wave, client, items[:1], named, _branch_head(repo, named),
            reason=divert_reason)


#: How long a watched item waits before its merge is re-asked. Each ask is a ledger read and
#: a `gh` call against the forge; once a second, for the length of a wave, is a rate limit
#: spent on a question whose answer changes on the scale of a CI run.
MERGE_RECHECK_S = 60.0


def _merge_recorded(row: dict) -> bool:
    """True when the item carries the `url` receipt `Merger._record` writes."""
    for e in row.get("evidence") or []:
        if (isinstance(e, dict) and e.get("kind") == "url" and e.get("commit")
                and str(e.get("detail") or "").startswith("merged by gbfleet:")):
            return True
    return False


#: Reasons a finished merge attempt must take the item back out of `done` (GRPH-1348).
#: A transient hold — CI not attested, auto-merge armed, "proposed; next tick", and
#: "not mergeable yet" while the forge is still computing mergeability — is absent on
#: purpose. Matching one of those would flap a good PR back to `next` every cycle.
#: "not mergeable" is a substring of that hold (`not mergeable yet: mergeable=UNKNOWN`),
#: so it is not a marker. BLOCKED while a check is still running is that same hold:
#: the required CI job posts suite_green before it exits. BLOCKED after every check
#: has finished stays "branch protection blocks" and matches below. A terminal miss
#: still matches: no PR, a draft that cannot be marked ready, branch protection, a
#: closed PR, a failed `gh pr merge`, a merge commit
#: that is not an ancestor of the default branch. A `gh pr ready` that failed on a forge
#: transient (GraphQL "Something went wrong", HTTP 5xx, a timeout) reads "gh pr ready hit
#: a forge transient", which no marker matches: it is retried, not rebuilt (GRPH-1920).
#: A GitLab merge request that could not be marked ready or merged is the same terminal
#: miss in GitLab's connector's words (GRPH-2862); a missing holder token is not one.
_LEAVE_DONE_MARKERS = (
    "no PR for",
    "names no PR",
    "done without a PR",
    "could not be viewed",
    "gh pr ready failed",
    "branch protection blocks",
    "not an ancestor of",
    ", not open",
    "gh pr merge failed",
    gitlab_remote.READY_FAILED,
    gitlab_remote.MERGE_FAILED,
)


def commit_on_default(repo: Path, commit: str, base: str) -> bool | None:
    """Is `commit` an ancestor of `base`?

    Three answers. `None` means this clone has no `base` ref to ask — a unit fixture, or a
    base this process was not given. That is not "absent from the trunk". `False` means the
    ref exists and the commit is not on it, including a commit this clone has never seen:
    the object is not on the ref we have. `True` only when git says it is an ancestor. A
    commit equal to the tip of `base` is an ancestor of itself.
    """
    commit = (commit or "").strip()
    base = (base or "").strip()
    if not commit or not base:
        return None
    try:
        present = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"],
            cwd=str(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        # Not a repository — a unit fixture, not evidence the commit is absent.
        return None
    if present.returncode != 0:
        return None
    try:
        obj = subprocess.run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
            cwd=str(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if obj.returncode != 0:
        return False
    answer = wt_mod.reaches(repo, base, commit)
    if answer is None:
        return False
    return answer


def _recorded_pr_for_branch(item: dict, branch: str) -> str:
    """The PR url the item records for `branch` — its `pr` field, or a `url` receipt whose
    detail names that branch — or "" (GRPH-2588)."""
    pr = item.get("pr")
    if isinstance(pr, str) and "/pull/" in pr:
        return pr.strip()
    found = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "url":
            continue
        url = str(e.get("url") or "").strip()
        if ("/pull/" in url and branch
                and propose_mod._receipt_branch(str(e.get("detail") or "")) == branch):
            found = url
    return found


def _should_leave_done(got: "propose_mod.Merged") -> bool:
    """A terminal miss that must not remain `done` (GRPH-1348).

    `not mergeable yet` is the forge's momentary answer after a push (UNKNOWN or
    UNSTABLE). It is not skipped, so the next tick can merge. It stays `done` because
    no marker matches that phrase — "not mergeable" would, and is not a marker for
    that reason. A terminal refusal (branch protection, a closed PR, a failed merge)
    still matches and leaves `done`.
    """
    if got.ok or got.pending or got.conflicts or got.rereview:
        return False
    reason = got.reason or ""
    # GRPH-2636. A spent GitHub limit resets on its own. The reason can still
    # contain "no PR for" when the lookup's last line is the limit sentence;
    # that marker must not take the item out of done.
    if propose_mod.is_rate_limit_hold(reason):
        return False
    return any(marker in reason for marker in _LEAVE_DONE_MARKERS)


def _lookup_tail(reason: str) -> str:
    """The part of a `no PR for <sel>: <tail>` reason after the selector.

    The prefix is a leave-done marker. A hold that quotes the whole reason would
    reopen the item for the marker it was trying not to match."""
    text = (reason or "").strip()
    low = text.lower()
    key = "no pr for "
    at = low.find(key)
    if at < 0:
        return text
    rest = text[at + len(key):]
    colon = rest.find(": ")
    if colon < 0:
        return text
    return rest[colon + 2:].strip()


def _lookup_is_a_plain_miss(reason: str) -> bool:
    """True when the lookup said there is no PR, not that gh could not answer.

    A plain miss with a PR already on the item is reopened as "could not be
    viewed" (GRPH-2561). gh with no credential, a spent limit, or a transport
    error is a hold (GRPH-2588): that failure says nothing about the recorded PR.
    """
    text = reason or ""
    if (propose_mod.gh_unauthenticated(text)
            or text.startswith(propose_mod.GH_UNAUTHENTICATED)
            or propose_mod.is_rate_limit_hold(text)
            or propose_mod.github_rate_limited(text)):
        return False
    low = text.lower()
    if any(sign in low for sign in (
            "dial tcp", "lookup ", "could not resolve host",
            "connection refused", "connection reset", "connection timed out",
            "network is unreachable", "temporary failure in name resolution",
            "gh could not run", "gh is not installed")):
        return False
    return ("no pull request" in low or ": could not resolve" in low or ": none" in low)


def _branch_pr_receipt(item: dict, branch: str) -> str:
    """The PR the item's evidence records for `branch` (its `pr` field, or a `pr_opened`
    receipt naming the branch), or "" when it records none (GRPH-2561)."""
    pr = item.get("pr")
    if isinstance(pr, str) and pr.strip():
        return pr.strip()
    found = ""
    for e in item.get("evidence") or []:
        if not isinstance(e, dict) or e.get("kind") != "url":
            continue
        url = str(e.get("url") or "").strip()
        if ("/pull/" in url and branch
                and propose_mod._receipt_branch(str(e.get("detail") or "")) == branch):
            found = url
    return found


#: The words of the server's refusal when a `done` item carries no pending-PR receipt
#: (backend/app/services/fleet.py `_require_bounceable`). That refusal is final for the
#: item as recorded, unlike a transient one, so the Merger blocks rather than re-asks.
NO_MERGE_PENDING = "no merge is pending"


def _has_pull_url(row: dict) -> bool:
    """True when the item already names a pull request."""
    if propose_mod._pr_field_url(row.get("pr")):
        return True
    for entry in row.get("evidence") or []:
        if isinstance(entry, dict) and "/pull/" in str(entry.get("url") or ""):
            return True
    return False


def _handed_off(row: dict) -> bool:
    """True when a build outcome says this host has no gh (GRPH-2599)."""
    for entry in row.get("evidence") or []:
        if isinstance(entry, dict) and "this host has no gh" in str(entry.get("detail") or ""):
            return True
    return False


@dataclass
class Merger:
    """Finishes the merge for items that reach `done` (GRPH-846, GRPH-880). Off unless asked.

    WHAT IT WATCHES (GRPH-880). An item is a candidate when the `fleet.sign_off` attestation
    names a commit — the reviewer's judgement is the handoff, not the moment this process
    observed the item leave a list. The candidacy predicate is:

        candidate ≡ item is in (this wave's scope ∪ GRPH-798 hold deps)
                AND status == done
                AND last fleet.sign_off attestation names a commit
                AND the item names a PR (or the propose url receipt does)

    `scope` is the PRD this wave was asked about (if any), else the project this key writes
    to. On a `--prd` or `--line` wave, hold deps stay a second source so a
    finished-but-not-on-base dependency outside that one scope can still land and clear
    the hold. A drain's `scopes` are a merge set: a hold is accepted only while its PRD
    or line is in that set, and a later cycle drops it when the scope leaves (GRPH-2729).
    A bounce (status != done) is never a candidate: leaving `review` for `next` does not
    enqueue a merge.

    WHAT IT DOES. `propose.merge`, with the commit the sign-off attestation names and the
    commits CI attested, both read from the item — never derived from a branch. A merge
    is recorded on the item as a `url` receipt carrying the MERGE COMMIT, because a squash
    rewrites the SHA: the reviewed commit is never an ancestor of the trunk afterwards, and
    without the receipt the dependency check would hold every dependant forever on a
    merge that happened.

    WHAT IT NEVER DOES. Decide that an unreviewed head may land. A head that moved after
    sign-off, or a rebase conflict, is bounced back to its author. A merge that did not
    land — no PR, a draft that cannot be marked ready, branch protection, a closed PR,
    a failed `gh pr merge`, or a merge commit that is not an ancestor of the default
    branch — does not stay `done` (GRPH-1348). It is bounced to `next` when this fleet
    opened the PR, and blocked with the reason when the server refuses that bounce. The
    drain log names the item and the reason. A commit is recorded as merged only after
    it is an ancestor of the default branch, or when this clone has no such ref to ask.
    CI that has not attested, an armed auto-merge, a PR this tick just proposed, and a
    PR the forge has not scored yet ("not mergeable yet") stay watched. Branch protection
    is the backstop and this does not go around it.
    """

    repo: Path
    client: Graphban
    enabled: bool = False
    #: The PRD this wave is scoped to (if any). Candidates outside this scope are not merged
    #: unless a GRPH-798 hold names them.
    prd_id: str = ""
    #: The maintenance line this wave is scoped to (if any). Same rule as `prd_id`: with no
    #: PRD, a `--line` run must not walk every done item in the project (GRPH-1719).
    line_id: str = ""
    #: GRPH-2395. A `--drain` run's scopes, `(PRD keys, line keys)`, set by `until` from the
    #: drain record at the start of every cycle. None on every other run. With it, only an
    #: item of one of those scopes is a candidate — a drain does not land another PRD's PRs —
    #: and an empty record merges nothing rather than everything. A candidate already in
    #: `watching`, including a hold, is dropped when its scope leaves this set (GRPH-2729).
    scopes: "tuple[set[str], set[str]] | None" = None
    #: The planner this wave registered. `bounce` on a fleet credential refuses an
    #: unidentified caller, which is what left a conflicted `done` item unbounced.
    agent_id: str = ""
    #: Candidates: item id -> the branch it was last seen on (a selector hint; the item's
    #: own PR and receipts are preferred once it is read).
    watching: dict[str, str] = field(default_factory=dict)
    #: GRPH-2729. Ids `note_hold` accepted. When `scopes` is set, that is only a dependency
    #: whose PRD or line is in the merge set this cycle. When `scopes` is None, a hold still
    #: names a dependency outside the one PRD or line.
    holds: set[str] = field(default_factory=set)
    #: When each candidate was last asked, for `MERGE_RECHECK_S`.
    asked_at: dict[str, float] = field(default_factory=dict)
    #: The last reason reported per item, so a wave's log says a thing once, not per tick.
    said: dict[str, str] = field(default_factory=dict)
    #: The last rate-limit sentence logged per item (GRPH-2636). Distinct from `said`,
    #: which keys the merge line: a limit that has not reset must not be said again
    #: on every tick, and saying it must not swallow the merge line.
    _rate_said: dict[str, str] = field(default_factory=dict, repr=False)
    _base_fetch_said: set[str] = field(default_factory=set, repr=False)
    #: The ref children are cut from, and the remote it lives on — re-fetched after a
    #: merge so the GRPH-798 hold clears on the next tick without a restart.
    remote: str = ""
    base: str = ""
    #: False: only items put in `watching` by the caller are asked (GRPH-2359, the review-ready
    #: watcher), never every done item in scope.
    discover: bool = True
    #: GRPH-3529. True: an item on a PRD is merged only while that PRD's `watcher_merge` is on,
    #: read before each merge (the review-ready watcher). A drain uses `scopes` instead.
    follow_prd_box: bool = False
    #: Ids whose last attempt was left to a person because that box is off.
    left_to_person: set[str] = field(default_factory=set)
    #: Set once the client turned out not to hold a tool this needs. Reported once and the
    #: merger stops asking, rather than a refusal per tick for the length of the wave.
    disabled_because: str = ""
    #: GRPH-2398 (P122 "Merge and review"): the drain this Merger lands PRs for, when it was
    #: started on one. With no drain named, a `prd_id` / `line_id` scope finds its drain on the
    #: server. Either way only the host holding the drain's merger lease merges this tick.
    drain: str = ""
    #: The last thing said about the lease, so a refused host logs a change, not every tick.
    lease_said: str = ""
    #: GRPH-3143. Why this host's `gh` could not be read, from the drain's own measurement:
    #: "" is read (or known absent), None is a merger nobody measured for.
    gh_unread: str | None = None
    #: Item ids already discovered as candidates, so we do not re-scan them every tick.
    #: An id leaves it when a done listing no longer carries the item (GRPH-2833).
    _seen: set[str] = field(default_factory=set, repr=False)
    #: GRPH-2833. item id -> its PR selector, and the last "merge skipped" line said.
    _prs: dict[str, str] = field(default_factory=dict, repr=False)
    _skip_said: dict[str, str] = field(default_factory=dict, repr=False)
    #: JSON of item id → merge receipt. A fresh process loads it so a merge already
    #: verified is not said again (GRPH-1645). None keeps the first-sighting report
    #: the in-process tests already pin.
    verified_path: Path | None = None
    _verified: dict[str, str] = field(default_factory=dict, repr=False)
    _verified_loaded: bool = field(default=False, repr=False)
    #: GRPH-2599. The last capability notice this process posted, so a tick that
    #: sees the same waiting items does not post it again. None means not posted.
    _capability_notice: tuple | None = None
    #: Review items this process already opened a handed-off PR for.
    _handoffs_opened: set[str] = field(default_factory=set, repr=False)

    def note_review(self, rows: list[dict]) -> None:
        """Rows currently in `review`. Kept for interface compatibility; candidacy is now
        read from the sign_off attestation, not from observing departures (GRPH-880)."""
        # No-op: the set-difference that used to live here was the two-phase miss.
        # An item already `done` when the `--merge` wave starts was never in this process's
        # `in_review`, so it was invisible. The attestation is the handoff now.

    def note_hold(self, absent: list[dict]) -> None:
        """Dependencies the GRPH-798 check found finished-but-not-on-the-base.

        Each is a merge that would clear a hold. A `--prd` or `--line` wave (`scopes`
        is None) still accepts one outside that scope. A drain's `scopes` are the merge
        set for this cycle: a dependency is accepted only when its PRD or line is in
        that set. A row that names neither is read. An unread row is not accepted —
        accepting it would land a PRD that never opted in (GRPH-2729).
        """
        if not self.enabled:
            return
        for row in absent:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("id") or "")
            if item_id and self._hold_in_merge_set(row):
                self.holds.add(item_id)
                self.watching.setdefault(item_id, "")

    def _hold_in_merge_set(self, row: dict) -> bool:
        """True when this dependency may be landed under the current merge set."""
        if self.scopes is None:
            return True
        prd = str(row.get("prd_id") or "")
        line = str(row.get("line_id") or "")
        if not prd and not line:
            item_id = str(row.get("id") or "")
            if not item_id:
                return False
            try:
                got = self.client.call("get_item_details", id=item_id) or {}
            except (NotPermitted, ToolFailed, ServerUnreachable):
                return False
            except Exception:  # noqa: BLE001 — an unread item is not one this set opted in
                return False
            if not isinstance(got, dict):
                return False
            prd = str(got.get("prd_id") or "")
            line = str(got.get("line_id") or "")
        prds, lines = self.scopes
        return (bool(prd) and prd in prds) or (bool(line) and line in lines)

    def tick(self, wave: Wave, *, now: Callable[[], float] = time.monotonic) -> bool:
        """Ask once per candidate that is due. Returns True when something MERGED this tick,
        so the caller knows the base moved and any hold keyed on it should be re-asked."""
        if not self.enabled or self.disabled_because:
            return False
        # GRPH-880: discover candidates from the attestation, not from observing departures.
        if self.discover:
            self._discover_candidates(wave)
        # GRPH-2599. The call. A measured list without `gh` does not open a PR and
        # does not take a signed-off item out of `done`. None is not that list.
        if not propose_mod.opens_prs(getattr(wave, "capabilities", None)):
            self._skip_watched("this host has no gh")
            self._notice_missing_gh(wave)
            return False
        self._notice_missing_gh(wave)
        self._open_gh_handoffs(wave)
        merged_any = False
        release: str | None = None
        for item_id in list(self.watching):
            stamp = now()
            if stamp - self.asked_at.get(item_id, -1e9) < MERGE_RECHECK_S:
                continue
            if release is None:
                # GRPH-P57 D1: read per tick, so unsetting the ref (the manual override) or
                # setting it takes effect on the next tick. Unreadable is not "unset" — an
                # unread rule must not read as an absent one — so nothing is asked.
                release = self._release()
                if release is None:
                    self._skip_watched("the release ref could not be read")
                    break
            # GRPH-2398: asked before EVERY merge, not once a tick — that is the renewal, and
            # a host whose lease lapsed mid-tick stops at the next PR instead of racing the
            # host that took over. Refused or unread: nothing merges and nothing is stamped,
            # so the item is still due the moment this host holds the lease.
            if not self._hold_merge_lease():
                # The expiry moves at every renewal. Left in, the line would repeat.
                self._skip_watched(
                    re.sub(r" \(lease until [^)]*\)", "", self.lease_said)
                    or "this host does not hold the merger lease")
                break
            self.asked_at[item_id] = stamp
            self.left_to_person.discard(item_id)
            got = self._attempt(wave, item_id, release)
            if got is None:
                continue
            if propose_mod.WATCHER_MERGE_OFF in got.checked:
                # GRPH-3529. Not a failed merge: the watcher says it, once, and waits on nothing.
                self.left_to_person.add(item_id)
                continue
            wave.merged[item_id] = got
            self._say(item_id, got)
            if propose_mod.is_rate_limit_hold(got.reason or ""):
                # GRPH-2636. Ask again on the first cycle after the reset GitHub
                # named. With no reset, MERGE_RECHECK_S is the next cycle.
                self._say_rate_limit(item_id, got.reason)
                delay = propose_mod.rate_limit_wait_seconds(got.reason)
                if delay is not None and delay > MERGE_RECHECK_S:
                    self.asked_at[item_id] = stamp + delay - MERGE_RECHECK_S
            if got.ok:
                merged_any = True
            if got.final:
                self.watching.pop(item_id, None)
        if merged_any and self.remote and self.base:
            # The trunk moved. A remote-tracking ref is only as fresh as the last fetch, so
            # without this the dependency check would go on measuring the merge as absent
            # — the same absence-reads-as-clean failure the check itself exists to avoid.
            wt_mod.refresh_ref(self.repo, self.remote, self.base)
        return merged_any

    def _in_scope(self, row: dict) -> bool:
        """The same scope `_discover_candidates` uses, for a row this tick read."""
        item_id = str(row.get("id") or "")
        if self.prd_id:
            return str(row.get("prd_id") or "") == self.prd_id or item_id in self.watching
        if self.line_id:
            return str(row.get("line_id") or "") == self.line_id or item_id in self.watching
        if self.scopes is not None:
            prds, lines = self.scopes
            # A hold does not widen a drain's merge set (GRPH-2729). `watching` is not
            # a scope: an item lands only while its PRD or line is in the set.
            return (str(row.get("prd_id") or "") in prds
                    or str(row.get("line_id") or "") in lines)
        return True

    def _drain_hosts(self) -> list | None:
        """Live-host rows for this merger's drain, or None when the record was not read.

        Unread, or a roster that does not list this drain, is not "nobody has gh".
        """
        if not self.drain:
            return None
        try:
            roster = self.client.call("fleet_status")
        except (NotPermitted, ToolFailed, ServerUnreachable):
            return None
        except Exception:  # noqa: BLE001 — a stand-in client raises its own unread
            return None
        if not isinstance(roster, dict) or not isinstance(roster.get("drains"), list):
            return None
        for row in roster["drains"]:
            if isinstance(row, dict) and str(row.get("name") or "") == self.drain:
                hosts = row.get("hosts")
                return list(hosts) if isinstance(hosts, list) else None
        return None

    def _search_rows(self, status: str) -> list[dict]:
        try:
            payload = self.client.call(
                "search_items", status=status, fields="full", limit=10_000)
        except (NotPermitted, ToolFailed, ServerUnreachable):
            return []
        except Exception:  # noqa: BLE001 — an unread board is not an empty one to act on
            return []
        rows = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        return [r for r in rows if isinstance(r, dict)]

    def _handed_off_rows(self) -> list[dict]:
        """Review and in-progress items whose build said this host has no gh, and no PR."""
        found: list[dict] = []
        seen: set[str] = set()
        for status in ("review", "in_progress"):
            for row in self._search_rows(status):
                item_id = str(row.get("id") or "")
                if not item_id or item_id in seen or not self._in_scope(row):
                    continue
                if not _handed_off(row) or _has_pull_url(row):
                    continue
                if not str(row.get("branch") or "").strip():
                    continue
                seen.add(item_id)
                found.append(row)
        return found

    def _waiting_on_gh(self) -> list[str]:
        """Signed-off items still due, plus builds handed off with no PR yet."""
        ids = list(self.watching)
        for row in self._handed_off_rows():
            item_id = str(row.get("id") or "")
            if item_id and item_id not in ids:
                ids.append(item_id)
        return ids

    def _notice_missing_gh(self, wave: Wave) -> None:
        """One drain notice when no live host of this record declares `gh` (GRPH-2599).

        A list on the wave is what makes this a routed host. None posts nothing.
        Unread hosts post nothing. A live host that declares `gh` — including this
        one — clears the notice. Empty waiting items clear it too. Nothing here
        changes an item's status.
        """
        caps = getattr(wave, "capabilities", None)
        if caps is None or not self.drain:
            return
        post = getattr(self.client, "post_drain_notice", None)
        if not callable(post):
            return
        hosts = self._drain_hosts()
        if hosts is None:
            return
        live_gh = any(
            isinstance(h, dict) and h.get("live") and "gh" in (h.get("capabilities") or [])
            for h in hosts)
        if live_gh or "gh" in caps:
            waiting: list[str] = []
        else:
            waiting = self._waiting_on_gh()
        key = tuple(waiting)
        if self._capability_notice == key:
            return
        try:
            post(outcome="capability", drain=self.drain, condition="gh",
                 open_items=[{"item": item_id, "reason": "waiting on gh"}
                             for item_id in waiting])
        except Exception as exc:  # noqa: BLE001 — an unread notice is posted next tick
            observe.emit("wait", item="", kind="capability_notice",
                         detail=f"capability notice not posted: {exc}")
            return
        self._capability_notice = key

    def _open_gh_handoffs(self, wave: Wave) -> None:
        """Open PRs a host without `gh` pushed and left (GRPH-2599).

        Only the host that holds the merger lease, which already requires `gh`.
        Status is not changed: the item stays where the build left it.
        """
        caps = getattr(wave, "capabilities", None)
        if caps is None or "gh" not in caps:
            return
        if not self._hold_merge_lease():
            return
        for row in self._handed_off_rows():
            item_id = str(row.get("id") or "")
            if item_id in self._handoffs_opened:
                continue
            # GRPH-3202. A PR is opened for what the item is now, not for the row the
            # pass's shared listing held: another host may have opened it since.
            row = listed_row_now(self.client, row)
            if row is None or str(row.get("status") or "") not in ("review", "in_progress") \
                    or not _handed_off(row) or _has_pull_url(row) \
                    or not str(row.get("branch") or "").strip():
                continue
            if self._open_handed_pr(row):
                self._handoffs_opened.add(item_id)

    def _open_handed_pr(self, item: dict) -> bool:
        """Propose one handed-off branch. True when a PR url was recorded.

        The branch was pushed by a host that is not this clone. Compare and
        rev-parse `<remote>/<branch>` after fetching it. `gh pr create --head`
        still gets the bare name. An unreadable ref, or a ref with nothing
        beyond the base, is a wait naming the item — the same shape as
        `_propose_unproposed` — not a silent skip that looks like zero commits.
        """
        item_id = str(item.get("id") or "")
        branch = str(item.get("branch") or "").strip()
        if not item_id or not branch:
            return False
        base = self.base or "main"
        compare, unread = wt_mod.handed_compare_ref(self.repo, branch)
        if not compare:
            observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                         detail=f"{item_id} waits for a PR: could not read {branch}: "
                                f"{unread}")
            return False
        try:
            ahead = wt_mod.commits_beyond_base(self.repo, compare, base)
        except Exception as exc:  # noqa: BLE001 — unreadable is not a PR, and not a status change
            observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                         detail=f"{item_id} waits for a PR: could not compare {compare} "
                                f"with {base}: {exc}")
            return False
        if ahead <= 0:
            observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                         detail=f"{item_id} waits for a PR: {branch} has no commits "
                                f"beyond {base}")
            return False
        title, body = propose_mod.describe(
            branch, [item_id],
            propose_mod.title_subject(self.repo, compare, base) or "")
        prop = propose_mod.propose(
            self.repo, branch, base, title=title, body=body,
            head=_branch_head(self.repo, compare) or "", items=[item_id])
        if not prop.url:
            observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                         detail=f"{item_id} still has no PR: {prop.reason or 'gh opened no PR'}")
            return False
        try:
            self.client.post_observation(
                item_id=item_id, kind="pr_opened", branch=branch, url=prop.url)
        except Exception as exc:  # noqa: BLE001 — the PR exists; the receipt is best-effort
            observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                         detail=f"proposed {prop.url} but could not record it: {exc}")
        if hasattr(self.client, "items") and item_id in getattr(self.client, "items", {}):
            self.client.items[item_id].setdefault("evidence", []).append(
                {"kind": "url", "detail": f"draft PR opened by gbfleet for {branch}",
                 "url": prop.url})
        note = merged_before_note(prop)
        if note:
            try:
                self.client.post_observation(
                    item_id=item_id, kind="merged_trunk", branch=branch, reason=note)
            except Exception as exc:  # noqa: BLE001 — the PR exists; the note is best-effort
                observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff",
                             detail=f"proposed {prop.url} but could not say it follows "
                                    f"a merged PR: {exc}")
        observe.emit("wait", item=item_id, branch=branch, kind="gh_handoff_opened",
                     detail=f"{item_id} was left without a PR; proposed {prop.url}")
        return True

    def _discover_candidates(self, wave: Wave | None = None) -> None:
        """Scan for done items with a fleet.sign_off attestation naming a commit.

        GRPH-880: candidacy is a READ of a named fact, not an observation of departure.
        An item already `done` when the `--merge` wave starts is a candidate on the first
        tick — no requirement that this process saw it leave `review`.

        Scope: if `prd_id` is set, only items belonging to that PRD are candidates; else if
        `line_id` is set, only that line's items (GRPH-1719).
        On those one-scope waves, hold deps (added via `note_hold`) bypass the filter —
        they are merges that would clear a hold. A drain's `scopes` are a merge set and
        a hold does not bypass them (GRPH-2729): a PRD that did not opt in is not landed
        to clear someone else's dependency.
        """
        if not self.enabled or self.disabled_because:
            return
        self._load_verified()
        rows = self._done_rows_in_scope()
        if rows is None:
            return
        listed = {str(r.get("id") or ""): r for r in rows if isinstance(r, dict)}
        # GRPH-2833. An item that left `done` (bounced, blocked, reopened) is a new
        # candidate when it is signed off again. Kept in `_seen`, this process would
        # never ask about its PR again, and nothing would say so.
        self._seen.intersection_update(listed)
        # A scoped listing does not return a watched item whose scope left the
        # merge set. `_drop_outside_merge_set` needs that row: unread is not a
        # withdrawal, so without the read a turned-off opt-in would keep landing.
        if self.scopes is not None:
            for item_id in list(self.watching):
                if item_id in listed:
                    continue
                # An unread row stays out of `listed`. `_drop_outside_merge_set`
                # leaves a watching id it was not given, so a failed read is not
                # a withdrawal. The skip stays outside the handler: `except:
                # continue` is bandit B112.
                got = None
                try:
                    # Now (GRPH-3202): the listing left this item out, which is what an
                    # item that left `done` looks like, and a held answer would hide it.
                    got = item_now(self.client, item_id)
                except Exception:  # noqa: BLE001 — unread is not a withdrawal
                    got = None
                if isinstance(got, dict) and got.get("id"):
                    listed[item_id] = got
                    rows.append(got)
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("id") or "")
            if not item_id or item_id in self._seen:
                continue
            if _outside_item(row):
                # GRPH-3050: built somewhere else. Its owner merges it; this drain never
                # marks it ready or merges it, whatever `--merge` says. Read from the row in
                # hand, so it costs no call and is not asked about again.
                self._seen.add(item_id)
                self.watching.pop(item_id, None)
                continue
            # Scope filter: if prd_id is set, skip items not belonging to it.
            # Hold deps bypass this (they were added explicitly via note_hold).
            if self.prd_id:
                item_prd = str(row.get("prd_id") or "")
                if item_prd != self.prd_id and item_id not in self.watching:
                    continue
            elif self.line_id:
                if (str(row.get("line_id") or "") != self.line_id
                        and item_id not in self.watching):
                    continue
            elif self.scopes is not None:
                prds, lines = self.scopes
                # No `watching` bypass. A hold outside this cycle's merge set is not a
                # candidate, including one `note_hold` already named (GRPH-2729).
                if (str(row.get("prd_id") or "") not in prds
                        and str(row.get("line_id") or "") not in lines):
                    continue
            # GRPH-1719: a merge this supervisor already recorded is read from the item, so
            # a restarted process does not look the PR up again.
            # GRPH-2622. A main-merge receipt is not the end of a backport: the
            # stable cherry-pick still has to be opened. Skipping here is how a
            # restarted merger would never ask.
            if _merge_recorded(row) and not propose_mod.backport_outstanding(row):
                self._seen.add(item_id)
                self.watching.pop(item_id, None)
                receipt = propose_mod.merge_receipt(row)
                # GRPH-1645: a later process already said this receipt. Saying it
                # again is the merge event an idle drain emitted per long-merged item.
                if receipt and self._verified.get(item_id) == receipt:
                    continue
                # GRPH-1755: the skip is still a verdict the wave report names (GRPH-1709),
                # read from the row already in hand — no `gh` call, no second receipt.
                if wave is not None:
                    got = self._recorded_skip(item_id, row)
                    wave.merged[item_id] = got
                    self._say(item_id, got)
                if receipt:
                    self._verified[item_id] = receipt
                    self._save_verified()
                continue
            # GRPH-2511: a PR found MERGED at a head the sign-off does not cover was written
            # on the item once. Re-asking GitHub cannot change it, so it is read from the row:
            # the wave report still names the skip, and nothing is emitted again.
            if propose_mod.uncovered_merge(row):
                self._seen.add(item_id)
                self.watching.pop(item_id, None)
                if wave is not None:
                    got = self._recorded_uncovered(item_id, row)
                    wave.merged[item_id] = got
                    self.said[item_id] = self._said_key(got)
                continue
            # Check for fleet.sign_off attestation naming a commit.
            if not propose_mod.reviewed_commit(row):
                continue
            # Check for a PR (or propose url receipt).
            if not propose_mod.pr_selector(row):
                continue
            self._seen.add(item_id)
            self._prs[item_id] = propose_mod.pr_selector(row)
            self.watching.setdefault(item_id, str(row.get("branch") or ""))
        self._drop_outside_merge_set(listed)

    def _done_search_args(self) -> dict | None:
        """`search_items` kwargs for this merger's done listing, or None for no search.

        GRPH-2754. A `--line` run used to ask for every done item in the project and
        filter in Python (GRPH-1719). On this board that full read is tens of
        megabytes and outlasts the client's 30s deadline, so discovery returned as
        if nothing were done and a signed-off PR opened by an earlier run stayed a
        draft. The wait pass already asks with `line_id` / `scopes`; this is the
        same filter, applied before the read.

        GRPH-3228. A line's finished items only grow, and nearly all of them are already
        merged and recorded. `merge_unrecorded` leaves those, and their evidence, on the
        server. An item with a backport outstanding is still listed, and so is one whose
        PR merged at an unreviewed head: neither is a recorded merge. A watched item the
        listing leaves out is read by its id, in discovery or in `_attempt`.
        """
        args: dict = {"status": "done", "fields": "full", "limit": 10_000,
                      "merge_unrecorded": True}
        if self.prd_id:
            args["prd_id"] = self.prd_id
            return args
        if self.line_id:
            args["line_id"] = self.line_id
            return args
        if self.scopes is not None:
            prds, lines = self.scopes
            payload = (
                [{"kind": "prd", "scope": key} for key in sorted(prds)]
                + [{"kind": "line", "scope": key} for key in sorted(lines)]
            )
            if not payload:
                return None
            args["scopes"] = payload
        return args

    def _done_rows_in_scope(self) -> list[dict] | None:
        """Done rows this merger may land, or None when the listing was not read.

        None is unread, not empty: a timeout must not look like a board with
        nothing to merge. An empty merge set is a search that is not made.
        """
        kwargs = self._done_search_args()
        if kwargs is None:
            return []
        rows: list[dict] = []
        offset = 0
        limit = int(kwargs.get("limit") or 10_000)
        scoped = bool(kwargs.get("prd_id") or kwargs.get("line_id") or "scopes" in kwargs)
        unscoped = False
        while offset <= 10_000:
            page_args = dict(kwargs)
            page_args["offset"] = offset
            page_args["limit"] = limit
            if unscoped:
                page_args = {"status": "done", "fields": "full",
                             "limit": limit, "offset": offset}
            try:
                payload = self.client.call("search_items", **page_args)
            except NotPermitted as exc:
                self._disable(f"cannot read done items: {exc}")
                return None
            except ToolFailed as exc:
                if "merge_unrecorded" in kwargs and _filter_refused(exc, "merge_unrecorded"):
                    # A server older than the filter: the same scope, every done item. Asked
                    # again on the next look, so an upgraded server is used without a restart.
                    del kwargs["merge_unrecorded"]
                    continue
                if unscoped or not (scoped and _scope_arg_refused(exc)):
                    observe.emit("merge_unread", detail=f"done items unread: {exc}")
                    return None
                unscoped = True
                continue
            except ServerUnreachable as exc:
                observe.emit("merge_unread",
                             detail=f"done items unread: {exc}")
                return None
            page = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(page, list):
                return None
            rows.extend(row for row in page if isinstance(row, dict))
            if not (isinstance(payload, dict) and payload.get("has_more")):
                break
            offset += limit
        return rows

    def _drop_outside_merge_set(self, rows: dict[str, dict]) -> None:
        """Stop landing an item whose scope left this cycle's merge set (GRPH-2729).

        `tick` asks everything in `watching`, and a candidate stays there until the
        attempt is final. `scopes` is replaced every cycle from a live `watcher_merge`
        read, so without this an owner who turns the opt-in off is still merged.
        A hold is re-checked here too: accepting it while its PRD was in the set does
        not keep it once that PRD leaves (GRPH-2729). A row this read did not return
        is left — unread is not a withdrawal.
        """
        if self.scopes is None:
            return
        prds, lines = self.scopes
        for item_id in list(self.watching):
            row = rows.get(item_id)
            if not isinstance(row, dict):
                continue
            if (str(row.get("prd_id") or "") in prds
                    or str(row.get("line_id") or "") in lines):
                continue
            self._skip_line(item_id, "its PRD or line left this drain's merge set")
            self.watching.pop(item_id, None)
            self.holds.discard(item_id)
            self._seen.discard(item_id)

    def _recorded_skip(self, item_id: str, item: dict,
                       selector: str = "") -> "propose_mod.Merged":
        """The final, not-ok skip for an item whose merge is already recorded (GRPH-1709)."""
        receipt = propose_mod.merge_receipt(item)
        return propose_mod.Merged(
            item=item_id, selector=selector or propose_mod.pr_selector(item) or "",
            skipped=True, checked=("merge-receipt",),
            reason=f"already merged and recorded ({receipt})")

    def _recorded_uncovered(self, item_id: str, item: dict,
                            selector: str = "") -> "propose_mod.Merged":
        """The final skip for an item whose PR merged at an unreviewed head, as recorded on
        the item (GRPH-2511). Not a merge: `ok` stays False and no commit is claimed."""
        return propose_mod.Merged(
            item=item_id, selector=selector or propose_mod.pr_selector(item) or "",
            skipped=True, uncovered=True, checked=("uncovered-merge-recorded",),
            reason=propose_mod.uncovered_merge(item))

    def _record_uncovered(self, wave: Wave, got: "propose_mod.Merged") -> None:
        """Write the uncovered-merge skip on the item once (GRPH-2511): a `note` naming the
        PR, the merged head and the reviewed commit. Not a `url` receipt — nothing here says
        the merge is covered by review — and the item's status is left alone."""
        pr = got.url or got.selector or "the PR"
        try:
            self.client.call("update_item", id=got.item, evidence=[{
                "kind": "note",
                "detail": f"{propose_mod.UNCOVERED_MERGE_PREFIX} {pr}: {got.reason}",
                "url": got.url,
            }])
        except NotPermitted as exc:
            self._disable(f"cannot record the uncovered merge of {got.item}: {exc}")
        except (ToolFailed, ServerUnreachable) as exc:
            # Unrecorded is the old behaviour: the next process asks again. Said, not fatal.
            observe.emit("merge_unread", item=got.item,
                         detail=f"uncovered merge not recorded: {exc}")

    def _hold_merge_lease(self) -> bool:
        """May this host merge now? True only when it holds its drain's merger lease, or when
        there is no drain to share: an unscoped Merger, or a scope the server says is in no
        drain (then nothing elects a merger, and it merges as it did before drains).

        Fails CLOSED: a lease that could not be asked is not one this host holds, because two
        hosts that both read "could not ask" as "mine" are the race the lease exists to stop.
        """
        scope = self.prd_id or self.line_id
        if not (self.drain or scope):
            return True
        ask = getattr(self.client, "post_merger_lease", None)
        if ask is None:
            # A stand-in client with no REST surface (the in-process test fakes). Every real
            # `Graphban` has the method, so this is never how a drain skips the lease.
            return True
        if not self.agent_id:
            self._say_lease("merge waits: no registered agent to hold the drain's merger lease as")
            return False
        try:
            got = ask(agent_id=self.agent_id, drain=self.drain, scope="" if self.drain else scope)
        except ObservationRefused as exc:
            self._say_lease(f"merge waits: the drain's merger lease could not be asked: {exc}")
            return False
        # A drain in a sibling project is elected on and not named (`in_drain`, `drain: null`):
        # the same lease, said without the name this key may not read.
        drain = got.get("drain")
        named = f"drain {drain}" if drain else "its scope's drain (another project's)"
        if got.get("held"):
            self._say_lease(f"merging for {named}" if drain or got.get("in_drain") else "")
            return True
        # GRPH-2598. A refusal that names the missing capability is said as that,
        # not as "another host holds it" — nobody does, and the reason is the point.
        why = str(got.get("reason") or "")
        if "lacks gh" in why:
            # GRPH-3143. A login that could not be read is not a host with no gh, and the
            # reason names the limit and its reset when that is what stopped the reading.
            unread = (wt_mod.gh_hold(self.repo, limit="rest") if self.gh_unread is None
                      else self.gh_unread)
            self._say_lease(f"merge waits: {unread or why}")
            return False
        self._say_lease(f"merge waits: {named} is merged by "
                        f"{got.get('holder') or 'another host'} (lease until "
                        f"{got.get('expires_at') or 'unknown'})")
        return False

    def _say_lease(self, text: str) -> None:
        if text == self.lease_said:
            return
        self.lease_said = text
        if text:
            observe.emit("merge_lease", drain=self.drain, detail=text)

    def _release(self) -> str | None:
        """The project's release ref ("" when unset), or None when it could not be read."""
        try:
            roster = self.client.call("fleet_status")
        except NotPermitted as exc:
            self._disable(f"cannot read the release ref: {exc}")
            return None
        except (ToolFailed, ServerUnreachable) as exc:
            observe.emit("merge_unread", item="", detail=f"release ref: {exc}")
            return None
        self.merge_method = self._merge_method()
        return propose_mod.release_ref(roster if isinstance(roster, dict) else None)

    def _merge_method(self) -> str:
        """`gitops.merge_method` from `get_context`, read where `gitops.base_branch` is
        (GRPH-1428). Unreadable is `squash` — what the supervisor always passed — and is
        said so, rather than folded silently into "unset"."""
        try:
            ctx = self.client.call("get_context")
        except Exception as exc:  # noqa: BLE001 - an unread method is `squash`, not fatal
            observe.emit("merge_unread", item="", detail=f"merge method: {str(exc)[:80]}")
            ctx = None
        return propose_mod.merge_method(ctx if isinstance(ctx, dict) else None)

    def _attempt(self, wave: Wave, item_id: str,
                 release: str = "") -> "propose_mod.Merged | None":
        try:
            # GRPH-3202. Asked of the server, now. A done item nothing links to keeps its
            # answer for `item_cache.DONE_TRUST_S`, and an item somebody else bounced or
            # reopened is in no `status=done` listing, so no row would say it had moved:
            # the held answer would still read `done` and the bounced item would be merged.
            item = item_now(self.client, item_id)
        except NotPermitted as exc:
            self._disable(f"cannot read {item_id}: {exc}")
            return None
        except (ToolFailed, ServerUnreachable) as exc:
            observe.emit("merge_unread", item=item_id, detail=str(exc))
            self._skip_line(item_id, f"the item could not be read: {exc}")
            return None
        status = str(item.get("status") or "")
        if _outside_item(item):
            # GRPH-3050: never merged or marked ready by a drain (see the scan above).
            self.watching.pop(item_id, None)
            self._seen.add(item_id)
            return None
        if status != "done":
            # Bounced, or still moving. Not a candidate — a bounce is a verdict, not a
            # merge miss (GRPH-880).
            self.watching.pop(item_id, None)
            return None
        selector = propose_mod.pr_selector(item) or self.watching.get(item_id, "")
        if propose_mod.merge_receipt(item) and not propose_mod.backport_outstanding(item):
            # GRPH-1709: this merge landed and was written down, so there is nothing left to
            # ask GitHub — and every call this would make shares one rate limit with every
            # other drain on the account. When `view` misses under that limit the pass reads
            # GRPH-1457's stuck state and proposes a SECOND PR for an already-merged head,
            # then logs "proposed #1847; merge is attempted next tick" on every cycle after.
            # Skipped, which is final: the item leaves `watching` and no later tick re-asks.
            self.watching.pop(item_id, None)
            return self._recorded_skip(item_id, item, selector)
        if propose_mod.merge_receipt(item) and propose_mod.backport_outstanding(item):
            # GRPH-2622. Main has landed. Stable has not. Returning the recorded
            # skip here would drop the cherry-pick on every later tick.
            held = self._box_hold(item)
            if held:
                return propose_mod.held_merge(item_id, selector, "", held)
            return self._advance_backport(wave, item)
        if propose_mod.uncovered_merge(item):
            # GRPH-2511: already found merged at an unreviewed head and written down.
            self.watching.pop(item_id, None)
            return self._recorded_uncovered(item_id, item, selector)
        got = propose_mod.merge(
            self.repo, item_id, selector,
            reviewed=propose_mod.reviewed_commit(item),
            green=propose_mod.green_commits(item),
            paths=item.get("touchpoints") or [],
            release=release,
            method=getattr(self, "merge_method", "squash"),
            scans=propose_mod.scans_clean_verdicts(item),
            local_full=self._local_full(item),
            red=propose_mod.red_commits(item),
            siblings=propose_mod.pr_receipts(item),
            # Lazy: only read when the PR has files outside this item's own touchpoints.
            covering=lambda: self._covering(item_id, item),
            # A recorded URL that cannot be viewed is not "no PR": look the branch up
            # before giving up (GRPH-1348). `view` already does this when the selector
            # IS the branch.
            branch=str(item.get("branch") or ""),
            hold=lambda: self._box_hold(item),
            keep_current=propose_mod.kept_green(item),
            client=self.client,
        )
        if not got.ok and (got.reason or "").startswith(propose_mod.GH_UNAUTHENTICATED):
            # GRPH-2588: one drain notice naming the missing credential, not only a
            # per-item reason. The item is left alone: nothing is reopened or rebuilt.
            self._notice_gh_unauthenticated(got.reason)
        # GRPH-2598. The call. A `gh` failure is not "no PR": do not propose, and
        # do not take the item out of done. `skipped` false keeps it due. `_say`
        # emits the ordinary merge failure; nothing else is written on the item.
        # This is checked before the rate-limit hold: an auth failure is this host,
        # and a spent GitHub limit is the account. Neither is "no PR".
        from .until_merge import gh_merge_failure
        if gh_merge_failure(got.reason or ""):
            return replace(got, skipped=False, ok=False)
        if propose_mod.is_rate_limit_hold(got.reason or ""):
            # GRPH-2636. Reading the PR died on the limit. Do not open another, and
            # do not leave `done`: the limit resets, and the item stays watched.
            if got.skipped:
                got = replace(got, skipped=False)
        elif got.skipped and got.reason.startswith("no PR for"):
            # GRPH-1457: commits on a branch with no PR are proposed here. A PR that opens
            # stays watched for the next tick. One that cannot be opened is terminal; the
            # caller takes the item out of done (GRPH-1348).
            got = self._propose_unproposed(item_id, item, got)
            if not got.ok and (got.reason or "").startswith(propose_mod.GH_UNAUTHENTICATED):
                self._notice_gh_unauthenticated(got.reason)
        got = propose_mod.close_after_merge(self.repo, got)
        if got.ok and got.commit:
            got = self._require_on_default(got)
        if got.ok and got.commit:
            got = self._record(wave, got)
            if propose_mod.marked_for_stable(item):
                # The receipt just written is not on this in-memory item yet.
                held = self._box_hold(item)
                if held:
                    # A person merged it with the box off: the stable PR waits for the box.
                    return propose_mod.held_merge(item_id, got.selector, got.url, held)
                stable_hold = self._advance_backport(wave, item, main_commit=got.commit)
                if stable_hold:
                    return stable_hold
        if got.uncovered and got.skipped and not got.ok:
            self._record_uncovered(wave, got)
        if got.conflicts or got.rereview:
            self._bounce(wave, item_id, got)
        elif _should_leave_done(got):
            self._leave_done(wave, item_id, got)
        return got

    def _box_hold(self, item: dict) -> tuple[str, str] | None:
        """Why this item's PRD keeps the watcher from merging it, or None (GRPH-3529)."""
        prd = str(item.get("prd_id") or "")
        if not (self.follow_prd_box and prd):
            return None
        try:
            got = self.client.call("get_prd", prd_id=prd)
        except (ToolFailed, NotPermitted, ServerUnreachable, ProtocolError) as exc:
            why = str(exc)
        else:
            if isinstance(got, dict) and "watcher_merge" in got:
                if got["watcher_merge"]:
                    return None
                return (propose_mod.WATCHER_MERGE_OFF,
                        f'{prd}\'s "Watcher may merge" box is off')
            why = "the reply carried no watcher_merge"
        return (propose_mod.WATCHER_MERGE_UNREAD,
                f"held: {prd}'s watcher_merge could not be read ({why}); asked again")

    def _say_rate_limit(self, item_id: str, reason: str) -> None:
        """Log a spent GitHub limit once per distinct sentence (GRPH-2636)."""
        if self._rate_said.get(item_id) == reason:
            return
        self._rate_said[item_id] = reason
        observe.emit("wait", item=item_id, kind="github_rate_limited", detail=reason)

    def _notice_gh_unauthenticated(self, reason: str) -> None:
        """Say ONCE per run that gh holds no credential (GRPH-2588). Repeating it for every
        item on every tick would bury it; saying it only in per-item reasons hid it."""
        if getattr(self, "_gh_auth_noticed", False):
            return
        self._gh_auth_noticed = True
        observe.emit("wait", item="", kind="gh_unauthenticated",
                     detail=f"the merge pass cannot ask GitHub: {reason}. Signed-off items "
                            f"stay done and nothing is rebuilt; {propose_mod.GH_AUTH_FIX}")

    def _propose_unproposed(self, item_id: str, item: dict,
                            got: "propose_mod.Merged") -> "propose_mod.Merged":
        """GRPH-1457: a `done` item whose branch carries commits and has no PR gets one.

        The same path as a normal reap (`propose_mod.propose`). Never a silent skip: when it
        cannot be opened, a `wait` naming the item is emitted. The returned outcome is neither
        `skipped` nor `ok`. The caller then takes the item out of `done` (GRPH-1348) — staying
        `done` with no PR is the defect this used to leave behind. Once a PR exists the next
        tick merges it through the usual checks, and that outcome stays watched.
        """
        branch = str(item.get("branch") or "").strip()

        def stuck(why: str) -> "propose_mod.Merged":
            observe.emit("wait", item=item_id, branch=branch, kind="done_without_pr",
                         detail=f"{item_id} is done but its work has no PR: {why}")
            return propose_mod.Merged(item=item_id, selector=got.selector,
                                      reason=f"done without a PR; {why}")

        recorded = _branch_pr_receipt(item, branch)
        if recorded:
            # A PR is already on the ledger. Do not open a second one.
            if not _lookup_is_a_plain_miss(got.reason or ""):
                # GRPH-2588: gh could not be asked. Held, and the reason does not
                # carry a leave-done marker, so the item stays `done`.
                tail = _lookup_tail(got.reason or "") or "no reason given"
                return propose_mod.Merged(
                    item=item_id, selector=got.selector,
                    reason=f"held: {item_id} records {recorded} for "
                           f"{branch or 'the item'}, but gh could not view it or "
                           f"open one ({tail})")
            # GRPH-2561: a failed lookup is not "done without a PR". The reason
            # names the PR that could not be viewed, and the item leaves `done`.
            why = f"the PR on record for {branch or 'the item'} ({recorded}) could not be " \
                  f"viewed: {got.reason}"
            observe.emit("wait", item=item_id, branch=branch, kind="pr_not_viewable",
                         detail=f"{item_id}: {why}")
            return propose_mod.Merged(item=item_id, selector=got.selector, reason=why)
        if not branch:
            return stuck("the item names no branch to propose")
        base = self.base or "main"
        try:
            # GRPH-2561: the strict count, at the ref this repository can read the branch
            # by. `commits_beyond_base` reads a failed rev-list as 0, which turned a branch
            # only the remote holds into "no commits beyond".
            ref = wt_mod.branch_ref(self.repo, branch)
            ahead = wt_mod.count_beyond_base(self.repo, ref, base)
        except wt_mod.RemoteNotAsked as exc:
            # The remote did not answer. That says nothing about the item, so it is not
            # taken out of `done`: a wait names it and the next tick asks again.
            why = f"could not compare {branch} with {base}: {exc}"
            observe.emit("wait", item=item_id, branch=branch, kind="branch_not_compared",
                         detail=f"{item_id} is done with no PR found, and {why}")
            return propose_mod.Merged(item=item_id, selector=got.selector,
                                      reason=f"{why}; asked again next tick")
        except Exception as exc:  # noqa: BLE001 - unreadable is a wait, not a skip
            return stuck(f"could not compare {branch} with {base}: {exc}")
        if ahead <= 0:
            return stuck(f"{branch} has no commits beyond {base} to propose")
        title, body = propose_mod.describe(
            branch, [item_id], propose_mod.title_subject(self.repo, ref, base) or "")
        prop = propose_mod.propose(self.repo, branch, base, title=title, body=body,
                                   head=_branch_head(self.repo, ref) or "",
                                   items=[item_id])
        if not prop.url:
            if (prop.reason or "").startswith(propose_mod.GH_UNAUTHENTICATED):
                # GRPH-2588: gh could not be asked, which says nothing about this branch.
                # Held, not "done without a PR": the item stays `done` and stays watched.
                return propose_mod.Merged(item=item_id, selector=got.selector,
                                          reason=prop.reason)
            if propose_mod.is_rate_limit_hold(prop.reason or ""):
                # GRPH-2636. Opening the PR died on the limit. Not "done without a PR":
                # that sentence is what `_leave_done` blocks a person for.
                reason = prop.reason or ""
                if not reason.startswith(propose_mod.GH_RATE_LIMITED):
                    reason = propose_mod.rate_limit_reason("pr create", reason)
                return propose_mod.Merged(item=item_id, selector=got.selector, reason=reason)
            recorded = _recorded_pr_for_branch(item, branch)
            if recorded:
                # GRPH-2588: the item records a PR for this very branch. A lookup and a
                # create that both failed are gh failing, not proof there is no PR.
                return propose_mod.Merged(
                    item=item_id, selector=got.selector,
                    reason=f"held: {item_id} records {recorded} for {branch}, but gh could "
                           f"not view it or open one ({prop.reason or 'no reason given'})")
            return stuck(prop.reason or "gh opened no PR")
        try:
            self.client.post_observation(item_id=item_id, kind="pr_opened",
                                         branch=branch, url=prop.url)
        except Exception as exc:  # noqa: BLE001 - the PR exists; the receipt is best-effort
            observe.emit("wait", item=item_id, branch=branch, kind="done_without_pr",
                         detail=f"proposed {prop.url} but could not record it: {exc}")
        observe.emit("wait", item=item_id, branch=branch, kind="done_without_pr_proposed",
                     detail=f"{item_id} was done with no PR; proposed {prop.url}")
        return propose_mod.Merged(item=item_id, selector=prop.url, url=prop.url,
                                  reason=f"proposed {prop.url}; merge is attempted next tick")

    def _local_full(self, item: dict) -> bool:
        """Whether the builder's full local runs stand in for CI (GRPH-1415, GRPH-1429). The
        receipt check runs first, so an item with no full passing local run never reads the
        rule; otherwise ONE read of `build.test_scope` gives both the mode and the engines."""
        if not propose_mod.any_full_local_receipt(item):
            return False
        mode, engines = self._test_scope_rule()
        return mode == "agent_full" and propose_mod.full_local_receipts(item, engines)

    def _test_scope_rule(self) -> tuple[str, list[str]]:
        """The project's `build.test_scope` mode and `engines`, from one `get_rule_toggles`
        call. Anything unreadable — a client not allowed the tool, a server that does not
        carry the rule — is `agent_and_pr`, the stricter reading: a merge is never loosened by
        not knowing. An unset or malformed `engines` is postgres and sqlite."""
        default = list(propose_mod.LOCAL_ENGINES)
        try:
            got = self.client.call("get_rule_toggles")
        except (NotPermitted, ToolFailed, ServerUnreachable):
            return "agent_and_pr", default
        for t in (got or {}).get("toggles") or []:
            if t.get("rule_id") != "build.test_scope":
                continue
            params = t.get("params")
            value = params.get("value") if isinstance(params, dict) else None
            value = value if isinstance(value, dict) else {}
            mode = str(value.get("mode") or "agent_and_pr")
            eng = value.get("engines")
            if (isinstance(eng, list) and eng
                    and all(isinstance(e, str) and e.strip() for e in eng)):
                return mode, [e.strip().lower() for e in eng]
            return mode, default
        return "agent_and_pr", default

    def _bounce(self, wave: Wave, item_id: str, got: "propose_mod.Merged") -> None:
        """Send the item back to its author (GRPH-1389).

        A rebase conflict, or a head that is no longer the signed-off commit. The fleet
        credential cannot bounce without `agent_id`: the server refuses an unidentified
        caller, the item stays `done`, and the PR remains mergeable.
        """
        try:
            self.client.call("bounce", id=item_id, reason=got.reason, agent_id=self.agent_id,
                             failure_class="delivery")
            self.watching.pop(item_id, None)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            if isinstance(exc, ToolFailed) and NO_MERGE_PENDING in str(exc):
                # GRPH-1929. The server's gate found no pending-PR receipt it recognises
                # (the PR was recorded with other wording). That answer does not change on
                # the next tick, so asking again logs the same FAILED line every cycle while
                # the ledger says `done` for work that is not on the base. Block the item
                # with the reason, as `_leave_done` does, and stop watching it.
                self._block(wave, item_id, got.reason, exc)
                return
            if isinstance(exc, NotPermitted):
                # GRPH-2359. Refused by this process's own allowlist: no later tick holds a
                # tool this one lacked, so the item would sit in `watching` for ever, done with
                # its PR open. Block it with the reason, which says so on the ledger.
                self._block(wave, item_id, got.reason, exc)
                return
            wave.failures.append(f"{item_id}: {got.reason} (could not bounce: {exc})")
            return
        # GRPH-1577. `bounce` stores `bounce_reason` and sets `next`. That field is not
        # evidence: the next builder reads the item's notes. The reason already names the
        # conflicting files, or the commits when the head moved. A refused note leaves the
        # bounce standing — the item is already `next`.
        try:
            # GRPH-2608. The next builder reads the notes, not bounce_reason. A renumber
            # the merger could not do has to start with that phrase, unprefixed, so the
            # sentence the spec names is the sentence on the item. Every other bounce
            # keeps the "reopened to next" prefix the existing notes assert.
            from .migration_renumber import REFUSE_PREFIX
            detail = got.reason if (got.reason or "").startswith(REFUSE_PREFIX) else (
                f"gbfleet: reopened to next — {got.reason}")
            self.client.call("update_item", id=item_id, evidence=[{
                "kind": "note",
                "detail": detail,
            }])
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            wave.failures.append(
                f"{item_id}: reopened to next but the note was not recorded ({exc})")

    def _block(self, wave: Wave, item_id: str, reason: str, refused: Exception) -> None:
        """Block a `done` item the server will not bounce (GRPH-1929). Reported once."""
        try:
            self.client.call("update_item", id=item_id, status="blocked",
                             blocker=merge_blocker(reason), evidence=[{
                                 "kind": "note",
                                 "detail": f"gbfleet: blocked, merge did not land — {reason}",
                             }])
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            wave.failures.append(
                f"{item_id}: {reason} (could not bounce: {refused}; could not block: {exc})")
            if isinstance(exc, NotPermitted) and isinstance(refused, NotPermitted):
                # GRPH-2359: neither write is in this client's allowlist, so no tick can
                # change the outcome. Reported above; stop asking.
                self.watching.pop(item_id, None)
            return
        self.watching.pop(item_id, None)
        wave.failures.append(f"{item_id}: {reason} (bounce refused, blocked instead: {refused})")

    def _covering(self, item_id: str, item: dict) -> list[str]:
        """Touchpoints of the OTHER done items on this item's branch whose sign-off names the
        same commit (GRPH-1408). Their files may ride in the PR; anyone else's may not."""
        branch = str(item.get("branch") or "")
        reviewed = propose_mod.reviewed_commit(item)
        if not branch or not reviewed:
            return []
        args = {"status": "done", "fields": "full", "limit": 10_000}
        try:
            try:
                payload = self.client.call("search_items", branch=branch, **args)
            except ToolFailed as exc:
                if not _filter_refused(exc, "branch"):
                    raise
                # GRPH-3228: a server older than the filter. The rows are matched below.
                payload = self.client.call("search_items", **args)
        except (NotPermitted, ToolFailed, ServerUnreachable):
            return []
        rows = payload.get("results") if isinstance(payload, dict) else None
        out: list[str] = []
        for row in rows or []:
            if not isinstance(row, dict) or row.get("id") == item_id:
                continue
            if str(row.get("branch") or "") != branch:
                continue
            if not propose_mod.same_commit(propose_mod.reviewed_commit(row), reviewed):
                continue
            out.extend(str(p) for p in (row.get("touchpoints") or []))
        return out

    def _require_on_default(self, got: "propose_mod.Merged") -> "propose_mod.Merged":
        """Record a merge only when its commit is on the default branch (GRPH-1348).

        `None` from `commit_on_default` — no base, or no such ref in this clone — keeps the
        merge. The fixtures that merge against `/tmp/does-not-matter` have no ref, and a
        check that failed closed there would refuse every one of them. `False` is a merge
        commit the trunk does not contain: drop `ok` so `_record` does not write the receipt
        that later ticks treat as landed.
        """
        base = (self.base or "").strip()
        if not base or not got.commit:
            return got
        refreshed = True
        if self.remote:
            # A squash SHA that just landed is not in this clone until the base is fetched.
            # Skipping this reads a good merge as absent and takes the item back out of done.
            refreshed = wt_mod.refresh_ref(self.repo, self.remote, self.base)
        verdict = commit_on_default(self.repo, got.commit, base)
        if verdict is False and not refreshed:
            # GRPH-2909. The fetch failed, so `base` is whatever this clone last saw, and
            # a squash SHA that landed since is not an object here. "Not an ancestor" would
            # be a guess about a ref we could not read: keep the merge, say why, once.
            if got.item not in self._base_fetch_said:
                self._base_fetch_said.add(got.item)
                observe.emit(
                    "merge_unchecked", item=got.item,
                    detail=(f"{got.item}: fetching {base} failed, so merge commit "
                            f"{got.commit[:12]} could not be checked against it; "
                            f"the merge is kept"))
            return got
        if verdict is False:
            return replace(
                got, ok=False, skipped=True,
                reason=f"merge commit {got.commit[:12]} is not an ancestor of {base}",
            )
        return got

    def _leave_done(self, wave: Wave, item_id: str, got: "propose_mod.Merged") -> None:
        """Take an item whose merge did not land back out of `done` (GRPH-1348).

        Bounce to `next` when the server allows it (this fleet opened the PR and no merge
        receipt is recorded). A signed-off item with no PR cannot be bounced — the server
        says no merge is pending — so it is blocked with the reason instead. Either way the
        drain log names the item and the reason. Both writes failing is a wave failure; the
        item stays watched so the next tick can try again, unless the outcome is already
        final and `tick` drops it.
        """
        reason = got.reason or "merge did not land"
        observe.emit("merge_left_done", item=item_id, detail=f"{item_id}: {reason}")
        try:
            self.client.call("bounce", id=item_id, reason=reason, agent_id=self.agent_id,
                             failure_class="delivery")
        except (NotPermitted, ToolFailed, ServerUnreachable):
            try:
                self.client.call("update_item", id=item_id, status="blocked",
                                 blocker=merge_blocker(reason), evidence=[{
                                     "kind": "note",
                                     "detail": f"gbfleet: blocked, merge did not land — {reason}",
                                 }])
            except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
                wave.failures.append(f"{item_id}: {reason} (could not leave done: {exc})")
                return
            self.watching.pop(item_id, None)
            return
        self.watching.pop(item_id, None)
        try:
            self.client.call("update_item", id=item_id, evidence=[{
                "kind": "note",
                "detail": f"gbfleet: reopened to next — {reason}",
            }])
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            wave.failures.append(
                f"{item_id}: reopened to next but the note was not recorded ({exc})")

    def _advance_backport(self, wave: Wave, item: dict,
                          main_commit: str = "") -> propose_mod.Merged | None:
        """Open or land the stable cherry-pick for one item (GRPH-2622).

        A conflict reopens the same item to `next`. That is not `bounce`: the
        server refuses a bounce once the main merge receipt is on the row.
        """
        item_id = str(item.get("id") or "")
        try:
            from .until_merge import advance_stable_backport
            result = advance_stable_backport(
                self.repo, item,
                green=propose_mod.green_commits(item),
                main_commit=main_commit,
                hold=lambda: self._box_hold(item),
            )
        except Exception as exc:  # noqa: BLE001 — a backport miss is not a failed main merge
            observe.emit("merge_unread", item=item_id,
                         detail=f"backport not advanced: {exc}")
            return None
        if result is None:
            return None
        if result.held:
            return propose_mod.held_merge(item_id, result.branch, result.pr, result.held)
        if not result.write:
            return None
        self._write_backport(item_id, result)
        if result.state == "on_stable":
            self._seen.add(item_id)
            self.watching.pop(item_id, None)
        elif result.reopen:
            self._seen.discard(item_id)
            self.watching.pop(item_id, None)
        return None

    def _write_backport(self, item_id: str, result) -> None:
        note = f"gbfleet: backport {result.state} — {result.reason}".strip()
        evidence: list[dict] = [{"kind": "note", "detail": note[:500]}]
        if result.state == "on_stable" and result.stable_commit:
            # Not a main-merge receipt: the detail must not start with
            # "merged by gbfleet:".
            evidence.append({
                "kind": "url",
                "detail": f"{propose_mod.BACKPORT_MERGED_DETAIL} {result.stable_commit[:12]}",
                "url": result.pr,
                "commit": result.stable_commit,
            })
        fields: dict = {"id": item_id, "backport": result.column(), "evidence": evidence}
        if result.reopen:
            fields["status"] = "next"
            # The column is what the next cut reads. `branch` is what a reviewer
            # fetches, and only a planner may write it. An unidentified fleet key
            # refuses the whole update, which would also drop the conflict state.
            if self.agent_id and result.branch:
                fields["branch"] = result.branch
        try:
            self.client.call("update_item", **fields)
        except NotPermitted as exc:
            self._disable(f"cannot record the backport of {item_id}: {exc}")
        except (ToolFailed, ServerUnreachable) as exc:
            observe.emit("merge_unread", item=item_id,
                         detail=f"backport not recorded: {exc}")

    def _record(self, wave: Wave, got: "propose_mod.Merged") -> "propose_mod.Merged":
        """The receipt. `commit` is on the row so `deps._commits` reads the merge commit as
        one of the item's attested commits — the squash SHA is the only one the trunk has.

        A `url` row, not an attestation: this credential holds no `gate` scope, so an
        attestation is refused to it, and nobody ran anything at the squash SHA anyway — it
        was observed to land. The server keeps `commit` on a `url` for exactly this row
        (items.normalize_evidence, pinned in backend/tests/test_merge_receipt.py); it was
        bounced once for writing a field the server stripped while the fake ledger here kept
        it, so the fakes in the tests now drop what the server drops."""
        try:
            detail = (f"merged by gbfleet: squash of {got.selector or 'the PR'} landed as "
                      f"{got.commit[:12]}")
            generated = tuple(getattr(got, "generated", ()) or ())
            if generated:
                detail += " (generated files allowed: " + ", ".join(generated) + ")"
            self.client.call("update_item", id=got.item, evidence=[{
                "kind": "url",
                "detail": detail,
                "url": got.url,
                "commit": got.commit,
            }])
        except NotPermitted as exc:
            self._disable(f"merged {got.item} but cannot record it: {exc}")
            wave.failures.append(f"{got.item}: merged as {got.commit[:12]} but not recorded "
                                 f"({exc})")
        except (ToolFailed, ServerUnreachable) as exc:
            wave.failures.append(f"{got.item}: merged as {got.commit[:12]} but not recorded "
                                 f"({exc})")
        return got

    def _load_verified(self) -> None:
        if self._verified_loaded:
            return
        self._verified_loaded = True
        path = self.verified_path
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(data, dict):
            self._verified = {str(k): str(v) for k, v in data.items() if v}

    def _save_verified(self) -> None:
        path = self.verified_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # GRPH-2320: replace, not rewrite. The service kills `until` on a timer, and a
            # half-written file reads as no receipts at all — every one said again.
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._verified), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            return

    @staticmethod
    def _said_key(got: "propose_mod.Merged") -> str:
        return f"{got.ok}|{got.pending}|{got.skipped}|{got.reason}|{got.release}"

    def _skip_line(self, item_id: str, reason: str, selector: str = "") -> None:
        """One log line naming the item, the PR and why it is unmerged (GRPH-2833).

        Said again only when the reason changes."""
        selector = selector or self._prs.get(item_id, "")
        line = (f"merge skipped {item_id} {propose_mod._pr_ref(None, selector)}: "
                f"{' '.join(reason.split())}")
        if self._skip_said.get(item_id) == line:
            return
        self._skip_said[item_id] = line
        observe.emit("merge_skipped", item=item_id, detail=line)

    def _skip_watched(self, reason: str) -> None:
        """The pass is stopping short: every PR still watched is named (GRPH-2833)."""
        for item_id in list(self.watching):
            self._skip_line(item_id, reason)

    def _say(self, item_id: str, got: "propose_mod.Merged") -> None:
        # A recorded or already-MERGED PR is not one left unmerged.
        if not (got.ok or got.uncovered or got.checked == ("merge-receipt",)):
            self._skip_line(item_id, got.reason or "no reason given",
                            got.url or got.selector)
        key = self._said_key(got)
        if self.said.get(item_id) == key:
            return
        self.said[item_id] = key
        observe.emit("merge", item=item_id, ok=got.ok, pending=got.pending,
                     skipped=got.skipped, commit=got.commit, url=got.url,
                     checked=list(got.checked), release=got.release, detail=got.reason)

    def _disable(self, why: str) -> None:
        self._skip_watched(f"merging disabled: {why}")
        self.disabled_because = why
        observe.emit("merge_disabled", detail=why)


def substitution(asked: str | None, answered: str | None,
                 adapter: str = "") -> tuple[str, str] | None:
    """`(asked, answered)` when a child ran a model nobody chose, else None (GRPH-982).

    THREE INPUTS THAT ARE NOT SUBSTITUTIONS, and keeping them out is the whole care here:

    * the two agree — the ordinary case;
    * nothing was asked for (the vendor default was accepted), so there is no claim to break;
    * nothing answered — a truncated or absent stream. "We could not read it" is not "it ran
      something else", and reporting it as one would manufacture a finding out of an absence,
      which is the defect this item belongs to.

    Only the fourth case — both known, and different — is a substitution. `-m` is passed
    through unchecked by at least one vendor and an unknown name is replaced by the configured
    default with no warning anywhere, so this is the only place a wave can learn it ran
    something the operator did not pick.

    `adapter`, when given, lets a vendor say an alias came back under its wire name
    (GRPH-2308: `claude --model sonnet` answers as `claude-sonnet-5-5`). That is the same
    model under a longer spelling, not a substitution.
    """
    asked, answered = str(asked or ""), str(answered or "")
    if not asked or not answered or asked == answered:
        return None
    if adapter and adapters.same_model(adapter, asked, answered):
        return None
    return asked, answered


def _attempt_window(child: Child) -> tuple[float, float]:
    """Unix seconds `[start, end]` of this child's life.

    `started_at` is monotonic, taken when the child was spawned (`spawn._started_wall`).
    The end is this reading; the start is that many wall seconds earlier. Chat files
    Qwen wrote during the attempt fall inside it. A reversed span matches nothing.
    """
    end = time.time()
    elapsed = max(0.0, time.monotonic() - child.started_at)
    return end - elapsed, end


def _report_exits(children: list[Child], client: Graphban, wave: "Wave | None" = None,
                  *, ledger: Graphban | None = None) -> None:
    """PRD-38 D3, the exit report: what only this process saw about a child that has ended.

    Here rather than in `_reap_all` because reaping is the END of a wave and a child that
    exits in minute two of an hour would otherwise be reported an hour late, or not at all if
    the supervisor dies first. `watch_tick` runs in both loops, so both get it.

    Addressed by the SEAT's row id, which is what the roster gives this process; the
    delegation id is the server's business and it binds the two itself. A child that never
    registered has no seat id and is skipped — there is no attempt to report, and that
    silence is already the load-bearing signal `registration_latency` exists to carry.

    **Turns and tokens come from the vendor's own result record**, parsed by
    `adapters.result_facts`. A vendor with no reader, or a record that could not be read,
    leaves the columns null, which the page renders as "not reported" — never as zero.
    For qwen-code, an empty stream is filled from Qwen's usage ledger when exactly one
    session was written for that worktree during the attempt (GRPH-2715). The attempt
    then says `token_source` `ledger`. Zero sessions, or more than one, stay null and
    the reason is appended to `exit_meaning`. A stream that already carries usage wins,
    and says `stream`.
    """
    for child in children:
        if child.running or child.reported:
            continue
        # Marked before the post, not after: a post that fails returns None by design, and
        # retrying it every tick for the life of the wave would turn one lost measurement
        # into a loop.
        child.reported = True
        code = child.process.poll()
        # What the vendor's own result record says this run cost (PRD-38 D3). A vendor that
        # prints nothing contributes nothing here and its token fields stay NULL, which the
        # page renders as "not reported" — never as zero.
        stdout = child.stdout_text()
        facts = adapters.result_facts(child.adapter, stdout)
        # GRPH-2662. Qwen's usage ledger is what ran. The `-o json` init event can echo
        # the request while the ledger records a different model, so the ledger wins when
        # it can be read and the stream stays the fallback when it cannot. Never copy the
        # request into this field: a missing file is an absent served model, not a match.
        served = ""
        ledger_reason = ""
        if child.adapter == "qwen-code":
            found = served_model_of(stdout)
            served = found or ""
            # GRPH-2715. A stream that carries usage is the measurement. A stream that
            # carries none — a child killed before it finished the JSON array — is filled
            # from the usage ledger only when exactly one chat session was written for
            # this worktree during the attempt. Any other count stays null.
            if "tokens_in" in facts or "tokens_out" in facts:
                # bandit B105: the key `token_source` matches its password-name list.
                facts = {
                    **facts,
                    "token_source": "stream",  # nosec B105 — a measurement label, not a password
                }
            else:
                start, end = _attempt_window(child)
                usage = ledger_usage(str(child.worktree), start, end)
                if "tokens_in" in usage and "tokens_out" in usage:
                    extra = {
                        "tokens_in": usage["tokens_in"],
                        "tokens_out": usage["tokens_out"],
                        "token_source": "ledger",  # nosec B105 — a measurement label, not a password
                    }
                    if "model" not in facts and usage.get("model"):
                        extra["model"] = usage["model"]
                    if not served and usage.get("model"):
                        served = str(usage["model"])
                    facts = {**facts, **extra}
                else:
                    ledger_reason = str(usage.get("reason") or "ledger: no session")
        if served:
            facts = {**facts, "served_model": served}
        if wave is not None and (facts or served):
            # Kept HERE rather than recomputed at the end of the wave: the vendor's record
            # lives only in this child's stdout and the wave summary has no other route to
            # it. It does NOT depend on running before the reap — the log sits in the
            # workspace's `logs/` directory and the reap removes the worktree beside it, so
            # the two are ordered by what the POST needs, not by what this reading needs.
            wave.spend[child.branch] = {"adapter": child.adapter, **facts}
            if served:
                wave.served[child.branch] = served
            _report_child_spend(wave, ledger if ledger is not None else client, child, facts)
            # GRPH-982. The model that ANSWERED against the one that was asked for. `-m` is
            # passed through unchecked by at least one vendor and an unknown name is replaced
            # by the configured default with no warning anywhere — so a wave can run a model
            # nobody chose and report the one they typed. The usage record, when present,
            # is that answer (GRPH-2662); the stream is the answer only when the record is
            # not. Recorded only when both are known and they DIFFER: "we could not read it"
            # is not a substitution, and flagging it as one would manufacture a finding
            # out of an absence.
            answered = served or facts.get("model")
            swap = substitution(child.model, answered, child.adapter)
            if swap is not None:
                wave.substituted[child.branch] = swap
                if served and served != (child.model or ""):
                    # One log line per child. The drain notice below is once per run.
                    observe.emit(
                        "model_substituted",
                        requested=child.model or "",
                        served=served,
                        branch=child.branch,
                        adapter=child.adapter,
                    )
                    if not wave.model_notice:
                        wave.model_notice = substitution_notice(child.model or "", served)
        if not child.seat_id:
            # No seat, so there is no attempt row to address — but the run still COST
            # something, and the wave summary is entitled to it (GRPH-834). The seat guard
            # used to sit at the top of this loop and skipped the reading as well as the
            # posting, so a child whose registration never landed spent tokens that nothing
            # counted.
            continue
        meaning = _exit_meaning(
            child, code,
            unreadable=(wave.review_unreadable.get(child.branch)
                        if wave is not None else None))
        if ledger_reason:
            # Keep the reason: `_exit_meaning` already fills the column, and appending
            # after a 256-character note would truncate the only fact this gap has.
            note = f"; {ledger_reason}" if meaning else ledger_reason
            room = 256 - len(note)
            meaning = f"{meaning[:room]}{note}" if room > 0 else ledger_reason[:256]
        client.post_attempt(
            enrolment_id=child.seat_id,
            adapter=child.adapter,
            binary_version=child.binary_version or None,
            wall_seconds=int(time.monotonic() - child.started_at),
            turn_budget=child.turn_budget,
            exit_meaning=meaning,
            diff_shape=child.diff_shape,
            # GRPH-2981: on the exit post already sent, so no call is added. None is dropped
            # by the server's merge, which reads as not measured.
            setup_seconds=getattr(child, "setup_seconds", None),
            test_seconds=(timed_test_seconds(child.log_dir)
                          if getattr(child, "log_dir", None) else None),
            **facts,
            **_session_post(child),
        )
        _report_batch_sessions(child, client)


def _report_batch_sessions(child: Child, client: Graphban) -> None:
    """The batch worker's session, on the attempt record of every OTHER item it claimed.

    GRPH-2454 (P125 Batched hotspots). The exit post above lands on the seat this child's
    roster row names, which is one item's. The server reads a rework's session off the item's
    own latest attempt record, so another item of the batch sent back on red CI found none
    and went to a fresh child. This posts the same session and last-turn time under each
    other item's delegation, so that item's rework resumes the worker that built it.

    Only the session: the run's cost, turns and exit are this child's once, on its own row.
    Only an item THIS child claimed, read from the roster rows registered from its worktree:
    a seat the child never redeemed, or one told `taken`, gets no record of a session that
    never worked on its item. A roster that cannot be read posts nothing, and those items'
    reworks start fresh, which is what every rework did before.

    Which item the exit post already covered is read from this child's own roster row, not
    assumed to be the seed: the roster matches a child on its worktree, and every seat of
    the batch registered from that one worktree.
    """
    batch = [(str(i), str(d or "")) for i, d in (getattr(child, "batch", None) or ()) if i]
    if not batch:
        return
    session = _session_post(child)
    if not session:
        return
    names = ", ".join(i for i, _ in batch)
    try:
        roster = client.fleet_status()
    except (NotPermitted, ToolFailed, ServerUnreachable, ProtocolError) as exc:
        observe.emit("batch_session_unrecorded", branch=child.branch,
                     detail=f"{child.branch}: the roster could not be read ({exc}); its "
                            f"session is recorded on one item of {names} only")
        return
    here = _resolved(str(child.worktree))
    claimed: set[str] = set()
    own = ""
    for agent in (roster.get("agents") if isinstance(roster, dict) else None) or []:
        if not isinstance(agent, dict) or _resolved(str(agent.get("worktree") or "")) != here:
            continue
        got = agent.get("assigned")
        if not isinstance(got, dict) or not got.get("item"):
            continue
        if child.agent_id and agent.get("id") == child.agent_id:
            own = str(got["item"])
        if got.get("state") == "claimed":
            claimed.add(str(got["item"]))
    if not own:
        got = getattr(child, "assigned", None)
        own = str(got.get("item") or "") if isinstance(got, dict) else ""
    # A roster that names no item for this child: the seat it was started on is the seed's.
    own = own or batch[0][0]
    for item, delegation in batch:
        if item == own:
            continue
        if not delegation:
            observe.emit("batch_session_unrecorded", item=item, branch=child.branch,
                         detail=f"{item}: the server returned no delegation id for its "
                                "seat; the session is not recorded on it")
            continue
        if item not in claimed:
            observe.emit("batch_session_unrecorded", item=item, branch=child.branch,
                         detail=f"{item}: no registration from {child.branch}'s worktree "
                                "claimed it; the session is not recorded on it")
            continue
        client.post_attempt(delegation_id=delegation, adapter=child.adapter, **session)
        observe.emit("batch_session_recorded", item=item, branch=child.branch,
                     session=session.get("session_id"),
                     detail=f"{item}: built in {child.branch}'s {child.adapter} session "
                            f"{session.get('session_id')}; recorded on its attempt record")


def _session_post(child: Child) -> dict:
    """The adapter's session and the time of its last turn, for the attempt record (GRPH-2449).

    Stored in the ledger, not here, so a drain restarted between a bounce and the rework
    resumes that exact session. The last turn is the child's exit, which this reap observed.
    An adapter that reported no session posts nothing, and its rework starts fresh.
    """
    found = adapters.session_facts(child.adapter, child.stdout_text())
    if not found:
        return {}
    post = {**found, "last_turn_at": datetime.now(timezone.utc).isoformat()}
    # GRPH-3101. The CLI keeps the session on the machine that ran it, so the drain that
    # takes the rework has to know which one. Unreadable is left out: "not recorded".
    try:
        post["session_host"] = saved_host_id()
    except OSError:
        pass
    # GRPH-2447. The adapter's OWN "context is full" signal, read by its module off what the
    # CLI printed. Posted only when it said so: the rework after it starts fresh. Absent is
    # "no signal", which leaves the resume cap as the only limit.
    if adapters.context_full(child.adapter, child.stdout_text(), child.tail(lines=200)):
        post["context_full"] = True
    return post


def _exit_meaning(child: Child, code: int | None, *,
                  unreadable: list[str] | None = None) -> str:
    """What the adapter says its exit code means, or the reason this supervisor stopped it.

    The supervisor's own reason wins when it has one: a child killed for running past the
    wall clock exits with whatever the signal produced, and reporting that number as the
    vendor's verdict would attribute the supervisor's decision to the harness.

    `unreadable` appends the one thing only this process knows (GRPH-987): that an item this
    child built was in `review` while its branch could not be read off this machine. A
    reviewer handed that item can only bounce for a reason that is not the diff, and the
    bounce lands on the builder's vendor and model as a failed attempt. Nothing here can
    un-record it — the outcome is the server's, derived from the delegation — but the attempt
    row is this process's to describe, and a reader who finds the bounce there can now tell an
    environmental one from a verdict. Truncated to the column's width: `exit_meaning` is
    VARCHAR(256) on Postgres, and a long item list must not turn a measurement into a failed
    post.
    """
    if child.stopped_because is not None:
        meaning = f"stopped: {child.stopped_because.value}"
    elif code is None:
        meaning = ""
    else:
        # GRPH-2787/GRPH-3721. The CLI's own reason, read off its exit record: a grok child
        # whose model API refused a request exits 1 with the whole run's usage beside the
        # refusal, and an OpenCode child exits 1 when a headless run cancels its request for
        # input. "exited 1" or "could not run" alone read as a failed build, and the retry
        # escalated, so the adapter sees the record in both the meaning and the detail.
        read = getattr(child, "stdout_text", None)
        stdout = read() if callable(read) else ""
        meaning = explain_exit(child.adapter, code, stdout) or (
            "ok" if code == 0 else f"exit {code}")
        detail = adapters.exit_detail(child.adapter, code, stdout)
        if detail:
            meaning = f"{meaning}: {detail}"
    if unreadable:
        names = ", ".join(list(unreadable)[:3])
        note = f"{REVIEW_UNREADABLE}: {names} in review before its branch was readable"
        meaning = f"{meaning}; {note}" if meaning else note
    return meaning[:256]


def _wait_out(
    wave: Wave,
    children: list[Child],
    limits: Limits,
    client: Graphban,
    *,
    poll: float,
    sleep: Callable[[float], None],
    debug: bool = False,
    persist: Callable[[], None] | None = None,
    merger: "Merger | None" = None,
    base_branch: str = "",
    refill: Callable[[], bool] | None = None,
    repo: Path | None = None,
) -> None:
    """Wait for children to exit on their own, stopping any that overrun or outlive their claim.

    Exiting is the normal end of a worker's life (D-c): it claims with
    `wait_seconds=0`, works what it got, and leaves when there is nothing. The
    supervisor does not tell it to stop being idle — `fleet_idle` is deliberately not a
    kill reason, because two things owning one transition is how they come to disagree.

    The partition handling is D-i, and the ceiling is one presence TTL. A child that
    cannot reach the server may keep building until its own deadline and not past it:
    that is not optimism, it is what the lease promises. Past it, the server has given
    the item to somebody else and a second agent is already working it.

    `refill` starts the next seat as soon as one slot is free (GRPH-929), including
    while a sibling is still running. `--max-workers` is concurrent; one long child
    must not hold the other slots idle.

    Once NOTHING is running, `_reap_all` runs before any `watch_tick`. Calling
    `watch_tick` on a batch that has already exited spends the publish's git calls
    before the end-of-wave reap, and a child that dies in that gap is taken by the
    wrong reaper. A child that exits while a sibling is still in the loop is reaped
    by `watch_tick`'s `_reap_exited`, which writes the same exit line and observe
    record `_reap_all` does, so that path is not a silent drop either.
    """
    while True:
        while any(child.running for child in children):
            # GRPH-1056. Waiting on children is the work. Without this, a wave longer
            # than the idle threshold is reclaimed out from under its own children.
            if wave.lock is not None:
                wave.lock.touch()
            watch_tick(wave, children, limits, client, debug=debug, persist=persist,
                       base_branch=base_branch, repo=repo)
            if merger is not None:
                merger.tick(wave)
            # A child may have exited inside that tick. Take the free slot now,
            # while any sibling is still running. `refill` leaves seats pending
            # when the cap is merely full, and parks them when the server is gone.
            if refill is not None:
                refill()
            if any(child.running for child in children):
                sleep(poll)
        # Nothing is running. Reap before the next refill, and do not watch_tick.
        if not any(child.running for child in children):
            _reap_all(wave, children, client=client, base_branch=base_branch)
            # GRPH-3488. A finished pull request sits here, with nothing to build. Labels
            # still follow the task; this is not `watch_tick`, which would steal the reap.
            _keep_pr_labels(children, client, repo=repo)
        if refill is None or not refill():
            break

    # One last read, so a partition that ended just as the children did is still
    # reconciled rather than left as the last thing that happened.
    _roster(client, wave.partition)
    _remember_holdings(children, wave.partition)


def _child_key(child: Child) -> str:
    """How a child is named in the live reports.

    The agent id once it has one, because that is what the roster and the tracker use.
    Before that it has no server identity at all — and a child that never registers is
    exactly the case worth reporting, so falling back to adapter and pid keeps it
    nameable instead of dropping it out of the report for want of a key.
    """
    return child.agent_id or f"{child.adapter}:{child.pid}"


def _watch_output(wave: Wave, children: list[Child], limits: Limits, *,
                  debug: bool) -> None:
    """Read how much each live child has written, and remember who has gone quiet.

    **Measured always, printed only under debug.** The measurement is one `stat` per log
    file per poll, and it is what lets the wave summary name a child that produced
    nothing for twenty minutes. Printing a line per child per second for an hour would
    bury the lines that matter inside the file meant to carry them.

    Nothing here stops anything. Silence is weak evidence: a child inside a single long
    tool call is legitimately silent — `gbagent`'s `run_tests` timeout alone is 1800s —
    and writes are buffered, so output arrives in bursts with real gaps between them.
    Acting on it would put a second owner on a transition `_catch_the_disowned` already
    owns, which is the mistake `fleet_idle` is deliberately not repeating.
    """
    now = time.monotonic()
    for child in children:
        if not child.running or child.output is None:
            continue
        reading = child.output.sample(now)
        key = _child_key(child)

        if debug:
            observe.pulse(
                key, child.adapter, child.pid,
                debug_log=str(child.debug_path) if child.debug_path else None,
                **reading.as_dict(),
            )

        silent = reading.silent_for
        if isinstance(silent, str):
            # Never wrote anything at all. Reported from the moment it passes the
            # threshold, using its age: "quiet for 400s" and "has not made a sound since
            # it started 400s ago" are different findings, and the second is worse.
            if reading.age >= limits.quiet_after:
                wave.silent[key] = reading.age
            continue
        if silent >= limits.quiet_after:
            wave.silent[key] = silent
        else:
            # Spoke again. Drop it, or the wave ends reporting a child as quiet that has
            # been talking for the last ten minutes — the same correction
            # `_catch_the_disowned` makes for `quiet`.
            wave.silent.pop(key, None)


def _catch_the_disowned(wave: Wave, children: list[Child], roster: dict,
                        limits: Limits) -> None:
    """Stop children the server has stopped counting. PRD-22 D-d, the backstop half.

    `end_wave` and `retire_wave` revoke a seat while a child is still building, and there
    is no push channel — §D-e, unchanged — so the child discovers it only on its next
    server call, which a child deep in a build may not make for a long time.

    **The planner is the primary path and it already exists**: it polls Graphban, sees a
    seat revoked, and calls `stop` on the local surface (GRPH-450). This is the backstop,
    because a planner that is idle, dead, or mid-turn notifies nobody — and "end wave is a
    hard stop" is only true if something is watching. Two paths to the same transition is
    fine here precisely because `stop` is idempotent; two paths to *deciding* it would not
    be.

    **What is actually observable, and the two observations are NOT equally strong.**
    The supervisor is not the minter, so it cannot read seat state — `fleet_status`
    returns the seats you minted, and these were minted by the planner. It sees the
    roster, and the roster says one of two things:

    - **The agent is gone from it.** Unambiguous. The server is answering and does not
      list this id, so it has been dismissed. Stopped at once.
    - **The agent reads `offline`.** Ambiguous, and this is the correction in GRPH-452.
      `offline` is derived purely from `last_seen_at`, which only `heartbeat` refreshes —
      so it means *no heartbeat within the presence TTL* and nothing more. A revoked seat
      looks like that. So does a child whose MCP client died. **So does a perfectly
      healthy child that is simply busy**, because a blocking tool call makes no server
      calls: the presence TTL is one quarter of the lease (150s by default) and one run
      of this repository's own backend suite is ~9 minutes of silence. Treating the first
      `offline` reading as proof would stop a child for running the tests it was spawned
      to run, and file it as disowned.

    So `offline` has to be SUSTAINED past `limits.disowned_after` before it is acted on,
    and the failure says how long it was quiet rather than asserting a cause. Getting
    this wrong in the safe direction costs a revoked child some extra minutes of spend;
    getting it wrong in the other direction destroys work and misattributes it. Those are
    not symmetric, which is why the bound is generous and configurable rather than clever.

    Only called when the roster was actually READ. During a partition every agent looks
    absent, and killing the fleet because the network dropped is D-i's job to prevent, not
    this one's to cause.
    """
    live = {
        a.get("id"): a for a in (roster.get("agents") or []) if a.get("id")
    }
    now = time.monotonic()
    for child in children:
        if not child.running or not child.agent_id:
            continue
        row = live.get(child.agent_id)

        if row is not None and row.get("state") != "offline":
            # It came back, or never left. Forget any quiet spell so a child that goes
            # quiet twice is not stopped on the sum of two unrelated silences — and drop
            # it from the report too, or the wave ends claiming a child is quiet that has
            # been heartbeating for twenty minutes.
            child.offline_since = None
            wave.quiet.pop(child.agent_id, None)
            continue

        if row is None:
            why = "the server no longer lists this agent"
        else:
            if child.offline_since is None:
                child.offline_since = now
                wave.quiet[child.agent_id] = 0.0
                continue
            quiet = now - child.offline_since
            wave.quiet[child.agent_id] = quiet
            if quiet < limits.disowned_after:
                continue
            why = (
                f"no heartbeat reached the server for {quiet:.0f}s, past the "
                f"{limits.disowned_after:.0f}s allowed. Its claim is gone or its client "
                "is dead; the supervisor cannot tell which, and cannot rule out a very "
                "long tool call either"
            )

        stop(child, Reason.SEAT_GONE)
        wave.quiet.pop(child.agent_id, None)
        wave.failures.append(f"{child.adapter} pid {child.pid} ({child.agent_id}): {why}")


def _enforce_the_lease(wave: Wave, children: list[Child]) -> None:
    """Stop children that have been cut off for longer than one presence TTL.

    **Worktree and branch are left intact.** The work survives; the claim does not —
    reaping happens afterwards and salvages it onto the child's own branch.
    """
    partition = wave.partition
    if not partition.offline:
        return

    elapsed = time.monotonic() - (partition.since or 0.0)
    partition.longest = max(partition.longest, elapsed)

    if partition.ceiling is None:
        reason = (
            "server unreachable and its presence TTL was never learned, so no partition "
            "could be bounded — stopping rather than guessing a ceiling"
        )
    elif elapsed >= partition.ceiling:
        partition.reached_ceiling = True
        reason = (
            f"server unreachable for {elapsed:.0f}s, past the {partition.ceiling:.0f}s "
            "presence TTL — the server has requeued this work and a second agent may "
            "already hold it"
        )
    else:
        return

    for child in children:
        if child.running:
            stop(child, Reason.LEASE_LAPSED)
            wave.failures.append(f"{child.adapter} pid {child.pid}: {reason}")


def _reap_all(wave: Wave, children: list[Child], *, client: Graphban | None = None,
              base_branch: str = "") -> None:
    """Reap each worktree, then take away any seat that was never inside one.

    `worktree.reap` removes the seat files it knows about — the ones a vendor forced
    into the project directory. Claude Code takes `--mcp-config`, so its seat lives in a
    private temp file OUTSIDE the tree, and reaping the worktree does not touch it.

    Walk step 8 says the child's seat file is gone after reap, with no exception for the
    vendors that were tidy about where it went. Without this, the vendor that handled
    credentials BEST is the one that leaves one behind.

    **`client` is the one that records PR receipts on the item** (GRPH-869). The planner
    in `until`, the single client in `up`. Those receipts are an observations post
    (GRPH-975), which a supervisor-allowlist client may make — they are not `update_item`.
    The merge receipt further down still calls `update_item`, and that call stays on a
    client whose tool allowlist includes it.
    """
    for child in children:
        if child.reaped:
            # Already salvaged on exit. Reaping again would find no worktree and report a
            # failure for work that is safely on its branch.
            continue
        piece_report.final(wave, child, client)
        child.reaped = True
        item_cache.distrust(client)  # GRPH-2795: as in `_reap_exited`
        tree = Worktree(
            path=child.worktree, branch=child.branch, repo=_repo_of(child), base=child.base
        )
        held = _salvage_items(child)
        if not held:
            # `child.held_items` is the last non-empty roster reading. The live partition
            # is empty after release, and reading only that would salvage with no item.
            held = list(child.held_items) or [
                i for i in (wave.partition.held.get(child.agent_id) or []) if i
            ]
        try:
            reaped = wt_mod.reap_held(tree, child.adapter, held,
                                      keep_pids=_live_keep_pids(wave, children),
                                      marker=child.marker)
        except Exception as exc:  # noqa: BLE001 — a failed reap is reported, never fatal
            # GRPH-3298: one child's reap raising must not end the loop and strand
            # every later child's work, the same guard `_reap_exited` already has.
            wave.failures.append(f"{child.branch}: reap failed ({exc})")
            continue
        wave.reaped.append(reaped)
        child.diff_shape = reaped.diff_shape

        # AFTER the reap, deliberately: salvage has just committed whatever the worker
        # left uncommitted, so the branch now holds the whole of what it did. Measuring
        # before would miss exactly the work that was most at risk.
        try:
            git_paths = _measure(wave, tree)
        except ValueError as exc:
            # Not silently empty. "We could not measure" and "it changed nothing" are
            # different answers and only one of them is reassuring.
            wave.failures.append(f"{child.branch}: {exc}")
            git_paths = None
        if git_paths is not None:
            # GRPH-215 CALL: union vendor stream writes (Cursor stream-json) onto
            # the git-diff measurement. Skipping this would leave the parser correct
            # and the reap blind to it.
            wave.touched[child.branch] = tp_mod.including_stream(
                child.adapter, git_paths, child.stdout_text(),
            )
        _note_touchpoints(wave, child, client)
        _note_staleness(wave, tree, client)
        own = _batch_mate_branches(child, tree.repo)
        _gate_reaped_mates(wave, child, tree.repo, own, client)
        salvaged = reaped.disposition is wt_mod.Disposition.SALVAGED
        _publish(wave, tree, client=client, child=child,
                 propose_prs=not salvaged, base_branch=base_branch)
        if salvaged:
            commit = reaped.salvage.commit if reaped.salvage else ""
            target, why = wave.diverted.get(tree.branch, (tree.branch, ""))
            _note_salvage(wave, client, tree.repo, target, held, reaped.siblings,
                          commit or "", base=tree.base, reason=why)
        else:
            _note_batch_salvage(wave, client, tree, reaped)
        _record_build_outcome(wave, client, tree, held, reaped, batch=own)
        if not _inside(child.seat_path, child.worktree):
            seat_mod.remove(child.seat_path)

        _record_reaped(wave, child, reaped)


def reap_stragglers(wave: Wave, supervisor: Graphban, client: Graphban | None, *,
                    base_branch: str = "") -> list[Child]:
    """Reap every child this wave spawned that has exited and was never reaped (GRPH-2261).

    The drain reaps the children it sees `finished` at the top of a pass and then reads
    `live` a few lines later. A child that exits between those two reads is neither: it is
    not running, so the pass treats the board as quiet, and it was not finished when the
    reap ran. A `review-unsigned` exit taken on that read left the child's pushed commit
    with no PR (GBC-414 on `gb/gbc-l1-5`). Walking `wave.spawned` rather than the drain's
    own `children` list covers a child however it left that list.
    """
    gone = [c for c in wave.spawned if not c.reaped and not c.running]
    if gone:
        _report_exits(gone, supervisor, wave, ledger=client)
        _reap_all(wave, gone, client=client, base_branch=base_branch)
    return gone


def unreaped(wave: Wave) -> dict[str, str]:
    """Branch -> why, for each child this wave spawned that was never reaped (GRPH-2261).

    A pass whose `spawned` exceeds what it reaped must say so. A child still running at
    exit (one that holds an item is left to its lease) and a child that exited with no
    reap are both named; a reap that raised is already a failure line and is not repeated.
    """
    out: dict[str, str] = {}
    for child in wave.spawned:
        if child.reaped:
            continue
        key = child.branch or str(child.worktree)
        if child.running:
            why = f"still running (pid {child.pid}) when this run exited"
        else:
            code = getattr(child.process, "returncode", None)
            if code is None:
                code = child.process.poll()
            why = f"exited (code {code}) and was never reaped; its branch was not proposed"
        if key in out:
            why = f"{out[key]}; {why}"
        out[key] = why
    return out


def _divert_superseded(repo: Path, branch: str, divert: str) -> bool:
    """True when `divert` holds no commit the item branch `branch` does not have (GRPH-3713).

    A wave keeps `diverted[branch]` after a salvage is published on `<branch>--<item>--late`.
    A later child in the same wave can resume `branch` and carry that divert's commit on to a
    newer head. Naming the divert then points the item at a commit CI never ran on. Only a
    divert that is still ahead of `branch` keeps its name.
    """
    if not divert or divert == branch:
        return False
    target = _branch_head(repo, divert)
    here = _branch_head(repo, branch)
    if not target or not here or target == here:
        return False
    try:
        return wt_mod.is_ancestor(repo, target, here)
    except Exception:  # noqa: BLE001 — unreadable history is not a reason to drop the divert
        return False


def build_outcome(tree: Worktree, reaped: Reaped) -> tuple[str, str]:
    """What the child left at reap, as `(outcome, reason)` (GRPH-1021).

    `stranded` is a dirty tree at exit: `salvaged` (the supervisor committed it onto a
    branch nobody proposes) or `left_dirty` (not even that). Otherwise the branch decides —
    a commit beyond the base is `committed`, none is `nothing`. `only_credential` is NOT
    stranded: the one file in the tree was the seat, which is a different fact, and the
    branch still answers whether the child committed. `("", why)` when the base is unknown,
    because guessing `nothing` there is the reassuring answer this exists to stop.
    """
    if reaped.disposition is wt_mod.Disposition.SALVAGED:
        return "stranded", "salvaged by gbfleet"
    if reaped.disposition is wt_mod.Disposition.LEFT_DIRTY:
        return "stranded", "left in the worktree, not salvaged"
    if not tree.base:
        return "", "no base recorded for the branch"
    try:
        ahead = wt_mod.commits_beyond_base(tree.repo, tree.branch, tree.base)
    except Exception as exc:  # noqa: BLE001 — unmeasured is reported, never fatal
        return "", f"could not count commits beyond the base ({exc})"
    return ("committed" if ahead else "nothing"), ""


def _record_build_outcome(wave: Wave, client: Graphban | None, tree: Worktree,
                          held: list[str], reaped: Reaped, *,
                          batch: dict[str, str] | None = None) -> None:
    """Put the build outcome on each held item, not only in the reap disposition (GRPH-1021).

    Three endings read the same from the board before this — committed and merged,
    built and stranded on an unproposed branch, nothing built at all. Measured across two
    waves on PRD-47: 14 children, no merged work, and items at `done` with +891 lines on a
    branch nobody proposed, indistinguishable from one with nothing behind it.

    Posted for every ending, `committed` included, so the absence of a `stranded` note is
    never the signal. A sibling item is named on its own salvage branch (GRPH-948).
    Only a salvage is split per item; otherwise every held item was built on the child's
    one branch and carries it. A salvaged sibling whose branch was not cut is a wave
    failure, never a silent skip — an item with no note is the ambiguity this removes.

    `batch` maps a batch child's later items to their own branches (GRPH-2562,
    `_batch_mate_branches`). Each is recorded on that branch, with the outcome measured
    there, whether or not the roster still read the child holding it: none of its work is
    on the first item's branch, and naming that branch on it is the defect.
    """
    if not held:
        return
    batch = dict(batch or {})
    held = list(held) + [i for i in batch if i not in held]
    outcome, why = build_outcome(tree, reaped)
    if not outcome:
        wave.failures.append(f"{tree.branch}: build outcome not measured ({why})")
        return
    target, divert = wave.diverted.get(tree.branch, (tree.branch, ""))
    if _divert_superseded(tree.repo, tree.branch, target):
        target, divert = tree.branch, ""
    sibling = dict(reaped.siblings or ())
    for index, item in enumerate(held):
        item_outcome, item_why = outcome, why
        if index == 0:
            branch = target
        elif item in sibling:
            branch = sibling[item]
            if reaped.disposition is not wt_mod.Disposition.SALVAGED:
                # A batch worker stopped on this item's own branch, and only this item's
                # work was salvaged there (`_note_batch_salvage`).
                item_outcome, item_why = "stranded", "salvaged by gbfleet"
        elif item in batch:
            branch = batch[item]
            item_outcome, item_why = build_outcome(
                replace(tree, branch=branch),
                wt_mod.Reaped(disposition=wt_mod.Disposition.CLEAN, branch=branch))
            if not item_outcome:
                wave.failures.append(f"{branch}: build outcome not measured ({item_why})")
                continue
        elif reaped.disposition is wt_mod.Disposition.SALVAGED:
            branch = ""
        else:
            branch = target
        if not branch:
            wave.failures.append(
                f"{item}: build outcome not recorded; its salvage branch was not cut")
            continue
        commit = _branch_head(tree.repo, branch) if item_outcome != "nothing" else ""
        handoff = wave.pr_handoff.get(branch) or (
            wave.pr_handoff.get(tree.branch) if index == 0 else "") or ""
        reason = "; ".join(
            r for r in (item_why, divert if index == 0 else "", handoff) if r)
        payload = {
            "kind": "build_outcome", "branch": branch, "outcome": item_outcome,
            "commit": commit or None, "reason": reason or None,
        }
        # GRPH-2611. Only a committed push carries a diff, and only when git could
        # read it. `nothing` and `stranded` have no push to shrink from. Omitting
        # `diff` — never sending `[]` — is what leaves the reservation whole.
        if item_outcome == "committed" and commit:
            stand = tree if branch == tree.branch else replace(tree, branch=branch)
            try:
                diff = tp_mod.pushed_diff(stand)
            except Exception:  # noqa: BLE001 — an unreadable diff must not free a file
                diff = None
            if diff is not None:
                payload["diff"] = diff
        _observe(wave, client, item, "build outcome not recorded", **payload)
        if item_outcome != "nothing":
            _record_changed_symbols(wave, client, tree, item, branch)


def _record_changed_symbols(wave: Wave, client: Graphban | None, tree: Worktree,
                            item: str, branch: str) -> None:
    """Record the symbols this item's diff changed (GRPH-2609).

    Per branch: a batch mate's diff is not this item's. A failed read records nothing
    and notes the failure — it must not post an empty list, which would read as "no
    symbols changed". An empty list (the diff was read, and no Python symbol changed)
    is not a post. The server unions the paths; it does not drop the declared file.
    """
    try:
        symbols = tp_mod.diff_symbols(replace(tree, branch=branch))
    except Exception as exc:  # noqa: BLE001 — a failed read never frees a file
        wave.failures.append(f"{branch}: changed symbols not read ({exc})")
        return
    if symbols is None:
        wave.failures.append(f"{branch}: changed symbols not read")
        return
    if not symbols:
        return
    _observe(wave, client, item, "changed symbols not recorded",
             kind="changed_symbols", branch=branch, reason="\n".join(symbols))


def _record_reaped(wave: Wave, child: Child, reaped: Reaped) -> None:
    """The exit line and the observe record for a child this wave just reaped.

    Both reapers call this. `_reap_exited` takes a child the moment it exits,
    which is while a sibling may still be running. `_reap_all` takes whoever is
    left once nothing is running, and it skips a child already marked reaped.
    These two writes used to live only in `_reap_all`, so the watch loop's reap
    was a silent drop: a fast child lost its record, and so did a one-child wave
    whose last tick ran `watch_tick` first.
    """
    # `returncode` is what Popen stores after `poll`. The watch-loop tests hand
    # in a process double that only implements `poll`, and reading the missing
    # attribute here used to crash the tick after a successful salvage.
    code = getattr(child.process, "returncode", None)
    if code is None:
        code = child.process.poll()
    # gbagent.loop: 70 = handoff could not be written (item still claimed);
    # 75 = stuck, evidence written, item released. P30 D6: 70 is a supervisor
    # failure; 75 is a completed give-up, visible, not a failure by itself.
    if code == 70:
        wave.failures.append(
            f"{child.adapter} pid {child.pid}: handoff-failed (exit 70); "
            "the item is still claimed"
        )
    elif code == 75:
        wave.give_ups.append(
            f"{child.adapter} pid {child.pid}: stuck (exit 75); item released, "
            "worktree salvaged"
        )

    observe.child(ChildRecord(
        adapter=child.adapter,
        binary_version=child.binary_version,
        worktree=str(child.worktree),
        branch=child.branch,
        pid=child.pid,
        seat_id=child.seat_id,
        agent_id=child.agent_id,
        # None means it never registered, and that is the whole point of the field:
        # a process that ran, spent money and produced nothing, while the roster
        # showed one agent fewer. Omitting it would read as nothing to report;
        # zeroing it would read as instant.
        registration_latency=(
            child.registration_latency
            if child.registration_latency is not None
            else NEVER_REGISTERED
        ),
        exit_code=code,
        exit_meaning=explain_exit(
            child.adapter, code,
            child.stdout_text() if callable(getattr(child, "stdout_text", None)) else ""),
        stopped_because=child.stopped_because.value if child.stopped_because else None,
        reap=reaped.disposition.value,
        salvage_commit=reaped.salvage.commit if reaped.salvage else None,
        credential_in_history=(
            list(reaped.salvage.credential_in_history) if reaped.salvage else []
        ),
        touched=wave.touched.get(child.branch, []),
        log_dir=str(getattr(child, "log_dir", "") or ""),
    ))


def _inside(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return True


def _repo_of(child: Child) -> Path:
    from .state import repo_root

    return repo_root(child.worktree)
