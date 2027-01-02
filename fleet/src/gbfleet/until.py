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
from types import SimpleNamespace
from typing import TYPE_CHECKING, Callable
from . import __version__
from . import adopt as adopt_mod
from . import cycle_ledger as ledger_mod
from . import drain_cycle as drain_cycle_mod
from . import deps
from . import drain_outcome as outcome_mod
from . import events as events_mod
from . import github_rate
from . import github_token
from . import worktree as wt_mod
from . import observe
from . import waits as wait_mod
from . import watchdog as watchdog_mod
from .client import (
    ALLOWED_TOOLS, Graphban, KeyDead, NotPermitted, OBSERVATION_PROBE, ObservationRefused,
    ProtocolError, ServerUnreachable, ToolFailed, current_key, is_restarting, item_now,
    share_reads,
)

if TYPE_CHECKING:
    from . import doctor as doctor_mod
from .lock import hold
from .state import repo_key, repo_root, state_root
from .seat import Seat
from .tiers import LaneTiers, TierTable
from . import matrix as matrix_mod
from .spawn import Child, Reason, build_holdings, stop
from . import heartbeat as heartbeat_mod
from .heartbeat import lapsed_under_live
from . import spend as spend_mod
from . import touchpoints as tp_mod
from .spawn import LaunchFailed, ModelLimited, VendorLimit
from . import entitlements as ent_mod
from .adapters import AdapterError
from .headroom import Headroom
from . import headroom as headroom_mod
from . import scheduler as sched
from . import source_commit
from .outage import RestartWait
from . import server_compat
from . import watcher as watcher_mod
from .supervisor import (
    _declared_into, unreaped as unreaped_of, DEFAULT_MAX_WORKERS, LaunchFactory, Limits, Merger,
    ResumeBlocked, Wave, WaveBase, _reap_all, _rooted, _report_exits, _start, awaiting_own_ci,
    item_status,
    publish_salvaged, reap_stragglers, record_server_error, resolve_wave_base, seats_refusal,
    seats_unrecordable, server_failed, watch_tick, _keep_pr_labels, clear_stale_blockers, removed_link_status,
    sync_cross_project_waits,
)

# The loop's concerns live in their own modules (GRPH-2455). Every name they define is
# re-exported here, so `from gbfleet.until import X` reads as it always has.
from .until_record import (
    _OPEN_STATUSES, _CONFIG_CODES, ConfigError, read_drain, DrainView, SCOPE_CHECK_SECONDS,
    ScopeWatch, _scope_notice, drain_scope_pass, _drain_capacity, ensure_scope_record,
    RECORD_RELEASE_TOOLS, _release_identity, release_scope_record, foreign_record, record_repo,
    _SERVICE_NAME_ENV,
    _SERVICE_EVERY_ENV, service_drain, _merge_pending, _prd_open_items, PERSON_WAIT_TAGS,
    _missing_for_build,
    _Repeats, _HEARTBEAT, _prd_arg_refused, _held_on_server, _prd_status, _open_in_prd,
    _quiet_prd, _dependencies_not_done, resolve_prd, _split_by_prd, _widen, resolve_line,
)
from .until_notices import (
    FRUITLESS_BACKOFF_S, FRUITLESS_BACKOFF_MAX_S, SpawnTransient, _TRANSIENT_SIGNS,
    transient_spawn_failure, SlotStall, CapError, Report, _prd_stuck, notify_outcome,
    notify_spent_account,
    PRUNE_RECHECK_SECONDS, PRUNE_PR_LIMIT, _wave_prs, _prune_wave_slots, _note_slot_stall,
    notify_worktree_unavailable,
    fruitless_path, fruitless_passes, fruitless_backoff, record_pass, no_progress_path,
    no_progress_record, _save_no_progress, _details, _write_no_progress_blocker,
    _stop_no_progress_items, _recheck_no_progress_stop, _pass_refusals, _count_pass,
    notify_no_progress, stage_timings_path, reservation_waits_path, time_stages,
    notify_rate_limit, note_stall_exit,
    _ACCEPT_RE, _held_by_review, _unready, _server_line_unready,
    _unready_description, _wait_ids,
)
from .until_review import (
    STAFF_EVERY_ROW, REVIEW_RETRY_BACKOFF_S, REVIEW_RETRY_BACKOFF_MAX_S, HOLD_GONE,
    HOLD_UNSTAFFED, HOLD_WITHHELD, _stale_holds, _stale_review_hold, _lift_stale_review_holds,
    _review_waits_on_live, _review_busy, _has_claimed, _child_touches, HOLD_RECHECK_SECONDS,
    _count_reviewer_exit, _rows_still_reviewable, _reviewer_reviewed, _start_reviewer_run,
    _note_review_holds, ReviewerRun,
    _exited,
    _offer_merged_for_review, _exited_build_items, _track_exits, _hand_exited_to_review,
    _renew_review_hold, _release_empty_review, _release_empty_branches, review_held,
    review_needs_person, review_held_for_ci, CI_HELD_MARK, ci_held_line, review_hold_withheld,
    review_held_for_rerun,
    MISSING_PR_MARK, missing_pr_line,
    needs_person_line, REVIEW_REFUSED_DEPENDENCY, review_refusal, withheld_line, _refusals_said,
    _review_refused_rows, review_retry_backoff, _review_rows, _staff_every_row,
    propose_unlinked_reviews,
    _return_unfinished_blocks,
    forget_review_reads, REVIEW_REFUSED, rebase_siblings, RebaseState,
    record_rechecks, RecheckState, MergeRebases, merge_rebases_path,
    settle_owed,
)
from .until_merge import (
    verified_merges_path, _attested_here, _tip, _names_token, _url_text_names_item,
    _pr_text_names_item, _pr_label, _merge_sha, _merged_line, _merged_pr_of, _in_base_reason,
    _already_in_base, _settle_exited, _adopt_ci_waits, _REFUSED_AT_DONE, _attests_suite, _latest_refusal,
    branch_mismatch_note, reconcile_review_branch,
    ci_unattestable, ci_run_in_progress, _name_ci_stuck, ci_stuck_detail, _done_refusals,
    _pr_missing_is_the_only_refusal, _is_pr_url, _linked_pr, _recorded_pr_url, _stamp_link,
    _record_pr, _NO_CHANGE_PHRASES, _evidence_text, _no_change_needed, _no_commits_between,
    _ref_readable, _empty_branch_reason, _work_receipt, BRANCH_GONE_PREFIX, GONE_RECHECK_SECONDS,
    _ITEM_KEY, _branch_gone, _merge_commit_for, _record_branch_gone, _gone_branches,
    _note_pr_wait, _linked_pr_is_superseded, _publish_if_local_only, _record_moved, _pr_opened,
    ci_verdict,
    EXTERNAL_RED_HOLD_AFTER, EXTERNAL_HOLD_MARK, external_hold_text, _lift_external_hold,
    _external_cycles, _hold_external_red, _take_external_red, _note_branch_mismatch,
    review_ci_branch, _release_if_ci_will_not_run, _ci_attested, _TRANSPORT_ERROR,
    MIGRATION_WAIT, MigrationTurns, migration_turns,
    transport_flake_jobs,
    _rerun_transport_flake, _ANSI, _JOB_ID, _FAILED_LINE, _TALLY_COUNTS, _TALLY_LINE,
    _TIMEOUT_LINE, _CANCELED_LINE, job_killed, _LOG_STAMP, _VITEST_FAIL, _VITEST_ERROR,
    _VITEST_TALLY, _TSC_ERROR, _FORMATS_LOOKED_FOR, _vitest_and_tsc_from_log,
    _failed_tests_from_log, _failed_step_from_log, failed_test_summary,
    REOPEN_ON_RED, _REOPEN_HEAD, red_tests_note_marker, name_red_tests, REVIEW_CI_RED,
    ci_red_reopen_note, ci_red_blocker, CI_RED_BOUNCE, _return_or_block_ci_red, _block_ci_red,
    _BUILDER_CI_STATUSES, _BUILDER_CI_LIMIT, _BUILDER_CI_BLOCKER, _in_wave_scope, _has_wait_tag,
    is_builder_ci_blocker, _builder_ci_misblocked_rows, _apply_builder_ci_blockers,
    trial_cycle_async,
)
from .pieces import lanes_for as piece_lanes
from .until_delegate import (
    CLAIM_WINDOW, _item_brief, _skip_exhausted, _live_lane, block_lane, _note_failover, _configured_adapters, _effort_of, _fall_back,
    notify_adapter_dead, notify_model_limited, _records_for, _ENTITLEMENT_LADDER,
    _ENTITLEMENT_USABLE, _aware, _rung_of,
    _adapter_vendors, _refresh_entitlement_registry, _ledger_row_for_record, _budget_spent_row,
    _record_sort_key, _ordered_records, _next_record, _mark_exhausted, _selecting,
    _capacity_detail, _report_capacity_utilization, _line_idle_for_bench, _need_past_refusals,
    _bench_wait_reason, BENCH_READ_SECONDS, _BenchWait, _BENCH_REFUSALS_LOGGED,
    _bench_request_tick, _spawn_one, _contention, _sharing, _free_and_blocked, _holders_key,
    _waiting, _review_hold_clause, _soft_key, _overlapping, _merged_on, _held_files, _joined,
    plan, _outside_repo_rows, _dependency_holds, _scope, _clusters, set_wave_repo,
    _CLUSTER_STATUSES, _line_keys,
    _seat_scope, _delegate_scope, _seed_ready, _ready_rank, NEXT_BEFORE_BACKLOG, _hold, _lift,
    _release_delegated, _adopt_holds, _resume_holds, _rework_line, _keep_for_rework,
    _recheck_holds, _touchpoints_of, _outside, _UNREAD, _base_tree, _touchpoint_present,
    _outside_repo, _note_outside, _settle_outside, _holds_sentence, _live_builder, _delegate_next,
    _follow_batch,
    _refusal_print, _record_refusal_on_item, _PINNED_UNTIL_RE, _RESERVED_UNTIL_RE,
    _bounce_pin_stamp, _named_pin_exit, GATED_MAX, _bound_claim_detail, _bound_refusal_retries,
    _refusal_label, _unavailable_reason, _remember_refused, _forget_refused, _note_refused,
    _room_refusal, _cap_children, RESPAWN_CEILING, _children_counted, _roster_read_failed,
    _wanted_workers, _drain_bound, _drain_spend, _spend_gate, _ceilinged, _scope_of,
    _reservation_waits, reservation_summary,
    _spend_cap_reached, _spend_cap_final, _bound_sentence, _take_seat, _mint, _is_config,
    _fresh_holdings, _same_path_key, _agent_for_child, _in_claim_window, _child_currently_holds,
    _roster_agents, _idle_blocked, _any_holdings,
)

#: Planner-held tools. `register_agent` is how this process gets an `agent_id` to mint
#: against (two terminals on one key are two agents). `search_items` is how idle sees
#: `review` and typed waits — a read, not a supervisor write. Neither belongs in
#: `ALLOWED_TOOLS`.
# items.DEFAULT_LEASE_SECONDS. A holder quiet longer than this is not waiting on CI.
_LEASE_S = 600


def _notice_reach_refusal(wave, item: str, why: str) -> None:
    """GRPH-2727. One notice per item per run for a reach refusal, naming the two ways
    forward. The item is not retried on unchanged text (`delegated` marks it, and
    `_release_delegated` keeps it marked); an edit or a recorded `ack_reach` (GRPH-3484)
    offers it again on the next pass. A retry on the same prose gets the same refusal, which is how one heuristic match logged `bound_seat_refused` every
    cycle for hours. The PRD-level notice is the run's exit outcome (`reach_refused`),
    which the watcher reads as finished for the PRD.
    """
    if item in wave.reach_noticed:
        return
    if not _refusal_label(why, "bound_seat_refused").endswith("(reach)"):
        return
    wave.reach_noticed.add(item)
    observe.emit("reach_refused", item=item, detail=(
        f"{item}: delegation refused for reach; it is offered again on the next pass once "
        "its text is edited or an acknowledgement is recorded. "
        "Two ways forward: a planner records an acknowledgement on the item "
        "(update_item ack_reach with a reason), or a person sets the item's reach to "
        "deploy in the UI and does the work themselves."))


def _claim_is_live(row: dict) -> bool:
    """Whether `row` still has a holder inside the lease.

    `claimed_at` from the ledger is epoch seconds. Missing, blank, or older than
    the lease is not a live wait: the drain may spawn.
    """
    if not str(row.get("claimed_by") or "").strip():
        return False
    raw = row.get("claimed_at")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return False
    return (time.time() - float(raw)) < _LEASE_S


def seed_awaits_own_ci(planner, seed: str, *, brief: bool = False) -> bool:
    """Whether spawning `seed` would be a second builder on its own unreported push (GRPH-2637).

    ``items.awaiting_own_ci`` is canonical; ``awaiting_own_ci`` is the fleet copy.
    Unreadable is not a wait: a row this client cannot fetch still spawns. A wait
    with no live claim does not hold either — the holder is gone, and CI that never
    reports must not keep the item out of the drain.

    `brief` is set when this spawn goes on to resolve the matrix from the item's brief: one
    read then answers both (GRPH-2791).
    """
    try:
        row = planner.call("get_item_details", id=seed, include_brief=brief)
    except Exception:  # noqa: BLE001 — unknown is not a hold; the spawn proceeds
        return False
    return isinstance(row, dict) and awaiting_own_ci(row) and _claim_is_live(row)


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
    # GRPH-2576. The drain says when a link is gone. A read, like search_items.
    # Without it the call is NotPermitted and link_status stays "not read".
    "list_project_links",
})

EMPTY_TICKS = 3
MINT_TRIES = 3
MINT_BUDGET_S = 30.0
#: S6 (PRD-39 D-i): consecutive spawns that exited against unheld review rows before
#: until stops trying. Re-keyed off the fact it measures (a child exited and the
#: review rows are still unheld) rather than off a role that no longer exists.
REVIEWER_FAILS = 3


def drain_link_status(rows) -> str | None:
    """What a drain should say about the links it was shown.

    None means the read did not happen (`rows is None`) — not the same as
    looking and finding none gone, which is "". One gone row is the sentence.
    """
    if rows is None:
        return None
    for row in rows:
        if removed_link_status(row):
            return "the link is gone"
    return ""


def note_removed_links(wave, client) -> None:
    """Read this project's links and record when one is gone (GRPH-2576).

    A client that cannot call `list_project_links` leaves `link_status` as
    None: that is not looked, which is not "none are gone". Only the tool
    error is swallowed. A bug in reading the payload still raises.
    """
    allowed = getattr(client, "allowed", ())
    if "list_project_links" not in allowed:
        return
    try:
        got = client.call("list_project_links")
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("link_status_unread", detail=str(exc))
        return
    rows = got.get("results") if isinstance(got, dict) else None
    if isinstance(rows, list):
        wave.link_status = drain_link_status(rows)


def settle_removed_link(client, link_rows) -> dict:
    """Clear blockers that name only landed items, and report a gone link.

    A gone link does not skip the clear, and it does not itself clear a
    dependency hold. A hold clears only when a live link reaches the other
    project and that item's work has landed (GRPH-2579). Done is not that.
    """
    return {
        "cleared": clear_stale_blockers(client),
        "link_status": drain_link_status(link_rows),
    }


def wait_pass_kwargs(*, prd: str | None = None, line: str | None = None,
                     drain=None) -> dict:
    """The scope `note_cross_project_waits` asks for on this run (GRPH-2614).

    A drain names the record's scopes, and an empty record is that empty list:
    no items, not the project. A line run names the line. A PRD run names the
    PRD. The pass that names none of them reads every open item, which is the
    stall a line or drain run used to hit by passing only `prd=None`.
    """
    if drain is not None:
        return {"scopes": list(getattr(drain, "scopes", None) or [])}
    if line:
        return {"line": line}
    return {"prd": prd}


def note_cross_project_waits(wave, client, *, prd: str | None = None,
                             line: str | None = None, scopes=None) -> None:
    """Read wait fields and record which items wait on a linked project (GRPH-2579).

    A read that does not happen leaves the wave's list as it was. None stays
    None: that is not looked, which is not "nothing is waiting". A bug in the
    payload still raises. Only the tool error is swallowed.

    `line` and `scopes` keep the read inside the run. A `--prd` run passes
    `prd` and still reads briefs (GRPH-2614).
    """
    try:
        got = sync_cross_project_waits(client, prd=prd, line=line, scopes=scopes)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("cross_project_wait_unread", detail=str(exc))
        return
    if got is None:
        return
    wave.cross_project_waits, wave.cross_project_other = got


def cross_project_hold(wave) -> bool:
    """True when this tick's only open build work is a linked-project wait.

    Unread (`None`) is not a wait. A board that still has other open work is
    not only a wait. A delegation this wave refused is a stall, not a wait.
    """
    sentences = getattr(wave, "cross_project_waits", None)
    other = getattr(wave, "cross_project_other", None)
    if not sentences or other is None or other:
        return False
    if getattr(wave, "delegate_refused", None):
        return False
    return True


def _tier_lane(want: str, tiers: TierTable | None) -> tuple[str, str] | None:
    """`(adapter, model)` when `want` is a configured tier that names a model.

    An unmapped tier, or a lane with no model, is not "the limited model": holding it
    would stop every child on that adapter (GRPH-2665).
    """
    if tiers is None or not want or want not in tiers.lanes:
        return None
    lane = tiers.resolve(want)
    if not lane.adapter or not lane.model:
        return None
    return lane.adapter, lane.model


def _model_hold_covers(wave, unfinished: dict) -> bool:
    """True when every unfinished item is held on a model usage limit (GRPH-2665)."""
    held = getattr(wave, "model_holds", None) or {}
    if not held or not unfinished:
        return False
    return all(item in held for item in unfinished)


def cross_project_covers(wave, unfinished: dict) -> bool:
    """True when every unfinished item is one of this wave's cross-project waits.

    An unread list does not cover anything. An empty unfinished set is not a
    wait exit: there is nothing to reclassify.
    """
    sentences = getattr(wave, "cross_project_waits", None)
    if not isinstance(sentences, list) or not sentences or not unfinished:
        return False
    waiting: set[str] = set()
    for line in sentences:
        item = str(line).split(" waiting on ", 1)[0].strip()
        if item:
            waiting.add(item)
    return all(item in waiting for item in unfinished)


#: GRPH-2721. The run's key idled out and this machine has no session that can renew it
#: (sysexits EX_NOPERM). The fix is `gban login` on this machine, which the line names.
EXIT_KEY_DEAD = 77


def run(
    repo: Path,
    launch_factory: LaunchFactory,
    planner: Graphban,
    supervisor: Graphban,
    *,
    api_key: str,
    server: str,
    adapter: str,
    model: str = "",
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
    lane_tiers: LaneTiers | None = None,
    launch_for: Callable[..., LaunchFactory] | None = None,
    matrix: "matrix_mod.Matrix | None" = None,
    merge: bool = False,
    merge_prds: "frozenset[str] | None" = None,
    follow_watcher_merge: bool = False,
    base_branch: str | None = None,
    entitlements: dict[str, list[str]] | None = None,
    records: "list[ent_mod.Entitlement] | None" = None,
    stall_after: float = watchdog_mod.STALL_AFTER_S,
    clock: Callable[[], float] = time.monotonic,
    acknowledge_reach: set[str] | None = None,
    on_notice: Callable[[dict], None] | None = None,
    drain: str | None = None,
    cycle_wait: float | None = None,
    events: "events_mod.EventSource | None" = None,
) -> Report:
    """Hold the repo lock and run until idle, a cap, or a config refusal.

    `drain` (GRPH-2395) names a drain RECORD (its id or name) instead of a scope: the loop
    reads it at the start of every cycle and seats ready work across every scope it names
    (`DrainView`, `scheduler`). Exclusive with `prd`, `line` and pre-minted `seats`.

    `merge` (GRPH-846, default OFF) makes the loop finish the merge of each item it sees
    reach `done` — see `supervisor.Merger` for the preconditions, every one of them checked.
    `merge_prds` (GRPH-2729) narrows a `--drain` run's merger to those PRD keys, frozen for
    the process: a one-shot `--prd-merge`. None merges every PRD scope the record holds.
    `follow_watcher_merge` ignores that list and re-reads each PRD scope's `watcher_merge`
    every cycle, which is what a standing watcher passes — the child lives as long as the
    record has work, and an owner can turn the opt-in on or off while it runs.

    `request` is what every delegation this loop writes will REQUEST (PRD-35 D5). None means
    follow the brief's suggestion — a stated policy of this program, not a server default.
    `lane_tiers` (GRPH-2913) is `--lane-tier`: a lane named there is requested at its tier
    and outranks `request`; every other lane keeps `request`, else the brief's suggestion.
    `tiers` is the operator's tier table (PRD-36 D6): when the requested tier is mapped,
    `launch_for(adapter, model)` builds the child's launch; otherwise `launch_factory` does.

    `model` (GRPH-3117) is `--model`: what `adapter` runs when no tier lane names a model,
    which is every review child. "" is the vendor's own default, and that child's model is
    unknown here, so it is recorded as undeclared rather than guessed.

    `base_branch` (GRPH-847) is the operator's `--base`, and cuts children from
    `origin/<branch>` for PRDs whose slices are sequential. Refuses at startup when the
    branch does not exist on the remote — no silent fallback. Without it, the wave takes
    the project's MEASURED `gitops.base_branch` when `get_context` reports one, and the
    remote's own default ref otherwise (GRPH-1012). It never takes this checkout's HEAD:
    a supervisor standing on a feature branch used to build every child on it. The wave
    report says which of the three named the base.

    `cycle_wait` (GRPH-2444) is the poll interval between cycles when a cycle ends with work
    still in flight: a child still running, or a review row held only until CI answers on
    its head. Instead of exiting for the service to restart it, the run waits on `events` —
    CI finished, a PR changed, an item's status changed — for at most that long and runs
    another cycle in this process (`hold_cycles`). Each cycle is counted as the pass it is,
    so the fruitless backoff and the no-progress stop work inside a hold as they do between
    processes. An installed service takes its `--every`; a one-off `until` takes None and
    exits as before.

    A run that holds says what woke each cycle (GRPH-2445): `Report.stages["wakes"]` has one
    entry per wait, `by` an `event` or the `poll`, beside the stage time the woken cycle
    charged. A dropped or late event is a `poll` entry: the interval was waited and the cycle
    read the state itself.
    """
    if planner.allowed & {"mint_enrolment"} and "mint_enrolment" in ALLOWED_TOOLS:
        raise ConfigError("ALLOWED_TOOLS must not include mint_enrolment")
    if planner.allowed == ALLOWED_TOOLS:
        raise ConfigError("until needs a planner client, not the supervisor allowlist")

    repo, workspace = _rooted(repo, workspace)
    # GRPH-2721 (P137 Idle expiry and renewal). A key that idled out between runs is renewed
    # from this machine's gban session on the first call the box refuses, and written where
    # it was; children are handed `current_key(api_key)`, never the dead one. A key that
    # cannot be renewed ends the run on one line (`key_dead`) instead of retrying it.
    planner.renew_on_idle = True
    supervisor.renew_on_idle = True
    # GRPH-2690. Never a previous run's repository: set again below once the record is read.
    set_wave_repo("")
    pool = list(seats or [])
    minted = 0
    wave = Wave()
    # GRPH-2665. A previous process of this service already learned a model's reset.
    # Loaded before the first delegate, so that model is not spawned again until then.
    outcome_mod.load_model_limits(wave.adapters, state)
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
            if view.joined_phrase:
                report.joined = view.joined_phrase
        # GRPH-2612. Every exit of run() comes through here. Freeze the snapshot so a
        # later recorder change does not rewrite a summary that already printed.
        if report.reservation_waits is None:
            report.reservation_waits = _reservation_waits.summary()
        # GRPH-2619. A line or shared drain counts its exits here, where every exit of
        # run() lands — a stall, a config refusal and a server error never reach _finish.
        # Two failing runs in a row raise one notice; the next run that moves clears it.
        # A PRD run (joined or not) keeps notify_outcome, which posts against the PRD.
        if line is not None or drain is not None:
            note_stall_exit(
                report,
                name=(view.name or view.ref) if drain is not None else (line or "maintenance line"),
                kind="drain" if drain is not None else "line",
                scope=drain or line or "",
                repo=repo, state=state, on_notice=on_notice)
        return report

    from . import observe
    observe.configure(state)
    # GRPH-1179. `kill -USR1 <pid>` dumps every thread's stack to the service log, and the
    # watchdog turns a silent stall into a logged one and a non-zero exit (KeepAlive restarts).
    watchdog_mod.install_stack_dump()
    watchdog_mod.current = watchdog_mod.Watchdog(stall_after, clock)
    # GRPH-2617. Read where this thread is while it is quiet, so a `stall` names the frame
    # and the RPC it was stuck in rather than only "last action: start".
    watchdog_mod.current.start_sampler()
    # GRPH-1786. This thread keeps running when the loop is blocked inside a call, and it
    # still fires when a child is live. `poll` is the interval the loop actually sleeps.
    silence = watchdog_mod.SilenceWatch(poll=poll)
    silence.start()
    # GRPH-3024. A server that is restarting is waited for, not exited on.
    outage = RestartWait(
        lambda: planner.server_info(), lambda event, detail: observe.emit(event, detail=detail),
        clock=clock, sleep=sleep, alive=observe.touch_loop)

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
        # GRPH-2522. Fleet N runs against the box CalVer it was released with or any later
        # one, never an older box. Inside the try, so the refusal is the same
        # `{"ok": false, "reason": "config"}` (exit 2) every other startup refusal is, and it
        # names both versions. A box whose version cannot be read is said as that and run.
        if cycle_wait is not None or service_drain() is not None:
            # An installed service only. A person's one-off `until` against a wrong --server
            # still fails at once rather than waiting ten minutes on a name that is a typo.
            outage.wait_at_start()
        box = server_compat.check(planner)
        if box.refused:
            raise ConfigError(box.detail)
        observe.emit("box", detail=box.detail)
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
        # GRPH-2594. A `--prd` / `--line` unit whose scope is already in another record
        # joins that record for this run: no one-scope record of its own, seating limited
        # to the scope the unit was installed for. A read that cannot tell (no drains, a
        # failure) stays the one-scope run. Checked after the flag refusals above, so a
        # `--drain` run never reaches it and a `--prd` run is not refused for having both.
        if view is None and (prd or line is not None) and not pool:
            found = foreign_record(planner, scope=prd or line,
                                   own=os.environ.get(_SERVICE_NAME_ENV, ""))
            if found:
                scope_key = prd or line
                view = DrainView(ref=found, joined=True, seat_only=frozenset({scope_key}),
                                 joined_phrase=f"joined {found}")
                observe.emit("joined", detail=view.joined_phrase)
        if view is not None:
            # GRPH-2395. The first read, before the lock: a drain this project does not have
            # is a config refusal (raised inside), and a record that cannot be read is said
            # as that. Neither is a drain with no scopes, which would exit `idle`.
            # GRPH-2594. A join that cannot read the record seats nothing. An explicit
            # `--drain` stays `server_error`; a join exits `server_unreachable` (or
            # `config` when the record is gone, which `refresh` raises).
            view.refresh(planner)
            while view.error and view.restarting and outage.wait(
                    ServerUnreachable(view.error, restarting=True)):
                view.refresh(planner)
            if not view.error:
                outage.recovered()
            if view.error:
                reason = "server_unreachable" if view.joined else "server_error"
                raise CapError(reason,
                               f"the drain record {view.ref!r} could not be read: {view.error}")
            observe.emit("drain", detail=view.sentence())
            # GRPH-2400. A drain already at its shared cap starts nothing: said here, before
            # the lock, the base and the first mint, with which scope used what.
            _spend_cap_reached(view)
        # GRPH-2690. The repository the run's drain record is pinned to: the divvy asks for
        # its items only. A `--drain` (or joined) run has the record in hand; a `--prd` /
        # `--line` run reads the record holding its scope. "" filters nothing.
        set_wave_repo(view.repo if view is not None
                      else record_repo(planner, scope=prd or line)
                      if (prd or line) else "")
        # GRPH-1012. Resolved ONCE for the wave, before anything is cut from it or
        # published against it: the operator's `--base`, else the project's MEASURED
        # gitops base, else the remote's default ref — fetched, and never this checkout's
        # HEAD. Inside the try, so a base the remote does not have comes back as the same
        # `{"ok": false, "reason": "config"}` every other startup refusal does.
        chosen_base = resolve_wave_base(repo, planner, base_branch=base_branch or "")
        wave.base = chosen_base
        observe.emit("base", detail=chosen_base.note)
        # GRPH-2916. The version string is the same for every commit between two releases, so
        # the drain names the commit it runs, and says when the trunk it drains is newer.
        trunk_watch = source_commit.TrunkWatch(repo, chosen_base.ref)
        observe.emit("gbfleet_source",
                     detail=f"gbfleet {__version__} from {trunk_watch.source.text}")
        _say_stale(trunk_watch)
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
            # GRPH-2632. Bind the App token before the first GitHub or push call:
            # push_preflight, propose._gh and worktree.git_env all consult it. The start
            # line names which identity this run uses and why — an unasked fallback
            # must not read as a box that said no.
            github_token.bind(
                planner,
                agent_id=wave.planner_agent_id,
                drain=str(drain or (view.ref if view is not None else "") or ""),
                scope=str(prd or (line if line is not None else "") or ""),
                host=str(registration_capabilities(None).get("host") or ""),
            )
            observe.emit("github_identity", detail=github_token.start_line())
            # GRPH-2862. The GitLab connector is bound the same way; it asks the box only
            # when a repository is on GitLab, so a GitHub drain makes no extra call.
            from . import gitlab_remote
            gitlab_remote.bind(
                planner,
                agent_id=wave.planner_agent_id,
                drain=str(drain or (view.ref if view is not None else "") or ""),
                scope=str(prd or (line if line is not None else "") or ""),
                host=str(registration_capabilities(None).get("host") or ""),
            )
            if gitlab_remote.remote(repo) is not None:
                observe.emit("gitlab_identity", detail=gitlab_remote.start_line())
            _refresh_entitlement_registry(planner, wave)
            _preflight_observations(supervisor)
            # GRPH-1648. The seats file's seats were minted by somebody else's planner; a
            # key that cannot record them would run the whole wave unrecorded.
            problems = seats_unrecordable(supervisor, pool)
            if problems:
                raise ConfigError(seats_refusal(problems))
            # GRPH-2640. A host that builds must be able to create a branch on origin, or
            # every new-branch spawn fails and is retried every pass, silently. Asked once,
            # here; on a refusal this run spawns no builder and still reviews and merges.
            if limits.max_workers > 0 and push_preflight(
                    repo, wave, planner, prd=None if line else prd,
                    on_notice=on_notice, sleep=sleep) is not None:
                limits = replace(limits, max_workers=0)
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
                # GRPH-2666. The wait is this run's own decision, not silence: a backoff as
                # long as `stall_after` used to exit every pass `stall` before it seated
                # anything, and a stall exit never counts the pass, so the persisted count
                # never reset and the drain looped. The stall timer starts after the wait.
                watchdog_mod.current.progress("fruitless_backoff")
                observe.emit("fruitless_backoff_done", detail=(
                    f"waited {delay:.0f}s out after {fruitless} fruitless pass(es); "
                    "resuming"))
            # GRPH-2428. The backstop for any cause: passes that spawn children and move
            # nothing are counted, and at the limit their items are stopped and a person is
            # told once. A stop a person has lifted is read here, before anything is seated.
            stall_path = no_progress_path(repo, state, scope=drain or line or prd or "")
            stall = _recheck_no_progress_stop(planner, no_progress_record(stall_path),
                                              stall_path)
            progress: dict = {"claimed": False, "items": {},
                              "stopped": outcome_mod.stopped_items(stall)}
            # GRPH-2444. An installed service waits between cycles here, on events, with its
            # `--every` as the fallback poll; a one-off `until` (None) runs one cycle.
            svc = service_drain(prd)
            hold_for = cycle_wait if cycle_wait is not None else (
                float(svc["every"]) if svc else None)
            loop_minted = minted
            stages_path = stage_timings_path(repo, state, scope=drain or line or prd or "")
            # Beside the stage record, and not before the loop: a run that exits on config
            # never writes a wait file, and a missing file starts the recorder clean.
            _reservation_waits.bind(reservation_waits_path(
                repo, state, scope=drain or line or prd or ""))
            # GRPH-2633. The GitHub budget belongs to the host's identity, not the scope:
            # one file in the state dir, shared by every drain this host serves, so a hold
            # learned on one scope gates the next. Loaded before the first gh call.
            github_rate.bind(Path(state) if state else state_root(), repo)
            #: Stage timings of the cycles a hold ran before the last one (GRPH-2457).
            held_stages: dict = {"items": {}, "completed": []}
            #: One cycle is one pass. The wave's facts are cumulative over the process, so
            #: each pass is counted from what the wave held when it began; the first begins
            #: with the process and counts the adopted children too, as it always did.
            mark = PassMark()
            cycles = 0
            #: The wake that started the cycle now running (GRPH-2445). None for the first
            #: cycle of the process: the service (or a person) started that one.
            woke: events_mod.Wake | None = None

            def _woke(wake: "events_mod.Wake") -> None:
                nonlocal woke
                woke = wake

            def _stages() -> dict:
                watched = progress.get("merging")
                got = time_stages(planner, wave, stages_path, progress,
                                  merging=watched() if callable(watched) else None)
                if hold_for is not None:
                    # GRPH-2445. Called once per cycle, when it ends: what woke the cycle
                    # goes beside what the cycle charged. Only a run that waits between
                    # cycles has the key, so its absence is "this run never waits", and an
                    # empty list is "it could have and did not".
                    got["wakes"] = [] if woke is None else [
                        {**woke.record(),
                         "items": {k: dict(v) for k, v in (got.get("items") or {}).items()}}]
                return got

            def _count() -> None:
                # GRPH-2426, GRPH-2428: the pass that just ended, into both records.
                nonlocal stall
                seen = mark.since(wave)
                record_pass(passes_path, spawned=len(seen.spawned),
                            claimed=bool(progress.get("claimed")))
                stall = _count_pass(planner, seen, stall_path, stall, progress,
                                    prd=None if line else prd, on_notice=on_notice)
                if view is not None:
                    drain_cycle_mod.note_finished_cycle(
                        planner, drain=view.ref,
                        stalled=bool((stall or {}).get("stall")),
                        agent_id=str(getattr(wave, "planner_agent_id", "") or ""),
                        state_dir=state)

            def _cycle() -> Report:
              nonlocal loop_minted, stall, mark, cycles
              from . import github_budget
              with github_budget.meter(repo):
                try:
                  return _one_cycle()
                finally:
                  # However the cycle ended, what follows it (the hold, the exit) reads
                  # the server and not the last tick's answers (GRPH-2791).
                  share_reads(planner, supervisor).end()

            def _one_cycle() -> Report:
              nonlocal loop_minted, stall, mark, cycles
              if cycles:
                # A later pass of this process starts as a new process would: a stop a
                # person lifted during the wait is read, and nothing is carried over from
                # the pass before it.
                stall = _recheck_no_progress_stop(planner, stall, stall_path)
                progress.update(claimed=False, items={},
                                stopped=outcome_mod.stopped_items(stall))
                mark = PassMark(wave)
              cycles += 1
              wave.cycle = ledger = ledger_mod.CycleLedger()
              try:
                with observe.listening(ledger.heard):
                  return _looped()
              finally:
                # GRPH-2816. However the cycle ended: a ready item it leaves at `next` has
                # one event saying why.
                ledger.report_left()

            def _looped() -> Report:
              # GRPH-3024. The loop raises on a server it cannot read only when no child is
              # live, so there is nothing here to reap while this waits. Entering it again
              # is what `hold_cycles` does between cycles: every fact is read afresh.
              nonlocal loop_minted
              while True:
                try:
                  got = _pass()
                except (ServerUnreachable, CapError) as exc:
                  loop_minted = progress.get("minted", loop_minted)
                  cause = exc if isinstance(exc, ServerUnreachable) else exc.__cause__
                  if not is_restarting(cause):
                    raise
                  if any(c.running for c in children):
                    # A call nothing in the loop guards, or a mint. The live child is the
                    # loop's to watch, so it goes straight back rather than waiting here.
                    sleep(poll)
                    continue
                  if outage.wait(cause):
                    # The wait is not the loop stalling.
                    watchdog_mod.current.progress("server back")
                    continue
                  raise CapError("server_unreachable", str(exc)) from exc
                outage.recovered()
                return got

            def _pass() -> Report:
              nonlocal loop_minted
              got = _loop(
                wave, children, occupied, persist,
                repo, workspace, wave_name, current_key(api_key), server,
                launch_factory, planner, supervisor, identity, pool,
                limits, poll, sleep, debug,
                empty_ticks=empty_ticks,
                mint_tries=mint_tries,
                mint_budget=mint_budget,
                minted_start=loop_minted,
                request=request,
                prd=prd,
                line=line,
                budget=budget,
                shared=shared or {},
                tiers=tiers or TierTable(),
                lane_tiers=lane_tiers or LaneTiers(),
                launch_for=launch_for,
                matrix=matrix,
                adapter=adapter,
                model=model,
                merge=merge,
                merge_prds=merge_prds,
                follow_watcher_merge=follow_watcher_merge,
                wave_base=chosen_base,
                acknowledge_reach=acknowledge_reach,
                verified_merges=verified_merges_path(repo, state),
                on_notice=on_notice,
                drain=view,
                progress=progress,
                state=state,
                rebase_log=merge_rebases_path(repo, state,
                                              scope=drain or line or prd or ""),
                trunk_watch=trunk_watch,
                outage=outage,
              )
              loop_minted = got.minted
              return got

            def _held(_: Report) -> float:
                # A held cycle is counted, measured and recorded as an exit would have
                # been. Returns the backoff the next cycle owes (GRPH-2426): a cycle whose
                # children claimed nothing is not followed by another the moment an event
                # arrives.
                _count()
                _add_stages(held_stages, _stages())
                persist()
                return fruitless_backoff(fruitless_passes(passes_path))

            try:
              if hold_for is None:
                result = _cycle()
              else:
                if events is None:
                  events = events_mod.Sources([
                      events_mod.GitHubSource(repo),
                      events_mod.LedgerSource.for_client(planner)])
                result = hold_cycles(
                    _cycle, children=children, progress=progress,
                    interval=hold_for,
                    waker=events_mod.Waker(events, sleep=sleep, clock=clock),
                    on_hold=_held, on_wake=_woke,
                    on_idle=lambda: _keep_pr_labels([], planner, repo=repo))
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
                # GRPH-2993: said before the wait, which can last a whole build. Until this
                # line the only sign was free seats beside ready work.
                live_n = sum(1 for c in children if c.running)
                observe.emit("spawning_stopped", reason=exc.reason, live=live_n, detail=(
                    f"{exc}; no more children are started"
                    + (f", waiting for {live_n} live child(ren) to finish" if live_n else "")))
                waited = _drain_live(wave, children, persist, planner, supervisor,
                                     limits, poll, sleep, debug, chosen_base.ref,
                                     prd=prd, line=line, drain=view, repo=repo)
                if exc.reason == "cap":
                    # GRPH-2428. A pass that spent every child slot is a pass like any other.
                    _count_pass(planner, mark.since(wave), stall_path, stall, progress,
                                prd=None if line else prd, on_notice=on_notice)
                if waited:
                    raise CapError(exc.reason,
                                   f"{exc} [waited for {waited} live child(ren) to finish "
                                   "and be reaped before exiting]") from exc
                raise
            result.wave = wave
            # The last cycle. Every cycle a hold ran before it was counted when it was held
            # (`_held`), so the backoff and the no-progress stop see each one (GRPH-2444).
            _count()
            result.no_progress = {
                "count": int(stall.get("count") or 0), "stalled": bool(stall.get("stall")),
                "reason": str((stall.get("stall") or {}).get("reason") or ""),
                "stopped": sorted(stall.get("stopped") or {})}
            # GRPH-2457. Where each touched item's time went since the last pass.
            result.stages = _add_stages(held_stages, _stages())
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
            _report_capacity_utilization(planner, wave, wave_name)
        detail = str(exc)
        if exc.reason == "spend_cap" and view is not None:
            # GRPH-2400. Running seats finished after the cap was reached and their spend
            # counts, so the drain can end over it. One more read, so the summary says by
            # how much; a read that fails leaves the last value read, said as that.
            detail = _spend_cap_final(view, planner, detail)
        return _stamp(Report(ok=False, reason=exc.reason, exit=1, detail=detail, wave=wave,
                      minted=minted, spawned=len(wave.spawned)))
    except KeyDead as exc:
        # GRPH-2721. The key idled out and this machine cannot renew it: one line naming why
        # and `gban login`, and an exit no restart will cure until a person signs in.
        wave.reason = "key_dead"
        return _stamp(Report(ok=False, reason="key_dead", exit=EXIT_KEY_DEAD, detail=str(exc),
                      wave=wave, minted=minted, spawned=len(wave.spawned)))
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
        watchdog_mod.current.stop_sampler()


def in_flight(children: list[Child], progress: dict) -> list[str]:
    """What a finished cycle left in flight (GRPH-2444): empty means it may exit.

    Read from what `_loop` leaves behind, not from the wording of a wait line: a child
    still running (`_leave` stops the ones that hold nothing, so this one holds an item),
    and the review rows the loop's last poll found held only until CI answers on their head
    (`progress["ci_held"]`, GRPH-2423). Each is finished by something outside this process,
    so exiting for the service to restart the drain only adds the restart interval to the
    wait. A wait on a person is not one: nothing here can end it.

    A CI run the loop does watch (`ci_pending`, a merge waiting on CI) never reaches here:
    the loop polls those itself and does not return while they run.
    """
    why: list[str] = []
    live = [c for c in children if c.running]
    if live:
        why.append(f"{len(live)} live child(ren)")
    held = sorted(str(h.get("item")) for h in (progress.get("ci_held") or []) if h.get("item"))
    if held:
        why.append(f"review held for CI: {', '.join(held)}")
    return why


def cycle_interest(children: list[Child], progress: dict) -> "events_mod.Interest":
    """The branches and items the next wait listens for (GRPH-2444): each CI-held review
    row and its branch, and each live child's branch and the items it holds."""
    interest = events_mod.Interest()
    for held in progress.get("ci_held") or []:
        if held.get("item"):
            interest.items.add(str(held["item"]))
        if held.get("branch"):
            interest.branches.add(str(held["branch"]))
    for child in children:
        if not child.running:
            continue
        if getattr(child, "branch", ""):
            interest.branches.add(str(child.branch))
        bound = getattr(child, "assigned", None)
        named = [*(getattr(child, "held_items", None) or []),
                 *(getattr(child, "review_items", None) or []),
                 bound.get("item") if isinstance(bound, dict) else None]
        interest.items |= {str(i) for i in named if i}
    return interest


#: Reasons a cycle ends on that no wait can change (GRPH-2444): the process exits on them
#: whatever is in flight, as it did before, and the service's restart is the next look.
NO_HOLD = frozenset({"config", "handoff-failed", outcome_mod.ADAPTER_DEAD})


def hold_cycles(
    cycle: Callable[[], Report], *, children: list[Child], progress: dict,
    interval: float, waker: "events_mod.Waker",
    on_hold: Callable[[Report], float | None] | None = None,
    on_wake: Callable[["events_mod.Wake"], None] | None = None,
    on_idle: Callable[[], None] | None = None,
) -> Report:
    """Run cycles until one ends with nothing in flight (GRPH-2444).

    The service restarting between cycles is not the wait: while a cycle leaves work in
    flight (`in_flight`), this waits on events for at most `interval` — the service's
    `--every`, now the fallback poll — and runs the next cycle in the same process, without
    a new registration. A cycle that ended on a `NO_HOLD` reason exits as before.

    `on_hold(result)` is called for each cycle that is held, before the wait: `run` counts
    the cycle as the pass it is (GRPH-2426, GRPH-2428) there. What it returns is the least
    the wait may last (the fruitless backoff), whatever arrives sooner.

    `on_wake(wake)` is called when the wait ends, before the cycle it starts (GRPH-2445):
    `run` puts what woke the cycle on its stage timings. An event that was dropped, or that
    arrives after the interval, changes nothing here: the wait ends on the poll and the next
    cycle reads the state itself, as every cycle does.
    """
    while True:
        result = cycle()
        why = in_flight(children, progress)
        if not why:
            return result
        if result.reason in NO_HOLD or result.exit == 2:
            observe.emit("cycle_exit", detail=(
                f"exiting on {result.reason} with work in flight ({', '.join(why)}): "
                "waiting here cannot change it"))
            return result
        observe.emit("cycle_hold", detail=(
            f"not exiting on {result.reason}: {', '.join(why)}; waiting on events "
            f"(poll interval {interval:.0f}s)"))
        owed = float((on_hold(result) if on_hold is not None else 0) or 0)
        # GRPH-3488. A held cycle has nothing to build; a finished pull request sits here.
        if on_idle is not None:
            on_idle()
        if owed:
            observe.emit("fruitless_backoff", detail=(
                f"the cycle's children claimed nothing; the next one starts no sooner "
                f"than {owed:.0f}s from now"))
        wake = waker.wait(cycle_interest(children, progress), interval, at_least=owed)
        watchdog_mod.current.progress(f"wake:{wake.by}")
        if owed:
            observe.emit("fruitless_backoff_done", detail=(
                f"the fruitless backoff ({owed:.0f}s) is over; resuming"))
        if on_wake is not None:
            on_wake(wake)


class PassMark:
    """What a wave held when a pass began (GRPH-2444).

    A wave's facts are cumulative over the process, and a process that holds between cycles
    runs more than one pass. `since(wave)` is the wave as the pass counters read it
    (`record_pass`, `_count_pass`), holding only what was added after the mark: the children
    spawned, the branches whose changed files moved, the merges that completed, the spend
    reported and the refusals recorded. An empty mark is the start of the process: `since`
    is then the whole wave.
    """

    def __init__(self, wave: Wave | None = None) -> None:
        self.spawned = 0
        self.touched: dict[str, list[str]] = {}
        self.merged: set = set()
        self.spend: set = set()
        self.refused = self.failed = 0
        if wave is None:
            return
        self.spawned = len(wave.spawned)
        self.touched = {k: list(v or []) for k, v in wave.touched.items()}
        self.merged = {k for k, got in wave.merged.items() if getattr(got, "ok", False)}
        self.spend = set(wave.spend)
        self.refused = len(wave.delegate_refused)
        self.failed = len(wave.spawn_failed)

    def since(self, wave: Wave) -> SimpleNamespace:
        return SimpleNamespace(
            spawned=list(wave.spawned[self.spawned:]),
            touched={k: v for k, v in wave.touched.items()
                     if v and list(v) != self.touched.get(k)},
            merged={k: got for k, got in wave.merged.items() if k not in self.merged},
            spend={k: row for k, row in wave.spend.items() if k not in self.spend},
            delegate_refused=list(wave.delegate_refused[self.refused:]),
            spawn_failed=list(wave.spawn_failed[self.failed:]),
            review_waits=list(wave.review_waits))


def _add_stages(total: dict, got: dict) -> dict:
    """Add one cycle's stage timings (`time_stages`) into `total`, and return `total`.

    `wakes` (GRPH-2445) is kept in cycle order, one entry per wait that started a cycle; it
    is on `total` only when a cycle carried the key, which is a run that holds.
    """
    for item, spans in (got.get("items") or {}).items():
        mine = total["items"].setdefault(item, {})
        for stage, seconds in (spans or {}).items():
            mine[stage] = float(mine.get(stage) or 0) + float(seconds or 0)
    total["completed"].extend(got.get("completed") or [])
    if "wakes" in got:
        total.setdefault("wakes", []).extend(got["wakes"] or [])
    return total


def _drain_live(wave, children, persist, planner, supervisor, limits, poll, sleep, debug,
                base, *, prd: str | None = None, line: str | None = None,
                drain=None, repo: Path | None = None) -> int:
    """After a cap exit, keep reaping until no spawned child is running (GRPH-1438).

    Returns how many live children it waited for. Reaping publishes each child's branch, the
    same path the main loop uses, so a commit made after the cap was hit still reaches the
    remote. Bounded by `watch_tick`, which stops a child past its wall-clock limit.
    """
    waited = sum(1 for c in children if c.running)
    reads = share_reads(planner, supervisor)
    while any(c.running for c in children):
        reads.begin()
        try:
            watch_tick(wave, children, limits, planner, debug=debug, persist=persist,
                       base_branch=base, repo=repo)
        except (ToolFailed, ServerUnreachable, NotPermitted) as exc:
            observe.emit("drain_retry", detail=str(exc))
        note_removed_links(wave, planner)
        note_cross_project_waits(
            wave, planner, **wait_pass_kwargs(prd=prd, line=line, drain=drain))
        finished = [c for c in children if not c.running]
        if finished:
            _report_exits(finished, supervisor, wave, ledger=planner)
            _reap_all(wave, finished, client=planner, base_branch=base)
            children[:] = [c for c in children if c.running]
            persist()
        if any(c.running for c in children):
            sleep(poll)
    reads.end()
    return waited


def registration_capabilities(drain: dict | None, host: str | None = None,
                              scope: dict | None = None, *,
                              version: str | None = None) -> dict:
    """The `capabilities` `until` registers with: this machine's host, and a service's drain.

    `version`, when passed, is this gbfleet's version (`gbfleet` on the dict). It is
    omitted when not passed: a caller that compares the dict for equality, and an
    older binary that never had the argument, must keep the shape they had. A
    reader treats a missing `gbfleet` as `unknown`, not as no run.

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
    if version:
        # GRPH-2600. The Fleet page names this version on a run that is draining a
        # scope without a host row. Only when the caller measured one.
        text = str(version).strip().replace("\n", "").replace("\r", "")[:64]
        if text:
            caps["gbfleet"] = text
            # GRPH-3503. Next to the version: this binary can mint a review key per
            # reviewer. The server decides from this flag, never from the version.
            caps["review_keys"] = True
    return caps



class _SeatRecorder:
    """Passes every call to the planner and keeps the last reply, so the reviewer's seat
    id (which `_take_seat` drops) is known when its key is minted (GRPH-3503)."""

    def __init__(self, planner) -> None:
        self._planner, self.last = planner, {}

    def call(self, tool, /, **arguments):
        got = self._planner.call(tool, **arguments)
        if tool == "mint_enrolment" and isinstance(got, dict):
            self.last = got
        return got

    def __getattr__(self, name):
        return getattr(self._planner, name)


def _review_keyed(seat: Seat, minted: dict, planner, row: dict, wave_name: str) -> Seat:
    """GRPH-3503. The reviewer's own key: bound to its review-only seat and the one item it
    reviews, so it is a different credential from the builders' and is refused every
    building tool. A server or client that cannot mint one leaves the seat on the drain's
    key, which is `advise`'s behaviour today (at `enforce` the server then refuses it)."""
    mint = getattr(planner, "mint_review_seat_key", None)
    seat_id = str((minted or {}).get("seat_id") or "")
    if not callable(mint) or not seat_id or not row.get("id"):
        return seat
    try:
        key = mint(seat=seat_id, item=str(row["id"]), wave=wave_name,
                   project_id=str(row.get("project_id") or ""),
                   label=f"review of {row['id']}")
    except ObservationRefused:
        return seat
    return replace(seat, api_key=key) if isinstance(key, str) and key else seat


def _build_keyed(seat: Seat, planner, wave_name: str) -> Seat:
    """GRPH-3503. The builder's own key: it can build and cannot claim a review or sign
    off, so it is a different credential from the reviewer's. A server or client that
    cannot mint one leaves the seat on the drain's key, which is `advise`'s behaviour
    today."""
    mint = getattr(planner, "mint_build_key", None)
    if not callable(mint):
        return seat
    try:
        key = mint(wave=wave_name,
                   project_id=str(getattr(planner, "project_id", "") or ""),
                   label="builder")
    except ObservationRefused:
        return seat
    return replace(seat, api_key=key) if isinstance(key, str) and key else seat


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
    # Local import: this function is the only caller that stamps the version, and
    # the package root does not import `until`.
    from . import __version__ as fleet_version
    caps = registration_capabilities(
        drain, scope=run_scope(prd, line, drain_record), version=fleet_version)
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


def _done_for_prune(planner) -> tuple[set[str], set[str]]:
    """`(done item ids, branches whose recorded items are all done)`.

    The branch half is the item's own `branch` field, not a drain lease
    (GRPH-2679). The server deletes the lease row when the child finishes, so
    the checkout's item has to be read from the item record. A branch that
    nobody records is absent: unknown is not finished. A branch recorded by an
    item that is not done is absent too. `review` is not done — the branch may
    still be the only copy of the work under review. An unread board is two
    empty sets, which removes nothing.
    """
    rows = item_status(planner)
    done = {
        item for item, row in rows.items()
        if isinstance(row, dict) and str(row.get("status") or "") == "done"
    }
    owners: dict[str, set[str]] = {}
    for item, row in rows.items():
        if not isinstance(row, dict):
            continue
        branch = str(row.get("branch") or "").strip()
        if branch:
            owners.setdefault(branch, set()).add(item)
    finished = {branch for branch, items in owners.items() if items <= done}
    return done, finished


def _done_item_ids(planner) -> set[str]:
    """Item ids the ledger says are done. An unread board is empty, which removes nothing."""
    return _done_for_prune(planner)[0]


def _say_stale(watch: "source_commit.TrunkWatch") -> None:
    said = watch.look()
    if said:
        observe.emit("gbfleet_stale", detail=said)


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
    lane_tiers: LaneTiers | None = None,
    launch_for: Callable[..., LaunchFactory] | None = None,
    matrix: "matrix_mod.Matrix | None" = None,
    adapter: str = "",
    model: str = "",
    merge: bool = False,
    merge_prds: "frozenset[str] | None" = None,
    follow_watcher_merge: bool = False,
    wave_base: "WaveBase | None" = None,
    acknowledge_reach: set[str] | None = None,
    verified_merges: Path | None = None,
    on_notice: Callable[[dict], None] | None = None,
    drain: "DrainView | None" = None,
    progress: dict | None = None,
    state: Path | None = None,
    rebase_log: Path | None = None,
    trunk_watch: "source_commit.TrunkWatch | None" = None,
    outage: RestartWait | None = None,
) -> Report:
    from .mcp import _runner_up, read_preferences
    profile, policy, pref_note, measured, cap_measured, tier_map = read_preferences(supervisor)
    observe.emit("preferences", detail=pref_note)
    # GRPH-2913. The lane preference in force, said once at startup — `none` included, so
    # a frontend item briefed cheap is traceable to "no preference was set".
    lane_tiers = lane_tiers or LaneTiers()
    observe.emit("preferences", detail=lane_tiers.describe())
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
    # GRPH-2639. Server time on this planner from here until the first item is actually
    # handed out. Reset so calls made while resolving the wave do not ride on an earlier
    # client's accumulator. Logged once, on the `cycle` event, immediately before `delegated`.
    if hasattr(planner, "server_s"):
        planner.server_s = 0.0
    cycle_said = False
    # GRPH-1753. Items whose spawn raised this pass. Skipped until the pass is
    # exhausted so the next item can start; cleared so the next pass retries.
    # Not `delegated`: marking them delegated hides them until the process
    # restarts, and the restart is what the open row then refuses.
    cooled: set[str] = set()
    # GRPH-2665. (adapter, model) pairs whose usage-limit notice was already sent.
    announced_limits: set[tuple[str, str]] = set()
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
    # GRPH-3540. Failed reviewers are counted per scope: a drain's reviewer is scoped to one
    # PRD or line, so one scope's reviewers cannot use up another scope's attempts.
    review_fails_by: dict[str, int] = {}
    # GRPH-3540. id(child) -> what this run saw of each reviewer it started: its scope, the
    # rows nobody was reviewing when it started, and who held which review claim while it
    # ran. A review outcome is credited to the reviewer that made it, read off the items: a
    # bounce between roster polls leaves neither ever_claimed nor review_items.
    reviewer_runs: dict[int, ReviewerRun] = {}
    ci_stuck: list[dict] = []
    ci_logged: set[tuple[str, str, str]] = set()  # GRPH-1392: events already logged
    builder_ci_logged: set[tuple[str, str, str]] = set()  # GRPH-1708
    gone_seen: dict = {}  # GRPH-1010: review branches found gone, and when a head was seen
    review_spawned: list = []  # GRPH-1374: children this loop spawned for review rows
    # GRPH-2564. Review rows each live child of this run has held, by agent id: sticky while
    # the child runs, so a hold the server reads as lapsed does not hand its row to a second
    # reviewer of ours while the first is still reading it.
    reviewing_seen: dict[str, set[str]] = {}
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
    # GRPH-2444. The review rows the last poll found held only on CI (GRPH-2423), each as
    # `{item, branch}`. Nothing in this loop watches that CI run, so it ends
    # `idle-with-waits` on them; `run` reads this to wait on the run instead of exiting.
    progress["ci_held"] = []
    # GRPH-1919: items an exited child left `in_progress`, until they are settled.
    exited: dict[str, dict] = {}
    ci_waits_adopted = False  # GRPH-3581
    # GRPH-842. One gate for the whole run, not one per spawn: a child spawned seconds ago
    # is not in the kernel's numbers yet, and a fresh reading per seat cannot know that. Its
    # charges expire, so an hour-long loop does not slowly refuse everything.
    room = Headroom(limits.child_memory)
    wave.headroom_at_start = room.baseline

    # GRPH-798: the ref children are cut from, resolved once and FETCHED once. A
    # remote-tracking ref is only as fresh as the last fetch, so skipping this would measure
    # every dependency as already merged — the same absence-reads-as-clean failure the stale
    # check in `supervisor` exists to avoid, on the check built to stop it.
    # A joined host reads the divvy unscoped and seats only its scope, the same way a
    # `--drain` host does (GRPH-2396, GRPH-2594). The probe below sends `prd_id`, which
    # that read must not. A one-scope `--prd` still probes: without it a server that
    # ignores the argument would drain the whole project.
    if prd and drain is None:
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

    reads = share_reads(planner, supervisor)

    def _leave(reason: str, code: int, **kw) -> Report:
        # GRPH-2791. The exit stops children by what they hold, so it asks the server and
        # not this tick's earlier answer: a child may have claimed since.
        reads.end()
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
                wave, (adapter, model), launch_factory, adapter=adapter, model=model,
                tiers=tiers, launch_for=launch_for, launch_factory=launch_factory,
                policy=policy, matrix=matrix) is None:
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
    # GRPH-2457. What this merger still watches when the pass ends, for the stage timings:
    # a `done` item waits to merge only while a merger here can end the wait. None when the
    # drain does not merge or its merger disabled itself.
    progress["merging"] = lambda: (
        set(merger.watching) if merger.enabled and not merger.disabled_because else None)
    # GRPH-2395. A `--drain` run has no `prd` and no `line`: which rows are this run's is the
    # record's answer, re-read every cycle. A one-scope run asks exactly what it asked before.
    #: item -> the scope key its seat was minted under, for the per-scope ceilings.
    seated_under: dict[str, str] = {}

    def _split(found: list[dict]) -> tuple[list[dict], list[dict]]:
        if drain is None:
            return _split_by_prd(found, prd, line)
        inside, outside = drain.split(found)
        # GRPH-2594. Review seats are seating. A joined host staffs only its scope;
        # the record's other review rows stay outside it.
        if not drain.seat_only:
            return inside, outside
        kept, rest = [], []
        for row in inside:
            key = str(row.get("line_id") or row.get("prd_id") or "")
            (kept if key in drain.seat_only else rest).append(row)
        return kept, [*outside, *rest]

    def _widened(beyond: list[dict]) -> list[dict]:
        extra = drain.widen(beyond) if drain is not None else _widen(beyond, prd, line)
        if drain is not None and drain.seat_only:
            extra = [r for r in extra
                     if str(r.get("line_id") or r.get("prd_id") or "") in drain.seat_only]
        return extra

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
        # GRPH-2594. A joined host's pool is the record's pool cut down to its scope.
        # The owner map and the record stay whole; only what is handed to the scheduler
        # is cut, so dropping this filter seats the record's other scopes.
        scopes = list(drain.scopes)
        if drain.seat_only:
            scopes = [s for s in scopes if s.key in drain.seat_only]
        return {"scopes": scopes, "ours": ours, "live_scopes": seats,
                "capacity": cap.seats, "owner": cycle_owner,
                "spend": drain.spend.verdict(), "leased": leased}

    # GRPH-2598. gh/push for this process, re-measured on the keep interval, not
    # every poll. `declared_caps` is the list the server was last told.
    cap_cache = heartbeat_mod.CapabilityCache(repo)
    declared_caps: list | None = None

    def _offer_names(live_now: list) -> list[str]:
        if drain is not None:
            cap = _drain_capacity(room, len(live_now), wave, adapter, tiers, matrix)
            names = [str(a) for a in (cap.adapters or ()) if a]
            if adapter and adapter not in names:
                names.append(adapter)
            return names
        return [adapter] if adapter else []

    def _declare_capabilities(live_now: list) -> None:
        """Tell the server what this host measured, before the merger asks.

        `renew_leases` and `update_offer` stay false: this post must not give
        cluster leases back and must not zero the seats the keep post records.
        A 404 is a scope in no drain — remembered until the next probe, so a
        scope added to a drain is declared on the next measurement. Any other
        miss is not remembered: the next poll tries again, and a failed probe
        is not "still has gh".
        """
        nonlocal declared_caps
        if not merger.enabled:
            return
        drain_ref = merger.drain
        scope_ref = "" if drain_ref else (merger.prd_id or merger.line_id)
        if not drain_ref and not scope_ref:
            return
        if not callable(getattr(planner, "post_drain_host", None)):
            return
        caps = cap_cache.current(_offer_names(live_now))
        # Unread push is not "lacks push" (GRPH-2598). Only a decided probe arms
        # the local seating gate; the server still sees the posted list.
        if host_leases is not None and cap_cache.push is not None:
            host_leases.note_capabilities(caps)
        if declared_caps == caps and not cap_cache.probed:
            return
        host = str(registration_capabilities(None).get("host") or "")
        if not host:
            return
        # The same id `keep` posts, so this stamp updates that row instead of
        # opening a second one that never carried an id (GRPH-2596, GRPH-2598).
        extra: dict = {}
        if host_leases is not None:
            extra["host_id"] = host_leases._token()
            proof = host_leases._proof()
            if proof:
                extra["host_proof"] = proof
            # A declaration replaces scopes. Repeat the ones this host seats, or
            # this stamp would clear a joined host's limit (GRPH-2594).
            extra["scopes"] = list(host_leases.scopes or [])
        try:
            got = planner.post_drain_host(
                agent_id=agent_id, drain=drain_ref, host=host, capacity=None,
                adapters=[], seats=0, keep=[], capabilities=caps, scope=scope_ref,
                renew_leases=False, update_offer=False, **extra)
        except ObservationRefused as exc:
            if getattr(exc, "status", None) == 404:
                declared_caps = list(caps)
            observe.emit("drain_host_unread", detail=f"capabilities not declared ({exc})")
            return
        except Exception as exc:  # noqa: BLE001 — an unread declaration is not a capability
            observe.emit("drain_host_unread", detail=f"capabilities not declared ({exc})")
            return
        if isinstance(got, dict) and got.get("accepted") is False:
            # The id was refused. `keep` draws the replacement; this stamp
            # tries again next poll rather than remembering a declaration
            # that did not land.
            return
        if host_leases is not None and isinstance(got, dict):
            host_leases._remember_proof(got)
        declared_caps = list(caps)

    def _keep_host(live_now: list) -> None:
        """GRPH-2411. Declare this host on its drain and renew what its live seats build."""
        if host_leases is None:
            return
        cap = _drain_capacity(room, len(live_now), wave, adapter, tiers, matrix)
        names = cap.adapters or (adapter,)
        measured = (cap_cache.current(names)
                    if callable(getattr(planner, "post_drain_host", None)) else None)
        host_leases.keep(live_now, owners, capacity=cap.seats, adapters=names,
                         capabilities=measured, push_absent=cap_cache.push is False)

    #: GRPH-2410. The scheduler's owner map for THIS cycle, made fresh after each record read:
    #: the seat count, its re-read before a mint and the delegation share one sweep.
    cycle_owner: sched.CycleOwners | None = None

    def _set_merger_scopes() -> None:
        """Land the PRDs this cycle's merge choice names (GRPH-2729).

        `--prd-merge` is frozen at spawn. `--follow-watcher-merge` asks each PRD scope's
        `watcher_merge` again: a PRD added with the opt-in while this process runs is
        landed on the next cycle, and one whose owner turns it off is not. A PRD the
        read did not answer for is left out and named — unread is not an opt-in and
        not a withdrawal.
        """
        if drain is None:
            return
        if follow_watcher_merge:
            chosen, unread = drain.watcher_merge_choice(planner)
            merger.scopes = drain.merge_scopes(chosen)
            if unread:
                observe.emit(
                    "drain",
                    detail=("merge choice unread for "
                            + ", ".join(unread)
                            + "; not landing them this cycle"),
                )
            return
        merger.scopes = drain.merge_scopes(merge_prds)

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
            _set_merger_scopes()
            # The cycle's owner map (GRPH-2410) was made for the scopes the record had when
            # this cycle read it. One that just left is seated no more, in this cycle too: a
            # map still naming its items would hand one to `_delegate_next` as a member of
            # a cluster it shares with a scope that stays.
            cycle_owner = sched.CycleOwners(drain.scopes)
        return left

    if drain is not None:
        _set_merger_scopes()
        wave.cycle.only = drain.seat_only or None
    # GRPH-2411 (P122 "Outposts"). A `--drain` run is one of possibly several hosts attached to
    # its record: it leases each cluster from the server before it seats it, and declares its
    # capacity, adapters and seats every cycle, renewing the leases its live seats still build.
    # GRPH-2596. Looked up here, not at import, so a test that points CONFIG_DIR at a
    # temp directory is the directory this process reads its host id from.
    from .service import CONFIG_DIR
    host_leases = (heartbeat_mod.DrainLeases(
        planner, drain=drain.ref, agent_id=agent_id,
        host=str(registration_capabilities(None).get("host") or ""),
        tip=heartbeat_mod.remote_tip(repo), landed=heartbeat_mod.merged_landed(repo),
        behind=heartbeat_mod.remote_behind(repo), place=heartbeat_mod.continue_at(repo),
        state_dir=CONFIG_DIR,
        scopes=sorted(drain.seat_only) if drain.seat_only else None)
        # A stand-in client with no REST surface (the in-process test fakes) has nothing to
        # lease from; every real `Graphban` has the method, so a real drain never skips it.
        if drain is not None and callable(getattr(planner, "post_cluster_lease", None))
        else None)
    # Items the GRPH-798 check HELD, with the finished dependencies they wait on. A merge
    # changes the answer, so these are lifted out of `delegated` when one lands.
    held: dict[str, list[str]] = {}
    #: GRPH-2994. The (rows, reason) the last `review_passed_over` event named.
    passed_over_said: tuple | None = None
    #: GRPH-2842. The sibling rebases this run already made, and the ones to try again.
    rebased = RebaseState()
    #: GRPH-2843. The recheck entries this run already wrote for a resolved rebase.
    rechecks = RecheckState()
    turns = MigrationTurns()
    #: GRPH-2844. Per merge: siblings rebased, clean, conflicted and resolved, in the log.
    merge_counts = MergeRebases(rebase_log)
    #: GRPH-2633. The last rate-limit notice text this run landed (None: never posted).
    rate_notice: str | None = None
    # GRPH-950: holds are blockers on the server, so they outlive the wave that wrote them.
    _resume_holds(planner, held, delegated, repo, base, prd=prd)
    quiet = _quiet_prd(planner, prd, merger, wave, _leave)
    if quiet is not None:
        return quiet
    rechecked = time.monotonic()

    def _matrix_tier(want: str) -> bool:
        return bool(want and want not in tiers.lanes and launch_for is not None
                    and matrix is not None)

    def next_candidate(seed: str, want: str):
        """The next matrix winner for `want`, exhausted adapters skipped; None when none is left."""
        if not _matrix_tier(want):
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

    def piece_lane(tier: str):
        """The matrix's `(adapter, model, effort)` for a piece's subagent at `tier`, or None
        (GRPH-2838). Read with no item's capabilities: a piece has no brief of its own yet.
        Nothing is logged or recorded as a resolution, because nothing is spawned here."""
        if launch_for is None or matrix is None:
            return None
        res = matrix.resolve(tier=tier, profile=profile, policy=policy, measured=measured,
                             installed=_skip_exhausted(wave, matrix_mod.installed_checker()),
                             cap_measured=cap_measured)
        if res.winner is None:
            return None
        return res.winner.harness, res.winner.model, res.winner.effort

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

    def _cap_or_withdraw(seed: str, want: str) -> None:
        """`_cap_children` for an item this pass already delegated (GRPH-2993).

        At the cap no child starts, so the delegation is closed on the way out. Left open it
        refuses the next run's delegation of the same item until it expires.
        """
        try:
            _cap_children(wave, limits, item=seed)
        except CapError:
            _withdraw_spawn(seed, want or "cheap")
            raise

    def next_lane(seat, factory, chosen):
        """The next `--tier` lane or `--adapter` that is neither dead nor out of quota
        (GRPH-3357), in the dead-adapter order; None when none is left. A block parent
        moves only to another lane at frontier or above."""
        if seat.block is not None:
            got = block_lane(chosen, factory, wave=wave, tiers=tiers, launch_for=launch_for,
                             policy=policy, matrix=matrix)
        else:
            got = _live_lane(wave, chosen, factory, adapter=adapter, model=model,
                             tiers=tiers, launch_for=launch_for,
                             launch_factory=launch_factory, policy=policy, matrix=matrix)
        if got is None or got[1][0] in wave.vendor_out or wave.adapters.is_dead(got[1][0]):
            return None
        return got

    def _say_spent(seed: str) -> None:
        """The person's one notice when a spent account stops the run (GRPH-3357)."""
        waiting = set(getattr(wave, "deferred_to_reset", None) or [])
        try:
            got = planner.call("search_items", status="next", fields="full", limit=1000)
            waiting.update(str(r["id"]) for r in _split(list(got.get("results") or []))[0])
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            observe.emit("drain_notice_failed", detail=f"waiting items unread: {exc}")
        notify_spent_account(planner, wave, None if line else prd, sorted(waiting),
                             on_notice=on_notice)

    def failover(seat, seed, want, factory, chosen):
        """GRPH-1247, GRPH-1372. Spawn; on a vendor limit, take the next record or vendor.

        The retry is a new process on the SAME seat — the child never registered, so the
        enrolment was not consumed and no second one is minted. The failed process and its
        worktree are reaped by `_start`. The first limit on a vendor may try one other record
        on it; the second stops the walk, the vendor is excluded and the matrix resolves again.
        Ends the wave with `capacity` (not `cap`, not `vendor_limit`) when nothing is left.
        """
        nonlocal cycle_said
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
                        # GRPH-2447: the seed's rework, read before its delegation. A
                        # review spawn has no seed, and `flags` may not exist yet.
                        rework=flags.get("rework") if seed else None,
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
                        # GRPH-2454. The batch's other items are this child's too: a mate
                        # sent back on red CI is not seated on a second child while this
                        # one runs, and is released with the seed when it exits.
                        _follow_batch(child, seat, flags, owners)
                        _forget_refused(wave, seed)
                        # GRPH-1849. Present only when this seed jumped a backlog member.
                        # An absent reason is the old walk: first ready member by id.
                        jumped = flags.get("delegated_reason")
                        if not cycle_said:
                            # The run's own measurement of server time before the first
                            # delegation (GRPH-2639). A `--line` cycle on a project this
                            # size has to seat work inside 120s of this number.
                            observe.emit(
                                "cycle",
                                server_s=round(float(getattr(planner, "server_s", 0.0)), 3),
                                detail="server time before first delegation",
                            )
                            cycle_said = True
                        observe.emit(
                            "delegated", item=seed, tier=want or "",
                            bound=bool(seat.item),
                            **({"reason": jumped} if jumped else {}),
                        )
                    if chosen[0] and chosen[0] not in wave.vendors_launched:
                        wave.vendors_launched.append(chosen[0])
                    return "spawned"
                except ModelLimited as caught:
                    # GRPH-2665. Not a ConfigError and not a cooled failure: the same item
                    # is offered again until this model has been limited three times, and
                    # then only that model is held. Withdrawing keeps the delegation from
                    # sitting open while the next tier on this adapter still spawns.
                    outcome_mod.save_model_limits(wave.adapters, state)
                    if seed:
                        _withdraw_spawn(seed, want or "cheap")
                        delegated.discard(seed)
                        retry.discard(seed)
                    key = (caught.adapter, (caught.model or "").casefold())
                    hold = wave.adapters.limited.get(key)
                    if hold is not None and key not in announced_limits:
                        announced_limits.add(key)
                        sentence = outcome_mod.hold_sentence(hold)
                        if seed:
                            wave.model_holds[seed] = sentence
                        notify_model_limited(
                            planner, wave, None if line else prd, hold,
                            item=seed or "", on_notice=on_notice)
                    return "limited"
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
                    # GRPH-3329. The reason rides on the event (so `ready_item_left`
                    # carries it) and on the exit line: a fetch that failed is not
                    # "held by an unknown checkout".
                    observe.emit(
                        "resume_blocked",
                        item=blocked.item or seed,
                        worktree=blocked.worktree,
                        branch=blocked.branch,
                        detail=blocked.said,
                    )
                    # GRPH-2031. On the spawn_failed record too, so a cycle that ends
                    # on it names the item and the holder, not a bare "spawn_failed".
                    blocked_line = (
                        f"{blocked.item or seed}: resume_blocked: {blocked.said}"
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
                except wt_mod.WorktreeUnavailable as exc:
                    # GRPH-2679. The slot search found no path it could cut. Not a
                    # ConfigError the log alone carries, and not a spin: the item
                    # stays next, and the notice names it and the path.
                    notify_worktree_unavailable(
                        planner, item=seed or exc.item, path=str(exc.path),
                        prd=None if line else prd, on_notice=on_notice,
                    )
                    _record_spawn_failed(seed, exc)
                    if seed:
                        _withdraw_spawn(seed, want or "cheap")
                        cooled.add(seed)
                        delegated.discard(seed)
                        retry.discard(seed)
                        _note_left(seed, exc)
                    return "failed"
                except KeyDead:
                    raise  # GRPH-2721: a dead key ends the run, not one item's spawn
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
            if nxt is None and not _matrix_tier(want):
                # A pinned tier, a review, or no matrix: the operator's other lanes.
                nxt = next_lane(seat, factory, chosen)
            if nxt is None:
                wave.reason = "capacity"
                bucket = getattr(wave, "deferred_to_reset", None)
                if bucket is None:
                    wave.deferred_to_reset = []
                    bucket = wave.deferred_to_reset
                if seed and seed not in bucket:
                    bucket.append(seed)
                if seed:
                    # Left open, it refuses the next run's delegation until it expires.
                    _withdraw_spawn(seed, want or "cheap")
                _say_spent(seed)
                raise CapError("capacity", _capacity_detail(
                    wave, str(exc), _configured_adapters(adapter, tiers))) from exc
            # The failed attempt is superseded by the retry, not a second failure.
            del wave.failures[mark[0]:]
            del wave.unredeemed[mark[1]:]
            wave.unused_seats = mark[2]
            prev = chosen
            factory, chosen = nxt
            seat = replace(seat, declare=matrix_mod.declaration(
                chosen[0], chosen[1], want or None, matrix, effort=_effort_of(chosen)))
            _note_failover(prev, chosen, seed)

    # GRPH-2263: why the bench is still closed, logged once per distinct reason this run.
    bench_wait = _BenchWait()

    def _model_hold_reason(_candidate: str, _details: dict, want: str) -> str | None:
        """The notice when `want` maps only to a model this run is holding (GRPH-2665)."""
        lane = _tier_lane(want, tiers)
        if lane is None:
            return None
        hold = wave.adapters.matching_hold(lane[0], lane[1], outcome_mod.wall_now())
        if hold is None:
            return None
        sentence = outcome_mod.hold_sentence(hold)
        wave.model_holds[_candidate] = sentence
        return sentence
    #: GRPH-3024: the last pass read the server all the way to its worker count.
    answered = False
    prune_state: dict = {}
    while True:
        if answered and outage is not None:
            outage.recovered()
        answered = False
        progress["minted"] = minted
        # GRPH-2791. One tick reads the roster once and each item once, whoever asks; what
        # the last tick read is forgotten here.
        reads.begin()
        # GRPH-1786. A pass that is still running is not a silence, even when it has
        # nothing new to log. A pass blocked inside the next call never reaches here.
        observe.touch_loop()
        if trunk_watch is not None:
            _say_stale(trunk_watch)
        # GRPH-2665. A reset that arrived between polls puts the item back on offer.
        # Sentences are rewritten by the next delegate pass, so a lifted hold is not
        # still reported as the reason the run is waiting.
        if wave.adapters.release_expired(outcome_mod.wall_now()):
            outcome_mod.save_model_limits(wave.adapters, state)
            wave.model_holds.clear()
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
            _set_merger_scopes()
            # GRPH-2410. Never carried from the last cycle: a moved item or an added scope
            # is read afresh here, once.
            cycle_owner = sched.CycleOwners(drain.scopes)
        # GRPH-2234. Before anything this cycle can spawn, so the slot search counts
        # only branches that are still live.
        # GRPH-2597. The cycle's record read, whole: every live lease's branch, including
        # hosts serving a scope this run does not seat. A run with no record passes none.
        _prune_wave_slots(
            wave, repo, wave_name, base, prune_state,
            leases=drain.leases if drain is not None else None,
            children=children,
            done_of=lambda: _done_for_prune(planner),
        )
        # GRPH-1056. This loop IS the supervisor working. An `mcp` that merely stays
        # up does not touch, and past the idle threshold the next `hold` stops it.
        # Touching here is what keeps a long drain from being read as that.
        if wave.lock is not None:
            wave.lock.touch()
        # GRPH-2599. Measured before the reap, so a host without `gh` pushes and
        # records the build instead of opening the PR. A run with no drain record
        # leaves this None, and opening stays as it was.
        if drain is not None:
            wave.capabilities = cap_cache.current(
                _offer_names([c for c in children if getattr(c, "running", False)]))
        # GRPH-869: planner, not supervisor. `watch_tick` → `_reap_exited` → `_publish`
        # → `propose_branch` → `update_item`. The same tick also proposes a draft when a
        # running child pushes its own branch (GRPH-2758), so CI can attest `suite_green`
        # while the claim is still held. The supervisor allowlist is two reads;
        # `update_item` is on the planner. Passing supervisor here opened the PR and
        # then logged "PR opened but not recorded" on every item.
        watch_tick(wave, children, limits, planner, debug=debug, persist=persist,
                   base_branch=base, scope_prd=prd, repo=repo)
        note_removed_links(wave, planner)
        note_cross_project_waits(
            wave, planner, **wait_pass_kwargs(prd=prd, line=line, drain=drain))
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
                rows_for_reap, beyond = [], []
            unheld_at_reap = [r for r in rows_for_reap
                              if not review_held(r) and not review_hold_withheld(r)
                              and str(r.get("id")) not in stopped]
            # GRPH-3540. Every review row as just read, this run's or not: an item in it has
            # not left review, and the holders on it are who is reviewing right now.
            _note_review_holds(reviewer_runs, children, [*rows_for_reap, *beyond])
            in_review = {str(r.get("id")): r for r in [*rows_for_reap, *beyond] if r.get("id")}
            for child in finished:
                reviewer_run = reviewer_runs.get(id(child))
                child_scope = reviewer_run.scope if reviewer_run is not None else None
                scope_key = child_scope if child_scope is not None else ""
                if child_scope is None or drain is None:
                    scope_unheld = unheld_at_reap
                else:
                    scope_unheld = [r for r in unheld_at_reap
                                    if _scope_of(drain.bind(r)) == child_scope]
                if child.agent_id is None and wave.adapters.is_dead(child.adapter):
                    # GRPH-2118. Its adapter is dead, not the review: the streak that killed
                    # it is not reviewers failing. The next reviewer starts on a fallback
                    # lane, or `_leave` exits naming the adapter.
                    review_fails_by[scope_key] = 0
                else:
                    # GRPH-3540. Per scope; a reviewer that did review is not a failure.
                    # A claim on the roster is not a disposition: sign-off, bounce or pass
                    # is read off the items, including a bounce the roster never saw, and
                    # credited to the reviewer that made it, not to the one exiting now.
                    failing = scope_unheld and not child.held_items
                    reviewed: bool | None = False
                    if reviewer_run is not None:
                        reviewed = _reviewer_reviewed(
                            planner, reviewer_run,
                            str(getattr(child, "agent_id", None) or ""), in_review)
                    _count_reviewer_exit(
                        review_fails_by, scope_key,
                        reviewed=reviewed,
                        scope_unheld=bool(scope_unheld), held=bool(child.held_items))
                    if failing and not child.held_items and not reviewed:
                        # GRPH-2499. Its refusal is read again before another reviewer starts.
                        forget_review_reads(review_refused)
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
            _release_delegated(delegated, owners, finished, held,
                               keep=outcome_mod.reach_refused_ids(wave.delegate_refused))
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
                f"the drain record {drain.ref!r} could not be read: {drain.error}",
            ) from ServerUnreachable(drain.error, restarting=drain.restarting)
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
            _note_review_holds(reviewer_runs, children, rows + rows_outside)
            # Capture only this run's rows, before staffing can widen the pass.
            verification = sched.Verification.start(
                getattr(planner, "project_id", ""), agent_id, base, rows)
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
            # GRPH-2843. A row back from a conflicted rebase gets its `recheck` entry (the
            # hunks the resolution changed) before a reviewer is started for it. No row is
            # removed: a review never waits on this.
            record_rechecks(planner, repo, base, rows, remote=remote, agent_id=agent_id,
                            state=rechecks)
            merge_counts.resolved(repo, rows, wave.merged, remote=remote)
            # GRPH-3528. A migration number main has taken is renumbered here, one PR per main
            # head, before the red it causes can send the row back. Held rows sit this pass out.
            migration_turns(
                planner, repo, base, remote, rows, turns=turns, live=live,
                under_review=_reviewed_by_live_child(live, reviewing_seen),
                review_spawn_open=_review_busy(live, review_spawned),
                stopped=stopped, logged=ci_logged, agent_id=agent_id)
            turn_ids = {str(r.get("id")) for r in turns.held}
            rows = [r for r in rows if str(r.get("id")) not in turn_ids]
            wave.review_waits[:] = [w for w in wave.review_waits if MIGRATION_WAIT not in w]
            wave.review_waits.extend(turns.waits)
            # GRPH-1830. A blocker on a review row, or NOT YET twice on an unchanged head: the
            # server withholds it from `claim_review`, so a reviewer spawned for it can only
            # exit holding nothing. It waits on a person and starts no review child.
            needs_person = [r for r in rows if review_needs_person(r)]
            # GRPH-2423. NOT YETs that only waited on CI hold the row too, but for CI: it
            # starts no reviewer, is not reported as a person's, and gets one again when
            # `suite_green` lands on its head and the server releases it.
            ci_held = [r for r in rows if review_held_for_ci(r)]
            # GRPH-2591. A hold that only waits on CI never ends when the PR
            # conflicts, or when no run was registered for the head. Bounce
            # those on this pass. A recorded URL whose PR cannot be read stays
            # the CI wait it was. A row with no pull request at all is not that
            # wait (GRPH-2776): CI never starts, and the line names the missing PR.
            kept_held: list[dict] = []
            missing_pr: list[dict] = []
            for held_row in ci_held:
                held_branch, held_head = review_ci_branch(repo, held_row, ci_logged)
                if _release_if_ci_will_not_run(
                        repo, held_row,
                        branch=held_branch or str(held_row.get("branch") or ""),
                        head=held_head or str(held_row.get("head_commit") or ""),
                        logged=ci_logged, planner=planner, agent_id=agent_id,
                        allow_no_run=True):
                    continue
                if _recorded_pr_url(held_row):
                    kept_held.append(held_row)
                else:
                    missing_pr.append(held_row)
            ci_held = kept_held
            progress["ci_held"] = [{"item": str(r.get("id") or ""),
                                    "branch": str(r.get("branch") or "")} for r in ci_held]
            # GRPH-3211. A head whose CI jobs were only killed stays: `_ci_attested` below
            # reruns them once, and never returns the row as one to start a reviewer for.
            rows = [r for r in rows if not review_hold_withheld(r) or review_held_for_rerun(r)]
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
            # GRPH-3775: a fresh listing still carries the note after a late push or a
            # repaired PR. Recheck before the stuck filter can keep it out of _ci_attested.
            for r in rows:
                if branch_mismatch_note(r):
                    reconcile_review_branch(
                        repo, r, planner=planner, agent_id=agent_id, logged=ci_logged)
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
            waits.extend(w for w in turns.waits if w not in waits)
            # GRPH-3527. A review row with no PR and no child building it gets one now,
            # whatever else this pass staffs. `no_pr` may not be opened or reviewed.
            no_pr = propose_unlinked_reviews(
                planner, wave, rows + ci_stuck + missing_pr + turns.held, repo, base, live, ci_logged,
                waits, agent_id=agent_id)
            for rid in sorted(no_pr):
                wait_line = f"{rid}: review waits on its PR being opened"
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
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
            # cycle still ends `idle-with-waits` and the next cycle reads the released row.
            # GRPH-2444: `run` starts that cycle on the CI event, in this process, when it
            # holds between cycles (`hold_cycles`); otherwise the service's restart does.
            ci_held_now = {ci_held_line(r) for r in ci_held}
            missing_now = {missing_pr_line(r) for r in missing_pr}
            wave.review_waits[:] = [w for w in wave.review_waits
                                    if ((CI_HELD_MARK not in w and MISSING_PR_MARK not in w)
                                        or w in ci_held_now or w in missing_now)]
            for wait_line in sorted(ci_held_now):
                if wait_line not in waits:
                    waits.append(wait_line)
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
                    observe.emit("review_waits_on_ci", detail=wait_line)
            for wait_line in sorted(missing_now):
                if wait_line not in waits:
                    waits.append(wait_line)
                if wait_line not in wave.review_waits:
                    wave.review_waits.append(wait_line)
                    observe.emit("review_waits_on_pr", detail=wait_line)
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
            # GRPH-2759. Nothing is live, so this is not `--max-children`. A restart
            # that answers 502 (or refuses the connection) on `search_items` used to
            # exit `cap`, and the no-progress counter counts a `cap` exit as a pass
            # (GRPH-2428). Name the unread call and keep the error. `cap` stays the
            # exit where spawned reached the operator's own limit.
            wave.reason = "server_unreachable"
            raise CapError(
                "server_unreachable",
                f"search_items unreachable; leftover review is unknown, not empty ({exc})",
            ) from exc
        wd.progress("review/waits read")
        for item_id, why in stopped.items():
            wave.cycle.note_skip(item_id, f"held: {why}")
        # GRPH-1919. An item its child left in_progress is not an empty board: it is
        # handed to review once its head is green, or named under the gate holding it.
        if not ci_waits_adopted:
            _adopt_ci_waits(planner, exited, prd=prd, line=line, drain=drain)
            ci_waits_adopted = True
        exit_lines, exit_ci_pending = _settle_exited(planner, exited, wave, repo, agent_id)
        for wait_line in exit_lines:
            if wait_line not in waits:
                waits.append(wait_line)

        # GRPH-846, GRPH-880. The merger discovers candidates from the attestation, not from
        # observing departures. An item already `done` with a sign_off attestation is a
        # candidate on the first tick.
        # GRPH-2598. This cycle's measurement lands before the ask, so a host that
        # lost `gh` is not granted on a declaration from the previous cycle.
        if drain is not None:
            wave.capabilities = cap_cache.current(_offer_names(live))
        _declare_capabilities(live)
        merger.gh_unread = cap_cache.gh_unread
        landed = merger.tick(wave)
        # GRPH-3612. Shadow grouped full runs: never merge, and never wait on the trial.
        trial_cycle_async(
            planner, repo, base, prd=prd, line=line, drain=drain, state=state,
            background=False)
        if rebased.owed and not landed:
            # GRPH-2899. A handoff or a head note the server refused is written again on
            # the next pass, not only when another merge lands. `rebase_siblings` does it
            # itself on a pass that has one.
            settle_owed(planner, repo, base, rebased, live=live, remote=remote,
                        agent_id=agent_id)
        if landed:
            # GRPH-2842. Every open sibling that shares a file with what just merged is
            # rebased onto the new trunk before its next CI run. One with a live child is
            # left to that child; a conflict goes to a child with the hunks.
            # `base` is the wave's ref as resolved, `origin/<branch>`, and is passed as is.
            siblings = rebase_siblings(
                planner, repo, base, wave.merged, live=live, remote=remote,
                owns=(drain.owns if drain is not None
                      else (lambda r: _in_wave_scope(r, prd, line))),
                agent_id=agent_id, state=rebased)
            merge_counts.landed(wave.merged, siblings, rebased)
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
                if not _lift(planner, item_id):
                    continue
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
        # GRPH-2633. One drain notice per run while a GitHub rate limit holds this drain;
        # the empty text clears it when the reset passes. Building goes on regardless:
        # only the GitHub calls wait.
        rate_notice = notify_rate_limit(
            planner, (drain.name or drain.ref) if drain is not None else merger.drain,
            posted=rate_notice)
        try:
            need = _wanted_workers(planner, supervisor, live_n=len(live),
                                   max_workers=limits.max_workers, prd=prd, line=line,
                                   wave=wave, **_drain_args(live))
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
                ) from exc
            if not live and isinstance(exc, ServerUnreachable):
                # collision_clusters runs before fleet_status. Its timeout is the
                # same lie as the roster one: spawned is still 0, so this is not
                # `--max-children`. Name the call and keep the error.
                tool = getattr(exc, "tool", "") or "wanted_workers"
                wave.reason = "server_unreachable"
                raise CapError(
                    "server_unreachable",
                    f"{tool} unreachable in wanted_workers: {exc}",
                ) from exc
            if isinstance(exc, ToolFailed):
                raise
            sleep(poll)
            continue
        answered = True

        if need <= 0:
            # Nothing to delegate, on a divvy that answered: what the last delegation pass
            # could not read is not what holds this one (GRPH-2816).
            wave.cycle.note_unread(ledger_mod.DELEGATION, ())
        if line is not None and not prd:
            # GRPH-2263. Here, before the spawn and busy branches `continue`: a pass that skips
            # the bench for a child or a build never reaches the tick below.
            bench_wait.check(
                planner, rows=rows, live=live, need=need,
                need_past=lambda n=need: _need_past_refusals(planner, n, prd=prd, line=line,
                                                             refused=wave.delegate_refused))

        #: This pass's build seats before the hand-over below zeroes `need` (GRPH-3207). The
        #: bench reads this one: an item that cannot start now still goes before a bench run.
        wanted = need
        #: GRPH-3207. A build this pass could not start that will become startable by itself
        #: (a reservation, its own CI). The drain waits for it instead of counting to idle.
        build_waits = False
        if need > 0:
            # Re-read before minting into a cluster that just filled (allocation race).
            try:
                need = _wanted_workers(planner, supervisor, live_n=len(live),
                                       max_workers=limits.max_workers, prd=prd, line=line,
                                       wave=wave, **_drain_args(live))
            except ServerUnreachable as exc:
                wd.retry("wanted_workers(recheck)", exc)
                sleep(poll)
                continue
            wanted = need
            if need <= 0:
                sleep(poll)
                continue
            # Before the mint, not after it. A seat minted into a machine with no room is a
            # consumed enrolment nothing registers on, and `--mint-tries` is finite.
            if _no_room(wave, room, len(live)):
                wave.cycle.note_divvy(stopped="no slot: no memory room for another child")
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
                                              wave=wave,
                                              merger=merger, bound_out=flags,
                                              live=live, owners=owners,
                                              skip=cooled | set(stopped),
                                              in_base=wave.in_base,
                                              acknowledge_reach=acknowledge_reach,
                                              leases=host_leases,
                                              refused_text=refused_text,
                                              model_hold=_model_hold_reason,
                                              lane_tiers=lane_tiers,
                                              **{k: v for k, v in _drain_args(live).items()
                                                 if k != "capacity"})
            # GRPH-2395. The scope this seed was seated under: `(prd, line)` of its seat,
            # and the key the scope's ceiling counts it against. The wave's own on a
            # one-scope run.
            seat_prd, seat_line = flags.get("bind") or (prd, line)
            _note_delegation(wave, flags)
            if drain is not None and seed is not None:
                seated_under[seed] = str(seat_line or seat_prd or "")
            for refused_item, why in flags.get("refused", ()):
                _note_refused(wave, refused_item, why)
                _remember_refused(wave, refused_item, why, "bound_seat_refused")
                _notice_reach_refusal(wave, refused_item, why)
            for pin_line in flags.get("pin_waits") or []:
                if pin_line not in wave.pin_waits:
                    wave.pin_waits.append(pin_line)
            # GRPH-2701. Present even when empty: this pass looked, and an empty list
            # clears a path that has since appeared. Absent means the pass returned
            # before it could read the clusters, so the previous finding stays.
            if "touchpoints_missing" in flags:
                wave.touchpoints_missing = [
                    {"item": str(row.get("item") or ""),
                     "paths": [str(p) for p in (row.get("paths") or [])]}
                    for row in flags["touchpoints_missing"]
                    if isinstance(row, dict) and row.get("item") and row.get("paths")]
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
            if seed is not None and seed_awaits_own_ci(
                    planner, seed,
                    brief=bool(want and want not in tiers.lanes
                               and launch_for is not None and matrix is not None)):
                # GRPH-2637. The server should already refuse the claim. This is the
                # drain's own check: withdraw the seat and do not start the child.
                observe.emit(
                    "own_ci_hold", item=seed,
                    detail=(f"{seed}: pushed head has no suite_green yet after an earlier "
                            "CI verdict; not spawning another child"))
                _withdraw_spawn(seed, want or "cheap")
                delegated.discard(seed)
                seed = code = None
                build_waits = True
            if seed is None and flags.get("pinned_until"):
                # GRPH-1332, GRPH-1324. A bounced item reserved for its author is a wait,
                # not idle — including when that author's child has already exited and
                # nobody can retry inside the pin. The pin ends when the server stops
                # reporting it (expiry, or the author going offline). Not marked
                # delegated, so the next tick offers it again. Progress, not a stall:
                # waiting out the pin is the work of this tick.
                build_waits = True
                wd.progress("pinned")
            if seed is None and flags.get("moved"):
                # GRPH-3546. The item changed between the listing and the write. The next
                # pass lists it again, so this tick is a wait, not idle and not a stall.
                build_waits = True
                wd.progress("moved")
            if seed is None and "touchpoints_missing" in flags:
                # GRPH-3207. This pass read the ready work and could start none of it, so
                # its seat may go to a review: the review branch below runs at `need <= 0`.
                # The reason does not matter. `_wanted_workers` counts every free cluster,
                # and an item can be free there and still not startable here: refused by the
                # server now or on an earlier pass (GRPH-2260), cooled (GRPH-2031), outside
                # this repo (GRPH-2589), naming no file (GRPH-2701), leased to another host
                # (GRPH-2994), reserved for its author, or held for a model limit, a live
                # session or a dependency. A list of those reasons was one short each time a
                # drain stalled. `touchpoints_missing` is present only when the pass read
                # the clusters: a read that failed does not say that nothing can start.
                need = 0
            if (seed is None and cooled and not build_waits
                    and (_review_busy(live, review_spawned)
                         or not _unreviewed_rows(rows, live, reviewing_seen))):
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
            if seed is not None:
                # GRPH-1458: a reopen_on_red item reaches its next child with the failing
                # tests named, not just the failing jobs.
                name_red_tests(planner, repo, seed, agent_id)
            block = flags.get("block")
            if seed is not None and block is not None and not code:
                # GRPH-2837. An unbound child claims what the divvy gives it, so it might not
                # hold this block. Not spawned.
                why = "the server returned no bound seat, which a block parent needs"
                observe.emit("delegate_refused", item=seed, detail=why)
                _remember_refused(wave, seed, why, "bound_seat_refused")
                _note_refused(wave, seed, why)
                _withdraw_spawn(seed, want or "frontier")
                sleep(poll)
                continue
            if seed is None:
                # No takeable work this tick. Fall through to the idle counter below.
                pass
            elif code:
                empty = 0
                seat = Seat(shared=dict(shared or {}),
                            code=code, server_url=server, api_key=current_key(api_key),
                            role="worker",
                            item=seed, bound_only=bool(flags.get("bound_only")),
                            batch=tuple(tuple(pair) for pair in flags.get("batch") or ()),
                            block=block,
                            lanes=(piece_lanes(tiers, piece_lane) if block is not None
                                   else ()))
                seat = _build_keyed(seat, planner, wave_name)
                minted += 1
                factory = launch_factory
                chosen = (adapter, model)
                gone = ""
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
                        if block is not None:
                            # GRPH-2837. A plain item goes on to this run's own adapter. A
                            # block does not: nothing says that adapter is frontier.
                            gone = f"no model at tier {want} for a block parent: {res.refused}"
                # GRPH-2118. Never spawn on an adapter this run called dead.
                if block is not None:
                    live_lane = block_lane(chosen, factory, wave=wave, tiers=tiers,
                                           launch_for=launch_for, policy=policy, matrix=matrix)
                    if live_lane is None:
                        # This item cannot be staffed; the run's plain items still can.
                        gone = gone or (f"{chosen[0]} is dead this run and no other lane at "
                                        "frontier or above can take a block parent")
                        live_lane = (factory, chosen)
                else:
                    live_lane = _live_lane(wave, chosen, factory, adapter=adapter, model=model,
                                           tiers=tiers, launch_for=launch_for,
                                           launch_factory=launch_factory,
                                           policy=policy, matrix=matrix)
                if live_lane is None:
                    _withdraw_spawn(seed, want or "cheap")
                    return _leave(outcome_mod.ADAPTER_DEAD, 1, waits=waits)
                _fall_back(wave, chosen, live_lane[1], seed)
                factory, chosen = live_lane
                # GRPH-2281. A row the box knows its harness no longer offers is refused here,
                # before any spawn, with the reason. No other model is tried in its place.
                gone = gone or _unavailable_reason(planner, chosen)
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
                _cap_or_withdraw(seed, want)
                spawned_for.setdefault(seed, "")
                if failover(seat, seed, want, factory, chosen) in ("failed", "unstaffed"):
                    continue
                fail_rounds = 0
                wd.progress(f"spawned for {seed}")
                continue
            else:
                empty = 0
                seat, minted_one = _take_seat(
                    pool, planner, agent_id, wave_name, server, current_key(api_key),
                    mint_left=mint_left, mint_deadline=mint_deadline, sleep=sleep,
                    role="worker", prd=seat_prd, line=seat_line,
                )
                seat = _build_keyed(seat, planner, wave_name)
                if minted_one:
                    minted += 1
                    mint_left -= 1
                factory = launch_factory
                chosen = (adapter, model)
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
                live_lane = _live_lane(wave, chosen, factory, adapter=adapter, model=model,
                                       tiers=tiers, launch_for=launch_for,
                                       launch_factory=launch_factory,
                                       policy=policy, matrix=matrix)
                if live_lane is None:
                    _withdraw_spawn(seed, want or "cheap")
                    return _leave(outcome_mod.ADAPTER_DEAD, 1, waits=waits)
                _fall_back(wave, chosen, live_lane[1], seed)
                factory, chosen = live_lane
                # GRPH-732: the child is told what it is, because only this side knows.
                if chosen[0]:
                    seat = replace(seat, declare=matrix_mod.declaration(
                        chosen[0], chosen[1], want or None, matrix, effort=_effort_of(chosen)))
                _cap_or_withdraw(seed, want)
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
        # GRPH-2494. Poll again before the review rows are matched against `live`: a review
        # spawn that exited since the top of this pass claimed nothing and holds nothing, so
        # its rows get a new reviewer now. The next pass's `finished` reaps and records it.
        live = [c for c in live if c.running]
        review_busy = _review_busy(live, review_spawned)
        # GRPH-1392: CI is read only when this branch would spawn — one `gh pr view` per row,
        # not paid on a poll where `need` or a live review spawn decides nothing spawns.
        # GRPH-2564. Nor a row a live child of this run is already reviewing: the server's
        # hold can read as lapsed while that child is still on it, and a second reviewer then
        # takes the claim out from under the first, whose sign_off is refused.
        unheld_review = _unreviewed_rows(rows, live, reviewing_seen)
        # GRPH-3540. Kept whole: the rows a reviewer started below could claim, before the
        # PR, CI and ceiling holds narrow what a reviewer is STARTED for.
        nobody_reviewing = list(unheld_review)
        # GRPH-3527. Held back above; `_pr_opened` below has none of those checks.
        pr_held = [r for r in unheld_review if str(r.get("id")) in no_pr]
        unheld_review = [r for r in unheld_review if r not in pr_held]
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
        pr_waiting: list[dict] = list(pr_held)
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
            unheld_review = _return_unfinished_blocks(
                planner, unheld_review, repo, waits, agent_id)
        if unheld_review and need <= 0:
            unheld_review, unopened = _pr_opened(
                unheld_review, repo, base, ci_logged, planner=planner,
                agent_id=agent_id)
            pr_waiting += unopened
        for row in pr_waiting:
            wait_line = f"{row.get('id')}: review waits on its PR being opened"
            if wait_line not in waits:
                waits.append(wait_line)
            if wait_line not in wave.review_waits:
                wave.review_waits.append(wait_line)
        if unheld_review and need <= 0 and not review_busy:
            # GRPH-3573. A renumber that gave up leaves the row outside `held` and
            # `poll` so this loop can stall on it. The clash is still red — the push
            # never landed — and `_ci_attested` would bounce that red as a delivery
            # failure, drop the row from review, and the drain would exit idle.
            if turns.gave_up_this_pass:
                unheld_review = [r for r in unheld_review
                                 if str(r.get("id") or "") not in turns.gave_up_this_pass]
        if unheld_review and need <= 0 and not review_busy:
            unheld_review, ci_waiting, ci_blocked = _ci_attested(
                unheld_review, repo, ci_logged, planner=planner, agent_id=agent_id,
                base=base, observed=verification.checked if verification else None)
            if ci_blocked:
                rows = [r for r in rows if r not in ci_blocked]
                reviews = [str(r["id"]) for r in rows + ci_stuck]
        if verification is not None:
            # Only inspect this tick's cache. A miss costs no RPC and cannot
            # manufacture an owner. Never feed the replay back into the gate.
            try:
                roster = reads.get("fleet_status", {"project_id": verification.project,
                                                     "view": "roster"})
                verification.drains = (roster or {}).get("drains") or []
                verification.read_capacity(state)
                verification.delegated = delegated
                verification.withheld = withheld
                if drain is not None:
                    scopes = list(drain.scopes)
                    verification.spend = drain.spend.verdict()
                else:
                    scopes = [sched.Scope(line, "line")] if line else [sched.Scope(prd)] if prd else []
                replay = sched.cycle(planner, scopes, verification=verification)
                for decision in replay["verification"]:
                    observe.emit("verification_observation", **decision)
            except Exception as exc:  # noqa: BLE001 — observation must never delay P143
                observe.emit("verification_unread", capacity="unknown", detail=str(exc))
        # GRPH-1387: the gate's reason is kept so the wait below names it, read once per poll
        # and only when this branch would otherwise spawn.
        # GRPH-3540. A scope whose reviewers failed REVIEWER_FAILS times stops getting
        # reviewers; the other scopes' rows still do. Its rows stay unsigned and the exit
        # names them.
        def _row_scope(row) -> str:
            return _scope_of(drain.bind(row)) if drain is not None else ""
        if unheld_review:
            reviewable = _rows_still_reviewable(
                unheld_review, review_fails_by, _row_scope, REVIEWER_FAILS)
            if reviewable:
                unheld_review = reviewable
                review_fails = review_fails_by.get(_row_scope(reviewable[0]), 0)
            else:
                # Every scope with an unheld row has used its attempts: the old exit/wait.
                review_fails = REVIEWER_FAILS
        else:
            review_fails = 0
        review_gate = None
        if unheld_review and need <= 0 and not review_busy and live:
            review_gate = _room_refusal(wave, room, len(live))
        if build_waits and unheld_review and not review_busy and review_gate is None:
            # GRPH-3207. Below, a spent child cap or too many failed reviewers ends the run.
            # A build is still coming back, so here either one only keeps the reviewer out.
            review_gate = _no_reviewer_while_waiting(wave, limits, review_fails)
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
            _mints = _SeatRecorder(planner)
            seat, minted_one = _take_seat(
                pool, _mints, agent_id, wave_name, server, current_key(api_key),
                mint_left=mint_left, mint_deadline=mint_deadline, sleep=sleep,
                role="worker", prd=None if staff_all else review_prd, review_only=True,
                line=review_line,
            )
            seat = _review_keyed(seat, _mints.last, planner, unheld_review[0], wave_name)
            if minted_one:
                minted += 1
                mint_left -= 1
            # GRPH-2118. A dead review adapter falls back to another configured lane.
            review_lane = _live_lane(wave, (adapter, model), launch_factory, adapter=adapter,
                                     model=model, tiers=tiers, launch_for=launch_for,
                                     launch_factory=launch_factory,
                                     policy=policy, matrix=matrix)
            if review_lane is None:
                return _leave(outcome_mod.ADAPTER_DEAD, 1, review=reviews, waits=waits,
                              outside=outside)
            _fall_back(wave, (adapter, model), review_lane[1], "")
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
            waiting_ids = tuple(str(r.get("id")) for r in pr_waiting + turns.held if r.get("id"))
            if waiting_ids:
                seat = replace(seat, review_skip=waiting_ids)
            for row in unheld_review:
                spawned_for.setdefault(str(row["id"]), "review")
            failover(seat, "", "", review_factory, review_chosen)
            if len(children) > kids:
                review_spawned.append(children[-1])
                # Offered: the rows of its scope nobody is reviewing. A row another
                # reviewer holds is that reviewer's, and its outcome is not this one's.
                _start_reviewer_run(
                    reviewer_runs, children[-1], _row_scope(unheld_review[0]),
                    [r for r in nobody_reviewing
                     if _row_scope(r) == _row_scope(unheld_review[0])], children)
                if wanted > 0:
                    observe.emit("review_before_build", detail=_review_before_build(
                        wave, unheld_review, wanted))
            if len(wave.spawned) == before:
                _sc = _row_scope(unheld_review[0])
                review_fails_by[_sc] = review_fails_by.get(_sc, 0) + 1
            continue

        # GRPH-2994. An unheld review row this pass did not start a reviewer for is said, with
        # why. Before this, nothing named the row passed over, and the exit's
        # `review-unsigned` read as if a reviewer had tried.
        if unheld_review:
            passed_over_said = _say_review_passed_over(
                unheld_review, need=need, review_busy=review_busy, gate=review_gate,
                said=passed_over_said)

        if busy:
            if unheld_review and live:
                for wait_line in _review_waits_on_live(
                        wave, unheld_review, live, review_spawned=review_spawned,
                        gate=review_gate,
                        can_take=lambda c, r: id(c) not in reviewer_runs
                        or reviewer_runs[id(c)].scope == _row_scope(r)):
                    if wait_line not in waits:
                        waits.append(wait_line)
            empty = 0
            sleep(poll)
            continue

        if ci_waiting or pr_waiting or turns.poll:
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

        if build_waits:
            # GRPH-1332, GRPH-2637. The build comes back by itself, so this is not idle and
            # not an unsigned exit. It is offered again on the next pass.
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
        # that can go first. It stays ready, so `wanted` still counts it; the bench does not.
        bench_need = _need_past_refusals(planner, wanted, prd=prd, line=line,
                                         refused=wave.delegate_refused)
        if (_line_idle_for_bench(line=line, prd=prd, need=bench_need, live=live, rows=rows)
                and _bench_request_tick(planner, agent_id=agent_id, line_id=line or "",
                                        matrix=matrix, server=server,
                                        api_key=current_key(api_key),
                                        repo=repo)):
            empty = 0
            # Sleep even after a bench tick: a request the box hands back to this same agent
            # must not turn the drain into a hot loop of claim calls (GRPH-2090 bounce).
            sleep(poll)
            continue

        # GRPH-2579. The only open build work waits on a linked project's item.
        # Counting these polls toward idle is how that drain exited stuck, and
        # a restart would miss the first pass after the other project's merge.
        if cross_project_hold(wave):
            empty = 0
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


def _reviewed_by_live_child(live: list, seen: dict[str, set[str]]) -> set[str]:
    """Item ids a live child of this run holds, or has held, a review claim on (GRPH-2564).

    `review_items` is the roster's CURRENT reading, and a hold the server has let lapse
    drops out of it while the child is still reading the diff. So each child's rows are
    remembered for as long as it runs; a child that has exited forgets them, and its rows
    are offered again. `seen` is updated in place.
    """
    alive: dict[str, set[str]] = {}
    for child in live:
        aid = str(getattr(child, "agent_id", None) or "")
        if not aid or _exited(child):
            continue
        now = {str(i) for i in (getattr(child, "review_items", None) or []) if i}
        alive[aid] = seen.get(aid, set()) | now
    seen.clear()
    seen.update(alive)
    return set().union(*alive.values()) if alive else set()


def _unreviewed_rows(rows: list[dict], live: list, seen: dict[str, set[str]]) -> list[dict]:
    """Review rows nobody is reviewing: no live server hold, and no live child of this run
    on them (GRPH-2564). The rows a review spawn may be started for."""
    mine = _reviewed_by_live_child(live, seen)
    return [r for r in rows if not review_held(r)
            and str(r.get("id") or "") not in mine and str(r.get("key") or "") not in mine]


def _say_review_passed_over(rows: list[dict], *, need: int, review_busy: bool,
                            gate: str | None, said: tuple | None) -> tuple | None:
    """Emit `review_passed_over` for unheld review rows a pass started no reviewer for.

    Said once per change of (rows, reason), so a drain that polls fast does not repeat it:
    `said` is the key the last call returned, and the return is the key to pass next time.
    """
    ids = sorted({str(r.get("id") or r.get("key") or "") for r in rows} - {""})
    if not ids:
        return said
    if need > 0:
        why = (f"{need} build seat(s) still wanted this pass and its ready work was not read; "
               "the review branch runs only when no build can be started")
    elif review_busy:
        why = "a review child this run started has not claimed yet"
    elif gate:
        why = str(gate)
    else:
        why = "no reviewer was started"
    key = (tuple(ids), why)
    if said == key:
        return said
    for item in ids:
        observe.emit("review_passed_over", item=item,
                     detail=f"{item}: in review, unheld; no reviewer started: {why}")
    return key


def _no_reviewer_while_waiting(wave: Wave, limits: Limits, review_fails: int) -> str | None:
    """Why no reviewer starts on a pass that also waits for a build, or None (GRPH-3207)."""
    if review_fails >= REVIEWER_FAILS:
        return (f"{review_fails} reviewers exited holding nothing; the drain waits for the "
                "build it could not start yet")
    try:
        _cap_children(wave, limits)
    except CapError as exc:
        return str(exc)
    return None


#: How many unstarted items one `review_before_build` event names.
UNSTARTED_NAMED = 5


def _review_before_build(wave: Wave, rows: list[dict], wanted: int) -> str:
    """The `review_before_build` detail: the rows, and the ready items that could not start.

    GRPH-3207. The reasons are the cycle ledger's, which is kept without asking the server.
    """
    ids = ", ".join(str(r.get("id") or r.get("key") or "") for r in rows)
    ledger = ledger_mod.of(wave)
    left = ledger.left() if ledger is not None else []
    named = "; ".join(f"{row['item']}: {row['reason']}" for row in left[:UNSTARTED_NAMED])
    if len(left) > UNSTARTED_NAMED:
        named += f"; and {len(left) - UNSTARTED_NAMED} more"
    return (f"reviewer started for {ids}: {wanted} build seat(s) wanted, but no ready item "
            "could be started this pass" + (f" ({named})" if named else ""))


def _note_delegation(wave: Wave, flags: dict) -> None:
    """Put one `_delegate_next` pass's silent skips on the cycle's ledger (GRPH-2816).

    `outside_repo` and `touchpoints_missing` events are said once per change, and the lease's
    refusal once per change with no item, so a later cycle would have no event to go by.
    """
    ledger = ledger_mod.of(wave)
    if ledger is None:
        return
    known = sorted({i for ids in ledger.ready.values() for i in ids})
    ledger.note_unread(ledger_mod.DELEGATION, [
        {**row, "items": row.get("items") or known} for row in flags.get("unread") or ()])
    for item in flags.get("outside_repo") or ():
        ledger.note_skip(item, "held: none of its touchpoints is in this repository")
    for row in flags.get("touchpoints_missing") or ():
        ledger.note_skip(row["item"], "held: "
                         + outcome_mod.touchpoints_name_no_file(row.get("paths") or []))
    for item in flags.get("moved") or ():
        ledger.note_skip(item, "held: it changed on the server after this pass listed it")
    for item in flags.get("lease_refused") or ():
        ledger.note_skip(item, "held: this host was not granted its cluster's lease")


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


def _fresh_item(planner: Graphban, item: str) -> dict | None:
    """Read past the pass cache. A missing status or unreadable reply leaves the state unknown."""
    try:
        row = item_now(planner, item)
    except (NotPermitted, ToolFailed, ServerUnreachable, ProtocolError):
        return None
    if not isinstance(row, dict) or not row.get("status"):
        return None
    return row


def _stale_refusal_item(planner: Graphban, item: str) -> dict | None:
    """Return the item if it left the ready set. Unknown state keeps the refusal (GRPH-3323)."""
    row = _fresh_item(planner, item)
    if row is None:
        return None
    claimed = row.get("claimed_by") or row.get("review_claimed_by")
    if row["status"] in ("next", "backlog") and not claimed:
        return None
    return row


def _refusal_wait(planner: Graphban, item: str, details: dict, waits: list[str]) -> str:
    """Name a person wait that opened after the last listing, on the item or its blocker."""
    if details["status"] != "blocked" or item in waits:
        return ""
    tag = watcher_mod.person_wait(details)
    if not tag:
        # attach_to_claim stores the wait tag on a separate item and its id as the blocker.
        blocker = str(details.get("blocker") or "")
        if not _ITEM_KEY.fullmatch(blocker) or blocker == item or blocker in waits:
            return ""
        linked = _fresh_item(planner, blocker)
        if linked is None or linked["status"] != "blocked":
            return ""
        details = linked
        item = str(linked.get("id") or blocker)
        tag = watcher_mod.person_wait(linked)
    if not tag or item in waits:
        return ""
    return f"{item}: {tag} {details.get('blocker') or ''}".rstrip()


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
    # GRPH-3323. A refusal can outlive its item's ready state: the item merged, went to
    # review, was claimed, or parked on a person after the refusal was recorded. Re-read
    # each refused item and drop the refusals of those no longer ready to delegate, so a
    # pass with nothing left ready ends idle, not stalled. An unreadable item keeps its
    # refusal. The dropped refusals stay on the report as `past_refused`.
    past_refused: list[dict] = []
    if reason in ("idle", "idle-with-waits") and wave.delegate_refused:
        kept: list[dict] = []
        for row in wave.delegate_refused:
            item = str(row.get("item") or "")
            details = _stale_refusal_item(planner, item) if item else None
            if details is None:
                kept.append(row)
                continue
            past_refused.append(row)
            wait = _refusal_wait(planner, item, details, waits)
            if wait:
                if wait not in waits:
                    waits.append(wait)
                reason = "idle-with-waits"
        wave.delegate_refused = kept
        if wave.delegate_refused:
            reason = "stalled"
            exit_code = 1
    # GRPH-1962. With `--prd`, `idle` means every build item is done or parked on a
    # person. Two backlog items with stale blocker text exited `idle` every cycle for
    # hours; that exit is `stuck`, and it names each item and why.
    stuck: list[dict] | None = None
    read = None
    waiting_detail = ""
    if prd and not line and reason in ("idle", "idle-with-waits"):
        got = _prd_stuck(planner, prd, wave, list(waits))
        if got is not None:
            unfinished, items, holds = got
            read = (items, holds)
            if unfinished and cross_project_covers(wave, unfinished):
                # Every remaining build item is a linked-project wait. That is
                # waiting, not stuck and not idle (GRPH-2579).
                reason = "waiting"
                exit_code = 0
                waiting_detail = "; ".join(wave.cross_project_waits or [])
            elif unfinished and _model_hold_covers(wave, unfinished):
                # GRPH-2665. Every remaining build item is waiting on a model's reset.
                # That is waiting, not stuck: the adapter's other models already ran.
                reason = "waiting"
                exit_code = 0
                waiting_detail = "; ".join(
                    f"{item}: {wave.model_holds[item]}" for item in sorted(unfinished))
            elif unfinished:
                reason = outcome_mod.STUCK
                exit_code = 1
                stuck = [{"item": i, "reason": why} for i, why in sorted(unfinished.items())]
    # GRPH-2727. A --prd run whose only remaining build items are reach-refused is
    # finished for the watcher, not stalled: a planner's acknowledgement on the item or a
    # person moves them, and a retry never will. Exit 0 with the items named; the
    # `reach_refused` notice tells the watcher the next queued PRD may start, and an
    # ack_reach or a description edit clears it so this PRD is offered again.
    if prd and not line and reason == "stalled" and wave.delegate_refused:
        got = _prd_stuck(planner, prd, wave, list(waits))
        if got is not None:
            unfinished, items, holds = got
            read = (items, holds)
            if outcome_mod.only_reach_refused(unfinished, wave.delegate_refused):
                reason = outcome_mod.REACH_REFUSED_EXIT
                exit_code = 0
                stuck = [{"item": i, "reason": why} for i, why in sorted(unfinished.items())]
    if reason in ("idle", "idle-with-waits") and wave.touchpoints_missing:
        # GRPH-2912. A ready item skipped because its touchpoints name no file in this
        # repo is never built until someone edits it. On a `--line` or whole-board drain
        # nothing above reads the items, so the pass ended `idle` and exit 0 over it: a
        # healthy idle for an item that will never move. `stuck`, naming each one.
        reason = outcome_mod.STUCK
        exit_code = 1
        stuck = [{"item": str(row.get("item") or ""),
                  "reason": outcome_mod.touchpoints_name_no_file(list(row.get("paths") or []))}
                 for row in wave.touchpoints_missing if row.get("item")]
    ledger = ledger_mod.of(wave)
    if ledger is not None and ledger.unread_rows() and (
            reason in ("idle", "idle-with-waits")
            or (stuck and {row["item"] for row in stuck} <= ledger.unread_items())):
        # GRPH-2816. A read the server never answered found nothing out. `idle` over it is
        # how a ready item waited for hours with the drain reporting itself healthy. `stuck`
        # stands when an item that WAS read is stuck too.
        reason = "server_unreachable"
        exit_code = 1
        stuck = None
        waiting_detail = ledger.unread_sentence()
    wave.reason = reason
    if review is None:
        try:
            inside, beyond = _split_by_prd(_review_rows(planner), prd, line)
            review = [str(r["id"]) for r in inside]
            outside = [str(r["id"]) for r in beyond]
        except (NotPermitted, ToolFailed, ServerUnreachable):
            review = []
    if getattr(wave, "push_denied", None):
        # GRPH-2640. `push_preflight` already posted the push notice. Posting the items'
        # outcome over it would flip the server's last notice every cycle, and the hook with it.
        pass
    elif reason == outcome_mod.ADAPTER_DEAD:
        # GRPH-2118. The dead adapter is the notice, on a `--line` drain too: an outcome
        # classified from the items alone read `review-unsigned` for three hours. Only when
        # no lane was left: a run that fell back to a live adapter reports its real outcome.
        notify_adapter_dead(planner, wave, None if line else prd, on_notice=on_notice)
    elif prd and not line:
        notify_outcome(planner, wave, reason, prd, on_notice=on_notice, read=read)
    report = Report(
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
        past_refused=past_refused,
        wave=wave,
    )
    if waiting_detail:
        report.detail = waiting_detail
    return report


def push_preflight(repo: Path, wave: Wave, planner: Graphban, *, prd: str | None,
                   on_notice: Callable[[dict], None] | None = None,
                   sleep: Callable[[float], None] | None = None,
                   ) -> "doctor_mod.PushProbe | None":
    """GRPH-2640. Ask origin whether this clone may create a branch. None when it may.

    Measured: a drain whose ssh identity was the repository's read-only deploy key logged
    15 `spawn_failed` lines in a day, one per pass per new-branch item, while items reusing a
    branch went on and the drain looked alive. On a refusal this logs ONE `push_denied`
    event naming the cause, marks the wave (`wave.push_denied`) and raises a `stalled`
    notice. The caller stops spawning builders; review and merge need no push from here.

    No remote is not a refusal: there is nothing to push to and nothing a probe can say.

    GRPH-3037. One "denied to deploy key" is not a read-only key: GitHub has given it for a
    key that may write. `probe_push` asks again within `worktree.DEPLOY_KEY_RETRY_DELAYS`
    (sleeping with `sleep`) and the `push_denied` detail says how many times it asked.
    """
    from . import doctor as doctor_mod

    remote = wt_mod.remote_for(repo)
    if not remote:
        return None
    probe = doctor_mod.probe_push(repo, remote, sleep=sleep)
    if probe.ok:
        return None
    wave.push_denied = {"cause": probe.cause, "detail": probe.detail, "remedy": probe.remedy,
                        "attempts": probe.attempts}
    asked = "once" if probe.attempts == 1 else f"{probe.attempts} times"
    reason = (f"push_denied ({probe.cause}): {probe.detail} (asked the remote {asked}); "
              f"this host spawns no builder until it can push. {probe.remedy}")
    observe.emit("push_denied", detail=reason)
    notify_push_denied(planner, prd, reason, on_notice=on_notice)
    return probe


def notify_push_denied(planner: Graphban, prd: str | None, reason: str, *,
                       on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """The `stalled` notice for a host that cannot push (GRPH-2640).

    Deduped the way `notify_adapter_dead` is: by the server when the run has a PRD, by the
    service's last recorded notice otherwise. A service restarts `until` every poll and a
    still-read-only key must not fire the operator's hook every cycle.
    """
    open_items = [{"item": "push", "reason": reason}]
    drain = service_drain(prd)
    if prd:
        try:
            got = planner.post_drain_notice(prd=prd, outcome=outcome_mod.STALLED,
                                            open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            # The person is still told through the hook and the service record below.
            observe.emit("drain_notice_failed", detail=str(exc))
        else:
            if not got.get("changed"):
                return None
    elif drain is not None:
        from . import service as service_mod

        last = service_mod.last_notice(drain["service"]) or {}
        if last.get("outcome") == outcome_mod.STALLED and last.get("open") == open_items:
            return None
    notice = {"prd": prd or None, "outcome": outcome_mod.STALLED, "open": open_items,
              "reason": reason, "sent_at": datetime.now(timezone.utc).isoformat()}
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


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


def emit(report: Report, out=None, *, now: Callable[[], datetime] | None = None) -> None:
    """Human lines, then one JSON object. Machines key on the JSON.

    GRPH-2546. The object carries `at`: when the pass ended, ISO-8601 UTC to the second.
    Without it a reader of the drain log (`graphban_release.py v1-ready`) could only date
    a pass by the log's last write, which never ages while the drain keeps writing. Stamped
    here, at the one place a summary is printed, so no exit path can leave it off.
    """
    import sys
    out = sys.stdout if out is None else out
    if report.wave is not None:
        from .cli import report as wave_report
        wave_report(report.wave, out=out)
    ended = (now or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    payload = {**report.as_json(), "at": ended.isoformat(timespec="seconds")}
    print(json.dumps(payload), file=out)
