"""Delegation and spawn for `gbfleet until` (split from `until.py`, GRPH-2455).

The plan and its clusters, dependency holds, choosing the next item and its record, minting a
seat and spawning the child, room, caps and spend gates, and the children the loop counts.
"""

from __future__ import annotations

import os
import re
import subprocess
import fnmatch
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from . import deps
from . import cycle_ledger as ledger_mod
from . import drain_outcome as outcome_mod
from . import observe
from . import watchdog as watchdog_mod
from .client import (Graphban, Moved, NotPermitted, ObservationRefused, ServerUnreachable,
                     TickReads, ToolFailed)
from . import block as block_mod
from . import seat as seat_mod
from . import worktree as wt_mod
from .seat import Seat
from .tiers import LaneTiers, TierTable, choose_tier
from . import matrix as matrix_mod
from .spawn import Child, build_holdings
from . import heartbeat as heartbeat_mod
from .heartbeat import lapsed_under_live
from . import spend as spend_mod
from . import touchpoints as tp_mod
from . import warm as warm_mod
from .spawn import LaunchFailed, VendorLimit
from .adapters import AdapterError
from .headroom import Headroom
from . import scheduler as sched
from .supervisor import (
    _clear_blocker, _declared_into, LaunchFactory, Limits, Merger, ResumeBlocked, Wave, _start, item_status,
    note_requeued_offline, saved_host_id,
)
from .until_record import (
    ConfigError, DrainView, _CONFIG_CODES, _Repeats, _dependencies_not_done, _held_on_server,
    read_drain, resolve_line, service_drain,
)

#: GRPH-1401 bounce. Seconds a registered child that has never held anything still
#: counts as busy. Registration is not a claim: a reviewer spends several LLM turns on
#: search_items and claim_review before the roster shows its claim, and `empty_ticks`
#: polls of one second would stop it first. A constant, not a setting. A child empty
#: for longer than this (the GRPH-P72 drain: tens of minutes) is not busy.
CLAIM_WINDOW = 300.0


def _item_brief(client, item_id: str | None) -> dict | None:
    """Capabilities, spend and mix counts for this item, when the planner can read it.

    Failures are silence: resolving without capabilities is the pre-S2 path, not a crash.
    Mix MUST come from this per-spawn read, not from fleet_status at launch: that payload
    is frozen for the process and a 20-child wave would keep picking the same under-target
    harness.
    """
    if not item_id or client is None:
        return None
    # A read WITH the brief is never answered from the cross-tick cache (GRPH-2795,
    # `ItemCache.holds`): the item's `version` does not cover the mix this read is for.
    try:
        details = client.call("get_item_details", id=item_id, include_brief=True)
    except Exception:  # noqa: BLE001
        return None
    brief = details.get("brief") if isinstance(details, dict) else None
    return brief if isinstance(brief, dict) else None


def session_to_resume(client, item_id: str | None, adapter: str) -> str | None:
    """The exact adapter session a rework of `item_id` resumes, or None to start fresh.

    GRPH-2449 (P125 Warm rework part 4). Read from the item's attempt record in the ledger
    — the brief's `session` — on every call, never cached in this process, so a drain
    restarted between the bounce and the resume finds the same session. None when the
    item's latest attempt reported no session (every item in flight when this shipped, an
    adapter that keeps none), when that session belongs to another adapter, or when the
    ledger cannot be read: a resume on a guess would write to somebody else's session.

    Call it BEFORE the rework's own launch post. The server reads the item's latest attempt
    record only, and a launch post opens a new one with no session yet — so asked afterwards,
    the answer is None and the rework starts fresh (the safe misread, never the wrong session).
    """
    brief = _item_brief(client, item_id)
    session = brief.get("session") if isinstance(brief, dict) else None
    # One rule for "may this adapter resume that session", shared with the spawn (GRPH-2447).
    return warm_mod.session_id_for(session, adapter)


def _skip_exhausted(wave: Wave, check):
    """Wrap an `installed` checker so adapters the wave stopped walking resolve to nothing."""
    def wrapped(row):
        if row.harness in wave.vendor_out:
            return False, f"exhausted: {wave.vendor_out[row.harness]}"[:160]
        if wave.adapters.is_dead(row.harness):
            return False, f"dead: {wave.adapters.dead[row.harness]}"[:160]
        return check(row)
    return wrapped


def _lane_spent(wave: Wave, name: str) -> bool:
    """Dead this run, or its vendor account is out of quota (GRPH-3357)."""
    return wave.adapters.is_dead(name) or name in wave.vendor_out


def _policy_allows(policy: matrix_mod.Policy | None, harness: str, model: str = "",
                   matrix: matrix_mod.Matrix | None = None) -> bool:
    """Under `local_only`, a fallback needs a local row for this exact harness and model."""
    if policy is None:
        return True
    if policy.allowed_harnesses and harness not in policy.allowed_harnesses:
        return False
    if not policy.local_only:
        return True
    return matrix is not None and any(
        row.local and row.harness == harness and row.model == model for row in matrix.rows
    )


def _configured_adapters(adapter: str, tiers: TierTable | None) -> list[str]:
    """The adapters the operator named for this drain: `--tier` lanes, then `--adapter`."""
    lanes = sorted(tiers.lanes.items()) if tiers is not None else []
    return list(dict.fromkeys(a for a in [*(lane.adapter for _n, lane in lanes), adapter] if a))


def _live_lane(wave: Wave, chosen: tuple[str, str], factory, *, adapter: str,
               tiers: TierTable | None, launch_for, launch_factory, model: str = "",
               policy=None, matrix=None):
    """`(factory, chosen)` on a lane this run can still use (GRPH-2118, GRPH-3357).

    `chosen` itself when its adapter is neither dead nor out of quota. Otherwise the first
    other configured lane that is neither: the `--tier` lanes in name order, then the run's
    own `--adapter`. A build child and a review child fall back the same way — the other
    tier's adapter is still an adapter the operator configured for this drain, and a worker
    seat builds and reviews alike. A fallback the project's policy forbids is skipped, the
    same way a spent or dead lane is: the operator's pin does not outrank `allowed_harnesses`
    or `local_only`.

    With no usable lane, a lane that is out of quota but not dead is returned, so the spawn
    ends `capacity` with the vendor's words. None only when every remaining lane is dead
    or forbidden.
    """
    if not _lane_spent(wave, chosen[0]):
        return factory, chosen
    others = []
    if tiers is not None and launch_for is not None:
        others = [(lane.adapter, lane) for _name, lane in sorted(tiers.lanes.items())
                  if lane.adapter]
    if adapter:
        others.append((adapter, None))

    def _built(name, lane):
        if lane is None:
            return launch_factory, (name, model)
        return (launch_for(lane.adapter, lane.model, **lane.launch_kwargs()),
                (lane.adapter, lane.model, lane.effort))

    def _ok(name, lane) -> bool:
        picked_model = model if lane is None else lane.model
        return _policy_allows(policy, name, picked_model, matrix)

    for name, lane in others:
        if not _lane_spent(wave, name) and _ok(name, lane):
            return _built(name, lane)
    if not wave.adapters.is_dead(chosen[0]):
        return factory, chosen
    for name, lane in others:
        if not wave.adapters.is_dead(name) and _ok(name, lane):
            return _built(name, lane)
    return None


def _effort_of(chosen: tuple) -> str:
    """The effort a `chosen` cell runs at: `(adapter, model, effort)`, or "" for a 2-tuple
    (GRPH-2338). A cell's effort rides with it so the launch and the attempt record agree."""
    return chosen[2] if len(chosen) > 2 else ""


def _lane_name(chosen: tuple) -> str:
    model = chosen[1] if len(chosen) > 1 else ""
    return f"{chosen[0]}:{model}" if model else str(chosen[0])


def _note_failover(chosen: tuple, picked: tuple, item: str, why: str = "") -> None:
    """A `failover` line naming the vendor and model left and taken (GRPH-3357)."""
    left, taken = _lane_name(chosen), _lane_name(picked)
    observe.emit("failover", item=item or "", left=left, taken=taken,
                 detail=f"{why or chosen[0] + ' exhausted'}; left {left}, "
                        f"continuing on {taken}")


def _fall_back(wave: Wave, chosen: tuple[str, str], picked: tuple[str, str], item: str) -> None:
    if picked[0] == chosen[0]:
        return
    if wave.adapters.is_dead(chosen[0]):
        observe.emit("adapter_fallback", item=item or "", detail=(
            f"{chosen[0]} is dead this run ({wave.adapters.dead.get(chosen[0], '')}); "
            f"spawning on {picked[0]}"))
    else:
        _note_failover(chosen, picked, item)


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


def notify_model_limited(planner: Graphban, wave: Wave, prd: str | None, hold, *,
                         item: str = "",
                         on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """Report a model's usage limit once when the caller stores the hold (GRPH-2665).

    The server and hook both receive `waiting` so the run stays open while other tiers
    keep spawning. The open row names the ticket, or `adapter` when the spawn had none
    (GRPH-3536).
    """
    from .drain_outcome import hold_sentence

    sentence = hold_sentence(hold)
    open_items = [{"item": item or "adapter", "reason": sentence}]
    notice = {
        "prd": prd or None,
        "outcome": "waiting",
        "open": open_items,
        "reason": sentence,
        "model": hold.display,
        "adapter": hold.adapter,
        "reset": hold.reset_text if hold.reset_at is not None else "",
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }
    if prd:
        try:
            planner.post_drain_notice(
                prd=prd, outcome=notice["outcome"], open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            observe.emit("drain_notice_failed", detail=str(exc))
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


def _capacity_detail(wave: Wave, last: str, configured: list[str] | None = None) -> str:
    """Why a wave ends `capacity`: each spent account or lane in the vendor's own words,
    and any configured lane this run did not try."""
    said = {name: str(row.get("said") or "") for name, row in wave.exhausted.items()}
    tried = {str(row.get("adapter") or "") for row in wave.exhausted.values()}
    for name, words in wave.vendor_out.items():
        if name not in tried:
            said[name] = words
    for name, words in wave.adapters.dead.items():
        said.setdefault(name, f"dead: {words}")
    names = "; ".join(f"{n}: {said[n]}" for n in sorted(said)) or "none recorded"
    untried = [a for a in configured or []
               if a not in tried and not _lane_spent(wave, a)]
    left = f" Configured but not tried: {', '.join(untried)}." if untried else ""
    return f"no entitlement with headroom is left (exhausted: {names}).{left} {last}"


def _report_capacity_utilization(planner: Graphban, wave: Wave, wave_name: str) -> None:
    """Best-effort planner report when a wave ends on `capacity` (GRPH-1480).

    `wave_name` is this drain's wave. A PRD-limited key is refused a report that
    names none, and the counts are then lost (GRPH-3535).
    """
    if wave.ledger_off:
        return
    agent_id = getattr(wave, "planner_agent_id", None)
    if not agent_id:
        return
    deferred = list(getattr(wave, "deferred_to_reset", None) or [])
    try:
        planner.call("report_utilization", kind="wave_ended_capacity", count=1,
                     agent_id=agent_id, wave=wave_name)
        if deferred:
            planner.call("report_utilization", kind="item_deferred_reset",
                         count=len(deferred), agent_id=agent_id, wave=wave_name)
    except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
        observe.emit("utilization_off", detail=str(exc))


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


def batch_trunk(repo: Path, base: str) -> str:
    """The ref a batch's branches are cut from and merged with: `--base`, else the remote's
    default branch, else "" (a repository with no remote, cut from the worktree's base)."""
    if base:
        return base
    try:
        remote = wt_mod.remote_for(repo)
        return wt_mod.default_ref(repo, remote) if remote else ""
    except (OSError, subprocess.SubprocessError, wt_mod.GitError):
        return ""


def batch_factory(inner, seat: Seat, repo: Path, base: str = "", *,
                  post: Callable[..., object] | None = None,
                  subagents: int | None = None, cut: list | None = None):
    """`inner`, cutting a branch per batch item before the launch is built (GRPH-2453).

    `inner` is returned untouched for a seat that is not a batch. For a batch seat, the
    moment its worktree exists and before its child starts:

    - every item after the first gets a branch of its own, cut from the trunk
      (`worktree.cut_batch_branches`). The first item keeps the worktree's branch.
    - the instruction file is written again with those branches and the trunk named, so the
      child registers each item's seat with that item's branch and switches to it to build.
    - `post` (the drain's `post_observation`) records `cut_from` on each item whose branch
      was cut here, the fact `_start` records for the first item: `sign_off` compares a
      reviewed commit against it. A refused post is said and stops nothing.

    The same shape as `warm.factory`, and outside it: the file is rewritten BEFORE `inner`
    runs, so a warm resume that quotes the instruction quotes this one. `cut`, when given,
    receives the `worktree.BatchBranch` rows, for the caller and for a test.
    """
    batch = seat_mod.batch_of(seat)
    if not batch:
        return inner

    def wrapped(seat_, tree, instruction_file, debug_file=None):
        if seat_mod.batch_of(seat_) != batch:
            return inner(seat_, tree, instruction_file, debug_file)
        trunk = batch_trunk(repo, base)
        rows = wt_mod.cut_batch_branches(repo, tree.branch, trunk or tree.base,
                                         [i for i, _ in batch])
        if cut is not None:
            cut.extend(rows)
        for row in rows[1:]:
            if row.reason:
                observe.emit("batch_branch_uncut", item=row.item, branch=row.branch,
                             detail=f"{row.item}: no branch cut for it ({row.reason}); "
                                    "its worker is told to cut it")
                continue
            observe.emit("batch_branch", item=row.item, branch=row.branch, commit=row.base,
                         detail=f"{row.item}: built on {row.branch}, "
                                + (f"cut from {trunk or 'the base'} at {row.base[:12]}"
                                   if row.cut else "which was already there and is kept"))
            if not (row.cut and post is not None and row.base):
                continue
            try:
                post(item_id=row.item, kind="cut_from", branch=row.branch, base=row.base)
            except Exception as exc:  # noqa: BLE001 — a lost receipt stops no child
                observe.emit("batch_branch_unrecorded", item=row.item, branch=row.branch,
                             detail=f"{row.item}: base not recorded: {exc}")
        text = seat_mod.instruction_for(
            seat_, tree.path, tree.branch,
            behind_ref=str(getattr(tree, "behind_ref", "") or ""),
            conflicts=list(getattr(tree, "behind_conflicts", None) or []),
            subagents=subagents,
            batch_branches={row.item: row.branch for row in rows}, trunk=trunk)
        with open(instruction_file, "w", encoding="utf-8") as handle:
            # Rewritten in place: the file keeps the owner-only mode `_instruction_file` set.
            handle.write(text)
        return inner(seat_, tree, instruction_file, debug_file)

    for name in ("binary_version",):
        if hasattr(inner, name):
            setattr(wrapped, name, getattr(inner, name))
    return wrapped


def release_own_branch(occupied: set[str], children: list, item: str | None,
                       rows: dict | None) -> str:
    """Take a seat item's own recorded branch out of `occupied` when no running child is on
    it, and return that branch ("" when nothing was freed) (GRPH-2563).

    `occupied` gains every child's branch at each spawn and is never emptied for the rest
    of the run, while `children` drops a child once it exits. So the branch a child built an
    item on stayed "taken" after that child finished. When the item came back for a rework
    later in the same run (signed off at A, the head moved to B, sent back), `_start` read
    its branch as taken, skipped the resume and cut a fresh `gb/<wave>-N` with no PR. The
    rework child registered that branch on the item, and every reviewer was refused it as
    publish-pending until a planner pointed the item back at the PR branch.

    The item's own branch is the one its PR follows, so a rework continues on it. A child
    still running on it keeps it taken, and `_start` then refuses to start the rework on any
    other branch (`ResumeBlocked`).
    """
    if not item:
        return ""
    row = (rows or {}).get(item)
    branch = str(row.get("branch") or "").strip() if isinstance(row, dict) else ""
    if not branch or branch not in occupied:
        return ""
    if any(getattr(c, "branch", None) == branch and getattr(c, "running", False)
           for c in children or []):
        return ""
    occupied.discard(branch)
    observe.emit("own_branch_released", item=item, branch=branch,
                 detail=f"{item}: {branch} is this item's own branch and no running child "
                        "is on it; its rework continues there")
    return branch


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
    rework: "warm_mod.Rework | None" = None,
    host: str | None = None,
) -> None:
    before = len(wave.spawned)
    had = len(children)
    blocked_before = len(wave.resume_blocked)
    wave.slots_exhausted = {}
    # GRPH-2447 (P125 Warm rework). A bounced item's child resumes the builder's own adapter
    # session when it can; `rework` is what the ledger held before this spawn's launch post.
    warm = warm_mod.Applied()
    if rework is not None and rework.item == seat.item:
        launch_factory = warm_mod.factory(launch_factory, rework, post=planner.post_attempt,
                                          applied=warm, host=host)
    # GRPH-2453 (P125 Batched hotspots). A batch seat's items each get a branch of their own,
    # cut from the trunk when the worktree exists. Outside the warm wrapper, so a resume turn
    # that quotes the instruction quotes the one that names those branches.
    launch_factory = batch_factory(launch_factory, seat, repo, base,
                                   post=getattr(planner, "post_observation", None),
                                   subagents=limits.subagents)
    mark = (len(wave.failures), len(wave.unredeemed), wave.unused_seats,
            dict(wave.adapters.streak), dict(wave.adapters.dead),
            dict(wave.adapters.model_streak), dict(wave.adapters.limited))

    def start() -> None:
        # No `room=` on purpose (GRPH-842). `_start`'s own gate is for `up`, which decides
        # how many seats to run in one go; this loop asks `_no_room` BEFORE minting, because
        # a seat minted into a full machine is a consumed enrolment nothing registers on.
        # Passing one here would gate the same spawn twice and count the refusal as a
        # reviewer failure.
        rows = item_status(planner)
        if rework is not None and rework.item == seat.item:
            # GRPH-2959. A failed board read, or a branch an unproductive child registered,
            # used to cut a sent-back item from the base with its work sitting in the clone.
            rows = warm_mod.seat_rows(repo, base, rows, rework)
        rows = _declared_into(wave, rows)
        # GRPH-2563. The item's own branch, left in `occupied` by a child that has exited,
        # is the branch its PR is on: free it so `_start` resumes it.
        release_own_branch(occupied, children, seat.item, rows)
        _start(
            wave, [seat], launch_factory, repo, workspace, wave_name, supervisor,
            limits, debug=debug, occupied=occupied, items=rows,
            into=children, persist=persist, base=base, ledger=ledger,
            host=saved_host_id() if host is None else host,
        )

    start()
    if (warm.resumed and len(wave.spawned) == before
            and len(wave.resume_blocked) == blocked_before
            and len(wave.failures) > mark[0]):
        # The resume started nothing: the child exited, or was stopped at its window,
        # without registering. GRPH-2450 (part 9): that is one of two things and never a
        # third. The adapter's own module says whether what the child printed is its exact
        # "context full" signature; every other failure, an unknown or changed error
        # included, is "session gone". Both mean a fresh child on the SAME seat, which was
        # never redeemed. The failed launch is not counted against the adapter: a session
        # it no longer holds, or one that is full, is not a broken adapter.
        said = wave.failures[-1]
        outcome, why = warm_mod.resume_failed(warm.adapter, warm.resumed, said)
        observe.emit("warm_resume_failed", item=seat.item or "", adapter=warm.adapter,
                     session=warm.resumed, outcome=outcome,
                     detail=f"{seat.item}: the resume of {warm.adapter} session "
                            f"{warm.resumed} started no child ({said.splitlines()[0][:200]}); "
                            f"read as {outcome.replace('_', ' ')}, starting a fresh child "
                            "with the notes")
        del wave.failures[mark[0]:]
        del wave.unredeemed[mark[1]:]
        wave.unused_seats = mark[2]
        wave.adapters.streak = dict(mark[3])
        wave.adapters.dead = dict(mark[4])
        wave.adapters.model_streak = dict(mark[5])
        wave.adapters.limited = dict(mark[6])
        warm.force_fresh = why
        warm.resumed = ""
        start()
    if warm.resumed and len(children) > had:
        # GRPH-2454. Which session this child is running in, for `_session_holder`.
        children[-1].resumed_session = warm.resumed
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
            str(last.get("reason") or ""),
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

_contention = _Repeats()
#: The same, for clusters spawned into ALONGSIDE another drain's soft lease (GRPH-1389).
_sharing = _Repeats()

# ---- GRPH-2612: how long a reservation held an item back ------------------------------------
#
# Contention logs who holds a cluster. They do not say how long an item waited, or which
# path it waited on. Only this drain knows it looked and did not seat, so the record lives
# here. A review occupation (`reserved == "review"`) and a host lease with no reserved path
# are not reservations. The path is stored whole: a file with any unplaceable change stays
# one file, and splitting on `:` or `#` would turn that fallback into a symbol nobody reserved.

_CLOSED_CAP = 100
_SUMMARY_ITEMS = 100
_SUMMARY_PATHS = 40
_REVIEW_RESERVED = "review"


def _unmeasured_waits() -> dict:
    """Nobody has looked. Not the same answer as "looked, and nothing waited"."""
    return {"measured": False, "total_seconds": None, "items": [], "paths": []}


def _wait_seconds(value: float) -> float:
    return round(max(0.0, float(value)), 3)


def _clean_holds(holds) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for hold in holds or []:
        if not isinstance(hold, dict):
            continue
        reserved = hold.get("reserved")
        if not isinstance(reserved, str):
            continue
        reserved = reserved.strip()
        if not reserved or reserved == _REVIEW_RESERVED:
            continue
        holder = str(hold.get("holder") or hold.get("by") or "").strip() or "another agent"
        key = (holder, reserved)
        if key in seen:
            continue
        seen.add(key)
        out.append({"holder": holder, "reserved": reserved})
    return out


def _reservation_holds(cluster: dict) -> list[dict]:
    """File reservations on a held cluster. Empty when the hold is a review or a host lease."""
    if not cluster.get("held_by"):
        return []
    return _clean_holds(cluster.get("held_because"))


def _wait_item_row(item: str, seconds: float, holds: list[dict], *, seated: bool) -> dict:
    holders = sorted({h["holder"] for h in holds if h.get("holder")})
    reserved = sorted({h["reserved"] for h in holds if h.get("reserved")})
    return {
        "item": item,
        "seconds": _wait_seconds(seconds),
        "holder": ", ".join(holders),
        "reserved": ", ".join(reserved),
        "seated": seated,
    }


class ReservationWaits:
    """Open reservation waits, and the episodes this drain has already seated.

    Time starts when the item is first seen blocked and ends when THIS drain's delegate
    succeeds, not when the reservation clears. An item that leaves the divvy without being
    seated is dropped with no credit. `measured` becomes true on the first look, including
    a look that found nothing: an unread recorder is "not measured", and a measured empty
    summary is "nothing waited".
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.path: Path | None = None
        self.clock = time.time
        self.measured = False
        self.open: dict[str, dict] = {}
        self.closed: list[dict] = []
        self.paths: dict[str, dict] = {}

    def bind(self, path) -> None:
        """Read an existing record, or start clean when the file is not there yet.

        A missing file must not keep the previous run's waits in memory: tests and a fresh
        `until` share this process-global recorder.
        """
        self.path = Path(path) if path else None
        if self.path is not None and self.path.is_file():
            self._load()
            return
        self.measured = False
        self.open = {}
        self.closed = []
        self.paths = {}

    def observe(self, clusters, now: float | None = None) -> None:
        moment = self.clock() if now is None else now
        was = self.measured
        self.measured = True
        seen: set[str] = set()
        changed = False
        for cluster in clusters or []:
            if not isinstance(cluster, dict):
                continue
            items = [i for i in (cluster.get("items") or []) if isinstance(i, str) and i]
            seen.update(items)
            holds = _reservation_holds(cluster)
            if not holds:
                continue
            for item in items:
                row = self.open.get(item)
                if row is None:
                    self.open[item] = {"since": float(moment), "holds": [dict(h) for h in holds]}
                    changed = True
                    continue
                have = {(h["holder"], h["reserved"]) for h in row["holds"]}
                for hold in holds:
                    key = (hold["holder"], hold["reserved"])
                    if key not in have:
                        row["holds"].append(dict(hold))
                        have.add(key)
                        changed = True
        for item in list(self.open):
            if item not in seen:
                self.open.pop(item, None)
                changed = True
        if changed or not was:
            self._save()

    def seated(self, items, now: float | None = None) -> None:
        """Close open waits for items this drain just delegated. Unknown items are a no-op."""
        moment = self.clock() if now is None else now
        changed = False
        for item in items or []:
            if not isinstance(item, str) or not item:
                continue
            row = self.open.pop(item, None)
            if row is None:
                continue
            changed = True
            seconds = _wait_seconds(float(moment) - float(row["since"]))
            holds = [dict(h) for h in row["holds"]]
            self.closed.append({"item": item, "seconds": seconds, "holds": holds, "seated": True})
            for hold in holds:
                bucket = self.paths.setdefault(hold["reserved"], {"waits": 0, "seconds": 0.0})
                bucket["waits"] += 1
                bucket["seconds"] = _wait_seconds(bucket["seconds"] + seconds)
        while len(self.closed) > _CLOSED_CAP:
            self._forget_oldest()
            changed = True
        if changed:
            self._save()

    def summary(self, now: float | None = None) -> dict:
        if not self.measured and not self.open and not self.closed:
            return _unmeasured_waits()
        moment = self.clock() if now is None else now
        items: list[dict] = []
        for episode in self.closed:
            holds = _clean_holds(episode.get("holds"))
            if not holds or not isinstance(episode.get("item"), str):
                continue
            items.append(_wait_item_row(
                episode["item"], float(episode.get("seconds") or 0), holds, seated=True))
        live_paths: dict[str, dict] = {}
        for item, row in self.open.items():
            holds = _clean_holds(row.get("holds"))
            if not holds:
                continue
            seconds = _wait_seconds(float(moment) - float(row["since"]))
            items.append(_wait_item_row(item, seconds, holds, seated=False))
            for hold in holds:
                bucket = live_paths.setdefault(hold["reserved"], {"waits": 0, "seconds": 0.0})
                bucket["waits"] += 1
                bucket["seconds"] = _wait_seconds(bucket["seconds"] + seconds)
        items.sort(key=lambda r: (r["seated"], -r["seconds"], r["item"]))
        total = _wait_seconds(sum(r["seconds"] for r in items))
        paths = []
        for path in set(self.paths) | set(live_paths):
            closed = self.paths.get(path) or {"waits": 0, "seconds": 0.0}
            live = live_paths.get(path) or {"waits": 0, "seconds": 0.0}
            paths.append({
                "path": path,
                "waits": int(closed["waits"]) + int(live["waits"]),
                "seconds": _wait_seconds(float(closed["seconds"]) + float(live["seconds"])),
            })
        paths.sort(key=lambda r: (-r["waits"], -r["seconds"], r["path"]))
        return {
            "measured": True,
            "total_seconds": total,
            "items": items[:_SUMMARY_ITEMS],
            "paths": paths[:_SUMMARY_PATHS],
        }

    def _forget_oldest(self) -> None:
        dropped = self.closed.pop(0)
        seconds = float(dropped.get("seconds") or 0)
        for hold in _clean_holds(dropped.get("holds")):
            bucket = self.paths.get(hold["reserved"])
            if not bucket:
                continue
            bucket["waits"] -= 1
            bucket["seconds"] = _wait_seconds(bucket["seconds"] - seconds)
            if bucket["waits"] <= 0:
                self.paths.pop(hold["reserved"], None)

    def _save(self) -> None:
        if self.path is None:
            return
        body = {
            "measured": self.measured,
            "open": self.open,
            "closed": self.closed[-_CLOSED_CAP:],
            "paths": self.paths,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(body), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            observe.emit("reservation_waits_unrecorded",
                         detail=f"reservation waits not recorded ({exc})")

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError) as exc:
            observe.emit("reservation_waits_unrecorded",
                         detail=f"reservation waits not read ({exc})")
            self.measured = False
            self.open = {}
            self.closed = []
            self.paths = {}
            return
        if not isinstance(raw, dict):
            self.measured = False
            self.open = {}
            self.closed = []
            self.paths = {}
            return
        self.measured = raw.get("measured") is True
        self.open = {}
        opened = raw.get("open")
        if isinstance(opened, dict):
            for item, row in opened.items():
                if not isinstance(item, str) or not isinstance(row, dict):
                    continue
                since = row.get("since")
                if isinstance(since, bool) or not isinstance(since, (int, float)):
                    continue
                holds = _clean_holds(row.get("holds"))
                if holds:
                    self.open[item] = {"since": float(since), "holds": holds}
        self.closed = []
        for row in (raw.get("closed") or [])[-_CLOSED_CAP:]:
            if isinstance(row, dict) and isinstance(row.get("item"), str):
                holds = _clean_holds(row.get("holds"))
                seconds = row.get("seconds")
                if not holds or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
                    continue
                self.closed.append({
                    "item": row["item"], "seconds": _wait_seconds(seconds),
                    "holds": holds, "seated": True,
                })
        self.paths = {}
        stored = raw.get("paths")
        if isinstance(stored, dict):
            for path, bucket in stored.items():
                if not isinstance(path, str) or not isinstance(bucket, dict):
                    continue
                waits = bucket.get("waits")
                seconds = bucket.get("seconds")
                if isinstance(waits, bool) or not isinstance(waits, int) or waits < 0:
                    continue
                if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
                    continue
                self.paths[path] = {"waits": waits, "seconds": _wait_seconds(seconds)}


_reservation_waits = ReservationWaits()


def reservation_summary(now: float | None = None) -> dict:
    """The recorder's summary. Imported lazily by `Report.as_json` so the print cannot omit it."""
    return _reservation_waits.summary(now)


def _seated_ids(seed: str, bound_out: dict | None) -> list[str]:
    """The seed, plus batch mates when this delegate handed them to the same worker."""
    batch = bound_out.get("batch") if isinstance(bound_out, dict) else None
    if not batch:
        return [seed]
    ids: list[str] = []
    for row in batch:
        item = row[0] if isinstance(row, (tuple, list)) and row else row
        if isinstance(item, str) and item and item not in ids:
            ids.append(item)
    if seed not in ids:
        ids.insert(0, seed)
    return ids or [seed]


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


def _nobody_waits(cluster: dict) -> bool:
    """A review cluster that keeps no sibling out (GRPH-2841).

    The server lists the siblings each review hold strips in `held`. All empty means the
    cluster is only the review items themselves, which are not build work: nothing is waiting,
    so it is not contention. A row without `held` (an older server) is unknown, not empty."""
    if set(cluster.get("held_by") or []) != {"review"}:
        return False
    rows = [h for h in cluster.get("held_because") or []
            if isinstance(h, dict) and h.get("reserved") == "review"]
    return bool(rows) and all(h.get("held") == [] for h in rows)


def _holders_key(blocked: list[dict]) -> str:
    """What makes a contention report NEW: who holds it and how much. Deliberately excludes
    the countdown, which changes every second and would defeat the deduplication."""
    holders = sorted({h for c in blocked for h in (c.get("held_by") or [])})
    return f"{len(blocked)}:{','.join(holders)}"


def _waiting(blocked: list[dict], *, repeat: int = 0) -> str:
    """What a person needs to decide whether to wait: who holds it, and for how long."""
    holders = {h for c in blocked for h in (c.get("held_by") or [])}
    if sched.OWN_SEAT in holders:
        # GRPH-3798. `drain-seat` is the drain itself; the seat holding the file is named
        # on the hold row, so the log says the actual agent, not an alias.
        seats = {str(h.get("by")) for c in blocked
                 if sched.OWN_SEAT in (c.get("held_by") or [])
                 for h in c.get("held_because") or []
                 if isinstance(h, dict) and h.get("by")}
        if seats:
            holders = (holders - {sched.OWN_SEAT}) | seats
    holders = sorted(holders)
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
            + (". No other item waits on it" if blocked and all(map(_nobody_waits, blocked))
               else ". Not spawning into work that cannot be claimed"))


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

    GRPH-2818, GRPH-2841: an overlap the server marks `review` is an item in review. It is
    said the same way, naming the item and its live reviewer, or that it has none, rather
    than as a lease.
    """
    shared = [c for c in free if c.get("soft_overlap")]
    rows = [o for c in shared for o in c["soft_overlap"] if isinstance(o, dict)]
    leases = sorted({str(o.get("by")) for o in rows if not o.get("review")})
    reviews = sorted({str(o.get("by")) for o in rows
                      if o.get("review") and not o.get("live_holder")})
    reviewed = sorted({f"{o.get('by')} by {o['live_holder']}" for o in rows
                       if o.get("review") and o.get("live_holder")})
    pairs = [f"{o.get('reserved')} vs {o.get('area')}" for o in rows][:3]
    whom = []
    if leases:
        whom.append(f"soft leases held by {', '.join(leases)}")
    if reviews:
        whom.append(f"items in review with no live reviewer ({', '.join(reviews)})")
    if reviewed:
        whom.append(f"items in review with a live reviewer ({', '.join(reviewed)})")
    whom_said = " and ".join(whom) or "soft leases held by another agent"
    return (f"{len(shared)} cluster(s) overlap {whom_said} ({', '.join(pairs)}). Spawning anyway: "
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
            holds = list(h.get("holds") or [])
            # No files is two answers: the item holds none, or it declared none. The server's
            # `rule` says which (GRPH-2841).
            out.append(str(h["rule"]) if not holds and h.get("rule")
                       else _holds_sentence(str(h.get("by") or "?"), holds))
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
         acknowledge_reach: set[str] | None = None, *,
         host: str = "", wave: str = "wave") -> dict:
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
    outside_rows, no_file_rows = _scope_rows(planner, free, repo, base)
    # GRPH-2776. The names a cut in this clone would take, one per seat the plan
    # would hand out. Present only when the caller names the host: a plan with no
    # host still prints what it printed before. Two clones of one machine pass the
    # same host id and get disjoint names, because the clone id is part of each.
    branches = (wt_mod.planned_branches(repo, wave or "wave", host, len(would))
                if repo is not None and host else None)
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
        "outside_repo": outside_rows,
        # GRPH-2701: the same absence, except the top-level directory is one this repo has.
        # Not another repo. Empty means none, including when the tree could not be read.
        "touchpoints_missing": no_file_rows,
        "capped_by_max_workers": len(free) > max_workers,
        # GRPH-1311. Absent when the flag was not passed, so a dry run without it
        # prints the same plan it printed before. Present, it is the operator's list
        # — including a name no cluster has — so a typo is not an empty acknowledgement.
        **({} if acknowledge_reach is None else {
            "acknowledge_reach": sorted(
                {str(i).strip() for i in acknowledge_reach if str(i).strip()}),
        }),
        **({} if branches is None else {"branches": branches}),
    }


def _scope_rows(planner: Graphban, free: list[dict], repo: Path | None,
                base: str) -> tuple[list[dict], list[dict]]:
    """Ready members this wave would skip, split by why. READS ONLY; emits nothing.

    First list is another repo (GRPH-2254): `{item, missing}`. Second is a path whose
    top-level directory is in this repo and that names no file (GRPH-2701): `{item, paths}`.
    Both empty without a base the tree can be read from.
    """
    tree = _base_tree(repo, base)
    if tree is None:
        return [], []
    outside: list[dict] = []
    no_file: list[dict] = []
    seen: set[str] = set()
    for cluster in free:
        for item_id in cluster.get("items") or []:
            if not isinstance(item_id, str) or item_id in seen:
                continue
            seen.add(item_id)
            try:
                # `_seed_ready` reads `brief.blocked_by`.
                details = planner.call(
                    "get_item_details", id=item_id, include_brief=True) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable):
                continue
            if not isinstance(details, dict) or not _seed_ready(details):
                continue
            kind, paths = _classify_touchpoints(details, tree)
            if kind == "outside":
                outside.append({"item": item_id, "missing": paths})
            elif kind == "no_file":
                no_file.append({"item": item_id, "paths": paths})
    return outside, no_file


def _outside_repo_rows(planner: Graphban, free: list[dict], repo: Path | None,
                       base: str) -> list[dict]:
    """The GRPH-2254 skips a wave would make now. READS ONLY; emits nothing."""
    return _scope_rows(planner, free, repo, base)[0]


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
                # `_seed_ready` reads `brief.blocked_by`.
                details = planner.call(
                    "get_item_details", id=item_id, include_brief=True) or {}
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


#: GRPH-2690. The repository this run's drain record is pinned to; "" asks for no filter.
#: Set once per run by `until.run` (`set_wave_repo`), read by every `_clusters` call so the
#: divvy that sizes the fleet and the one that delegates ask for the same repository.
_wave_repo: dict[str, str] = {"repo": ""}


def set_wave_repo(repo: str) -> None:
    _wave_repo["repo"] = (repo or "").strip()


def _clusters(planner: Graphban, prd: str | None, line: str | None = None, *,
              scopes: "list[sched.Scope] | None" = None, ours: set[str] | None = None,
              owner: "sched.CycleOwners | None" = None,
              leased: dict | None = None, wave: Wave | None = None, **kw) -> dict:
    """`collision_clusters` for this wave's scope (GRPH-797, GRPH-1697, GRPH-2639).

    A `--line` wave sends `line_id` and asks the server to filter before the partition.
    It also makes ONE light `search_items` (`hold=true`) for that line. That page is both
    the membership check and the stale-review-hold read: status, line and the review claim,
    not one `get_item_details` (and its brief) per held cluster. The same rows still drop a
    member the server returned from outside the line, so a server that ignored `line_id`
    cannot hand the rest of the project out. A cluster left with no members is dropped.
    A `--prd` or unscoped wave sends exactly what it sent before, and still reads each
    review hold with `get_item_details`.

    GRPH-2396. A multi-scope drain passes `scopes` (and `ours`, its live seats' agent ids):
    the divvy is read ONCE, unscoped, so the partition spans the whole project, then
    restricted to the drain's scopes, held where its own seats already are, and put in the
    drain's order (`scheduler`). `prd` and `line` are ignored then — the scopes are the filter.
    That path is not the `--line` cycle this batches; a single line is `--line`.
    `owner` is the cycle's owner map (GRPH-2410): every call in one cycle shares its one read.
    """
    if _wave_repo["repo"] and "repo" not in kw:
        # GRPH-2690. A drain takes only items that build in its repository.
        kw = {**kw, "repo": _wave_repo["repo"]}
    if scopes is not None:
        # GRPH-3798. A server that takes the drain's scope union partitions only its own
        # tickets (holding files for review tickets outside it); an older server ignores
        # nothing and must not be sent the argument, so it keeps the old unscoped call.
        if scopes and sched.scope_union_supported(planner):
            kw = {**kw, "scopes": sched.scope_union(scopes)}
        raw = planner.call("collision_clusters", **kw)
        got = _lift_stale_review_holds(planner, raw)
        got = sched.arrange(planner, got, scopes, ours=ours, owner=owner, leased=leased)
    else:
        scope = dict(_scope(prd))
        if line:
            scope["line_id"] = line
        raw = planner.call("collision_clusters", **scope, **kw)
        rows = _hold_rows(planner, line) if line else None
        got = _lift_stale_review_holds(planner, raw, rows)
        if line:
            got = _line_clusters(got, rows or {}, line)
            # GRPH-2816. Name ready items no cluster offered from the same line read.
            got["line_ready"] = sorted(i for i, r in (rows or {}).items()
                                       if r.get("line_id") == line and sched._ready_row(r))
    if wave is not None:
        _name_framing_ready(got, wave)
    return got


def _name_framing_ready(clusters, wave: Wave) -> None:
    """GRPH-3530. A decisions-only ticket whose work is done is no builder's: name it once
    as ready for a planner to close with `update_item(resolution={kind: framing})`."""
    keys = clusters.get("framing_ready") if isinstance(clusters, dict) else None
    for key in keys or []:
        if key in wave.framing_logged:
            continue
        wave.framing_logged.add(key)
        observe.emit("framing_ready_for_planner",
                     detail=f"{key} is a decisions-only ticket whose work is done: ready "
                            "for a planner to close as framing, not for a builder")


#: Statuses a collision cluster can hold a member in: the claim pool plus `review`, which
#: occupies its areas (GRPH-886), and `in_progress`, which a stale lease puts back in it.
_CLUSTER_STATUSES = ("next", "backlog", "in_progress", "review")


def _hold_rows(planner: Graphban, line: str) -> dict[str, dict]:
    """One light read of this line's cluster-status items (GRPH-2639).

    `hold=true` asks for status, line_id, the review claim and `blocked_by` — not a brief.
    The same page answers "is this item on the line?" and "is this review hold still a hold?".
    """
    got = planner.call(
        "search_items", line_id=line, hold=True, statuses=list(_CLUSTER_STATUSES), limit=10_000)
    out: dict[str, dict] = {}
    for r in (got or {}).get("results") or []:
        if isinstance(r, dict) and r.get("id"):
            out[str(r["id"])] = r
    return out


def _line_clusters(got: dict | None, rows: dict[str, dict], line: str) -> dict:
    """Keep members the one hold read places on this line. A row with no `line_id` is not
    on the line: absence is not membership."""
    out = []
    for c in (got or {}).get("clusters") or []:
        if not isinstance(c, dict):
            continue
        members = []
        for i in (c.get("items") or []):
            row = rows.get(str(i))
            if row is not None and row.get("line_id") == line:
                members.append(i)
        if members:
            out.append({**c, "items": members})
    framing = [key for key in (got or {}).get("framing_ready") or []
               if rows.get(key, {}).get("line_id") == line]
    return {**(got or {}), "clusters": out, "total": len(out), "framing_ready": framing}


def _line_keys(planner: Graphban, line: str) -> set[str]:
    """The ids of this line's items in any status a cluster can hold (GRPH-1697).

    One hold read, the same one `_clusters` uses (GRPH-2639). Four `fields=full` searches
    were a second copy of the project on every `--line` cycle.
    """
    return {i for i, r in _hold_rows(planner, line).items() if r.get("line_id") == line}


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
    except Moved:
        # GRPH-3546. Not sent: the caller decides again from the next pass's listing.
        raise
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unrecorded", item=item_id, detail=str(exc))
        return False
    return True


def _lift(planner: Graphban, item_id: str) -> bool:
    """Clear a GRPH-950 hold. Only ever called for items this module held.

    False when the server was not told (GRPH-3546: a `Moved` write among them). The caller
    keeps the hold in `held`, so the next recheck tries again rather than leaving a blocker
    on an item nothing will lift.
    """
    try:
        got = planner.call("get_item_details", id=item_id) or {}
        if isinstance(got, dict) and deps.is_hold(str(got.get("blocker") or "")):
            args: dict = {"id": item_id, "blocker": ""}
            # GRPH-2351: writing the hold moved the item to `blocked`; clearing the text alone
            # left it there, and the drain read it as not ready and exited stuck.
            if str(got.get("status") or "") == "blocked":
                args["status"] = "next"
            # GRPH-3657: a task with no type is refused `next`; the shared helper sends
            # `backlog` for that refusal and raises any other.
            _clear_blocker(planner, args)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("hold_unlifted", item=item_id, detail=str(exc))
        return False
    return True


def _release_delegated(delegated: set[str], owners: dict[str, object], finished: list,
                       held: dict[str, list[str]], keep: set[str] = frozenset()) -> None:
    """GRPH-1315. Let the server decide again about items whose child has exited.

    Released: an item handed to a child in `finished`, and an item marked without a child
    (a refused bound seat, a spawn that failed) that no GRPH-798 hold explains — the exit
    is the moment the server's answer may have changed. Kept: an item a still-running child
    has, and a held item, which a merge lifts instead. A released item that is in review or
    done is not delegable; `_delegate_next` reads it and counts it as an occupier, which is
    what it is.

    `keep` (GRPH-2727) names items refused for REACH this run: a child's exit changes
    nothing about the prose the heuristic read, so re-offering them only re-refuses them
    every cycle. An acknowledgement or a text edit clears the run's notice and the next
    run reads the item again.
    """
    gone = {id(c) for c in finished}
    for item_id in list(delegated):
        if item_id in keep:
            continue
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

    GRPH-2778. The forge can say MERGED while this clone's `origin/main` is still the
    commit from wave start. Fetch that ref before the check, so "in origin/main" is the
    commit the cut will rev-parse, not a stale tracking ref the PR state papered over.
    """
    if not base or repo is None:
        return
    remote = wt_mod.remote_for(repo)
    if remote and base.startswith(f"{remote}/"):
        wt_mod.refresh_ref(repo, remote, base)
    for item_id in list(held):
        rework = _dependencies_not_done(planner, item_id)
        if rework:
            _keep_for_rework(planner, item_id, rework)
            held[item_id] = [str(r.get("id") or "") for r in rework]
            continue
        absent, _ = deps.check(planner, item_id, repo, base)
        if absent:
            continue
        if not _lift(planner, item_id):
            continue
        held.pop(item_id, None)
        delegated.discard(item_id)
        observe.emit("hold_lifted", item=item_id,
                     detail=f"{item_id}: its dependencies are in {base}; offered again")


def _touchpoints_of(details: dict) -> list[str]:
    return [str(t) for t in (details.get("touchpoints") or []) if str(t).strip()]


#: GRPH-2254. One `_Repeats` per item: the same item outside this repo, with the same missing
#: paths, is said once and then on the heartbeat, not on every tick of a drain that runs all day.
_outside: dict[str, "_Repeats"] = {}
#: GRPH-2701. Same rule for a path that names no file in THIS repo.
_no_file: dict[str, "_Repeats"] = {}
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


def _normalise_touchpoint(tp: str) -> str:
    path = str(tp).strip()
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/").rstrip("/")


def _created_paths(details: dict) -> set[str]:
    """The touchpoints this item declares it creates: each `creates:<path>` tag (GRPH-2912)."""
    tag = outcome_mod.CREATES_TAG
    out: set[str] = set()
    for raw in details.get("tags") or []:
        text = str(raw).strip()
        if text.startswith(tag):
            path = _normalise_touchpoint(text[len(tag):])
            if path:
                out.add(path)
    return out


def _touchpoint_present(tp: str, files: set[str], dirs: set[str]) -> bool:
    """Does this touchpoint belong to the tree: the path, a glob match, or its parent dir."""
    path = _normalise_touchpoint(tp)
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


def _top_level_here(path: str, dirs: set[str]) -> bool:
    """Does this path's top-level directory exist in this repo?

    A name with no slash sits in the root, which every tree has. A glob in the first
    component names a directory here when some top-level directory matches it.
    """
    path = _normalise_touchpoint(path)
    if path in ("", ".") or "/" not in path:
        return True
    top = path.split("/", 1)[0]
    if any(ch in top for ch in "*?["):
        tops = {d.split("/", 1)[0] for d in dirs if d}
        return any(fnmatch.fnmatchcase(name, top) for name in tops)
    return top in dirs


def _classify_touchpoints(details: dict,
                          tree: tuple[set[str], set[str]] | None) -> tuple[str, list[str]]:
    """`'here'`, `'outside'`, or `'no_file'`, and the paths for the last two.

    `'here'`: at least one touchpoint belongs to the tree, or there is nothing to judge
    (no touchpoints, or git could not be read). Delegated as before.
    `'outside'`: every touchpoint sits under a top-level directory this repo does not
    have (GRPH-2254). Left for the other repo's drain.
    `'no_file'`: none of the paths is in the tree, but a top-level directory they name
    does exist here (GRPH-2701). The path names nothing in this repo; it is not another one.
    """
    if tree is None:
        return "here", []
    tps = _touchpoints_of(details)
    if not tps:
        return "here", []
    files, dirs = tree
    if any(_touchpoint_present(tp, files, dirs) for tp in tps):
        return "here", []
    # GRPH-2912. A touchpoint the item declares it creates (`creates:<path>`) names a file
    # that does not exist yet, by design: a new module with its test, under a new directory.
    # It belongs here when its top-level directory does. Only the paths the tag names are
    # excused, so a mistyped path to a file that should exist is still `no_file`.
    created = _created_paths(details)
    if any(_normalise_touchpoint(tp) in created and _top_level_here(tp, dirs) for tp in tps):
        return "here", []
    if all(not _top_level_here(tp, dirs) for tp in tps):
        return "outside", tps
    return "no_file", tps


def _outside_repo(details: dict, tree: tuple[set[str], set[str]] | None) -> list[str]:
    """The item's touchpoints when every one sits in another repo, else [] (GRPH-2254).

    An item with no touchpoints, or a tree git could not read, is never outside: "cannot
    tell" must not stop a drain, and the item would be delegated exactly as before. A path
    whose top-level directory is in this repo is not outside either (GRPH-2701): that is
    `'no_file'`, and calling it another repo is how a wrong path was left for hours.
    """
    kind, paths = _classify_touchpoints(details, tree)
    return paths if kind == "outside" else []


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


def _note_no_file(item_id: str, paths: list[str]) -> None:
    """One `touchpoints_missing` event per change (the `_Repeats` rule).

    The detail is the sentence the drain notice and the pass summary also carry, so a
    log line and a notice cannot disagree about which paths.
    """
    key = "\n".join(sorted(paths))
    if _no_file.setdefault(item_id, _Repeats()).changed(key):
        observe.emit(
            "touchpoints_missing", item=item_id,
            detail=(f"{item_id}: {outcome_mod.touchpoints_name_no_file(paths)}; "
                    "not delegated"))


def _settle_no_file(item_id: str) -> None:
    rep = _no_file.pop(item_id, None)
    if rep is not None:
        rep.clear()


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


#: Batched hotspots (GRPH-2451, GRPH-P125). The most items one worker is handed from one
#: collision cluster, seed included. 1 is batching OFF: one child per item, as before.
#:
#: 3 is the PRD's default, in force since GRPH-2453 gave every batch item a branch of its
#: own, cut from the trunk (`batch_factory`, `worktree.cut_batch_branches`): the worker
#: registers each item's seat with that item's branch, so the item's `branch` field, and the
#: PR, CI run and review that read it, are the item's alone. Before that a batch was built
#: on ONE branch, and the second item's commits would have landed in the first item's PR
#: while it was in review (the GRPH-948 shape), which is why this stood at 1.
#: The server holds a batch worker's registrations to one call tree itself (GRPH-2495):
#: every mate's seat is minted with `batch_of=<the seed's delegation>`.
#: The drain follows each mate's seat the way it follows the seed's (GRPH-2454,
#: `_follow_batch`): red CI on one batch item sends that item back and no other, and its
#: rework goes to the same worker's session once that worker's process has exited.
#:
#: Read when `_delegate_next` and `batch_mates` are CALLED, never as a parameter default: a
#: default is bound when the function is defined, so changing this constant would have
#: changed nothing the drain does. This one name sets the cap, for the loop and for a test.
BATCH_CAP = 3


def _brief_of(details: dict) -> dict:
    brief = details.get("brief")
    return brief if isinstance(brief, dict) else {}


def _lane_of(details: dict) -> str:
    return str(((_brief_of(details).get("lane") or {}).get("value")) or "backend")


def _tier_for(details: dict, request: str | None,
              lane_tiers: LaneTiers | None = None) -> str:
    """The tier the drain asks for this item: a bounce that named the tier it needs
    (GRPH-933), else the lane preference (GRPH-2913), else `--request`, else the brief's
    suggestion. Same rule as the seed's (`tiers.choose_tier`)."""
    want, _basis = choose_tier(_brief_of(details), _lane_of(details), request, lane_tiers)
    if block_mod.is_block(details):
        want = block_mod.parent_tier(want)
    return want


def _block_ready(planner: Graphban, item_id: str, details: dict) -> "block_mod.Block | None":
    """The item's block, with every path of it declared on the item (GRPH-2837).

    The reservation the parent holds is the item's touchpoints, so a piece's path missing
    from them would be a file the block edits and nobody holds. Raises `BlockUnreadable`
    for a block record that cannot be read, and what the client raises when the
    declaration does not land.
    """
    block = block_mod.block_of(details)
    if block is None:
        return None
    declared = _touchpoints_of(details)
    missing = [t for t in block.touchpoints if t not in declared]
    if missing:
        planner.call("update_item", id=item_id, touchpoints=missing)
        details["touchpoints"] = [*declared, *missing]
    return block_mod.with_bounce(block, details)


def block_lane(chosen: tuple, factory, *, wave: Wave, tiers: TierTable | None, launch_for,
               policy=None, matrix=None):
    """`(factory, chosen)` for a block parent whose adapter may be dead, or None.

    `_live_lane` falls back to any configured lane. A block parent falls back only to
    another lane at frontier or above; with none, it is not spawned. Policy still filters
    those lanes (GRPH-3357).
    """
    if not _lane_spent(wave, chosen[0]):
        return factory, chosen
    high = {n: lane for n, lane in (tiers.lanes if tiers is not None else {}).items()
            if n in block_mod.PARENT_TIERS}
    return _live_lane(wave, chosen, factory, adapter="", tiers=TierTable(lanes=high),
                      launch_for=launch_for, launch_factory=factory,
                      policy=policy, matrix=matrix)


def _reach_of(details: dict) -> str:
    reach = _brief_of(details).get("reach")
    return str((reach.get("value") if isinstance(reach, dict) else reach) or "")


def _bound_scope(candidate: str, under: str, scopes: "list[sched.Scope]",
                 owner_map: dict[str, list[str]],
                 live_scopes: dict | None) -> tuple[str | None, str]:
    """The drain scope `candidate`'s seat is bound under, or None and why (GRPH-2971).

    `under` is the scope `sched.plan` seated the cluster under, which is the best scope of
    ANY member. A cluster joins items of several scopes, so that scope is not necessarily
    this member's: a seat bound to a PRD the item is not on is refused at claim as
    out-of-scope. The cluster's scope when the item is in it, else the item's own best scope
    of this drain whose `max_seats` has room. None when no scope of this drain holds the
    item, or when every one that does is at its ceiling — never another scope's seat."""
    by_key = {s.key: s for s in scopes}
    mine = sorted({k for k in owner_map.get(candidate) or [] if k in by_key},
                  key=lambda k: (by_key[k].rank(), k))
    if not mine:
        return None, "in none of this drain's scopes"
    if under in mine:
        return under, ""
    used = live_scopes or {}
    for key in mine:
        ceiling = by_key[key].max_seats
        if ceiling is None or used.get(key, 0) < ceiling:
            return key, ""
    return None, f"its scope{'s' if len(mine) > 1 else ''} {', '.join(mine)} at max_seats"


def _in_scope(details: dict, scope: str) -> bool:
    """Is this item on the PRD or line `scope` names, by the item's own `prd_id`/`line_id`."""
    return scope in (str(details.get("prd_id") or ""), str(details.get("line_id") or ""))


def _carries_prior_work(details: dict,
                        prior: "Callable[[dict], bool] | None" = None) -> bool:
    """Does this item have a branch of its own to continue from (GRPH-2453)?

    A bounced item with a recorded branch (`worktree.bounce_branch_of`), or one whose
    recorded branch `prior` finds commits on (`worktree.prior_branch_of`, which needs the
    repository and so is the caller's to supply). Such an item is resumed on THAT branch by
    a seat of its own. As a batch mate it would be built on a new branch cut from the trunk:
    reviewed work rebuilt from nothing and a second PR opened for it (GRPH-1031).

    A bounce saying "start over" is still not a mate (GRPH-2904): its own seat cuts the
    fresh branch and marks it (`worktree.mark_restarted`), which a batch cut does not.
    """
    if (str(details.get("bounce_reason") or "").strip()
            and str(details.get("branch") or "").strip()):
        return True
    return bool(prior is not None and prior(details))


def batch_mates(seed: str, ranked: list[str], details_for: dict[str, dict],
                request: str | None, cap: int | None = None,
                scope: str | None = None,
                prior: "Callable[[dict], bool] | None" = None,
                lane_tiers: LaneTiers | None = None) -> list[str]:
    """The other ready members of the seed's cluster that go to the seed's seat (GRPH-2451).

    `ranked` is the cluster's clean ready members in the drain's order — the same list the
    seed was picked from, so every member here has passed the dependency, in-base, live-child
    and outside-repo checks. A mate shares a declared touchpoint with the seed (one cluster is
    joined by transitivity; a member that only reaches the seed through a third item is not
    the seed's hotspot) and runs at the same tier and reach: a cheap item does not ride on a
    frontier seat, and repo work does not ride with deployment work. At most `cap - 1`;
    `cap=None` is `BATCH_CAP` as it stands at this call.

    `scope` is the scope the seed's seat is bound under in a multi-scope drain. There the
    divvy is project-wide, so one cluster can hold items of two PRDs, and a mate's seat is
    minted with the seed's `scope`: a member that is not on that scope is not a mate. An item
    that does not say which PRD or line it is on is left out too ("cannot tell" is not "same
    scope"). None on a one-scope or unscoped wave, whose seats all carry the wave's scope.

    GRPH-2453. A mate is built on a new branch cut from the trunk, so a member that already
    has a branch of its own to continue from (`_carries_prior_work`; `prior` is the check
    that needs the repository) is not a mate: it keeps its own seat, which resumes it.
    """
    cap = BATCH_CAP if cap is None else cap
    if cap <= 1 or seed not in details_for or block_mod.is_block(details_for[seed]):
        # A block parent holds its block and nothing else (GRPH-2837).
        return []
    mine = _touchpoints_of(details_for[seed])
    if not mine:
        # Declared nothing: collides with everything, shares nothing in particular.
        return []
    key = (_tier_for(details_for[seed], request, lane_tiers), _reach_of(details_for[seed]))
    mates: list[str] = []
    for other in ranked:
        if other == seed or other not in details_for or block_mod.is_block(details_for[other]):
            continue
        theirs = _touchpoints_of(details_for[other])
        if not theirs or not tp_mod.collide(theirs, mine):
            continue
        if scope and not _in_scope(details_for[other], scope):
            observe.emit("batch_skipped", item=other,
                         detail=f"{other}: shares files with {seed} but is not on {scope}, "
                                "the scope its seat is bound under; not batched with it")
            continue
        if (_tier_for(details_for[other], request, lane_tiers),
                _reach_of(details_for[other])) != key:
            observe.emit("batch_skipped", item=other,
                         detail=f"{other}: shares files with {seed} but not its tier and "
                                "reach; not batched with it")
            continue
        if _carries_prior_work(details_for[other], prior):
            observe.emit("batch_skipped", item=other,
                         detail=f"{other}: shares files with {seed} but has a branch of its "
                                "own to continue from; not batched, so its own seat "
                                "resumes it")
            continue
        mates.append(other)
        if len(mates) >= cap - 1:
            break
    return mates


def _prior_work_check(repo: Path | None, base: str) -> "Callable[[dict], bool] | None":
    """`batch_mates`' `prior`: does this item's recorded branch carry commits beyond the base?

    None without a repository and a base to measure against, where only a bounce's recorded
    branch is read. A branch that is not there is "no prior work": the item is then a mate,
    as it was before this check existed. A fetch that failed is not that (GRPH-3329): the
    work may be on the remote, and batching would cut the mate from the trunk.
    """
    if repo is None or not base:
        return None

    def prior(details: dict) -> bool:
        try:
            return bool(wt_mod.prior_branch_of(repo, details, base))
        except wt_mod.ResumeFailed:
            return True
        except (OSError, subprocess.SubprocessError, wt_mod.GitError):
            return False

    return prior


def _grouped_on_a_guess(cluster: dict) -> bool:
    """Did the server group this cluster on inferred touch areas (GRPH-2452)?

    `collision_clusters` marks a cluster `predicted: true` when any member declared no
    touchpoints and its areas were inferred. Such a cluster is never batched: a wrong guess
    would put unrelated work on one worker, in one worktree. Its items go one at a time,
    which is what the drain did before batching.

    The flag is the server's, read off the cluster as the drain received it; `_clusters`,
    the review-hold lift and the scheduler all copy a cluster's other fields through. A
    cluster that carries no flag is judged on its items alone: `batch_mates` already
    refuses a seed or a mate that declares no touchpoints, from each item's own record.
    """
    return bool(cluster.get("predicted"))


def _delegate_batch(planner: Graphban, seed: str, seed_code: str, mates: list[str],
                    details_for: dict[str, dict], base_args: dict,
                    delegated: set[str], seed_delegation: str,
                    delegations: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """A bound seat for each mate, handed to the seed's worker (GRPH-2451).

    One server seat binds one item, and registering on it is the claim the server accepts
    for a named item: `claim_next` refuses a caller that already holds one, and it does not
    take an id. So every item of the batch gets its own bound seat and the ONE child redeems
    them all (`seat.BATCH_INSTRUCTION`). The server refuses a mate's seat when its areas are
    reserved by somebody else, the same check the seed's seat passed.

    Every mate's seat is minted with `batch_of=seed_delegation` (GRPH-2495), so the server
    reads the worker's registrations as one process: none of them is handed another's item
    to review, and the child declares no parent.

    A refused mate, or one the server answered without a seat, is left out and not marked
    delegated: the next pass offers it to its own worker. Returns `(item, code)` for the seed
    and every mate that got a seat, in build order.

    GRPH-2454. `delegations` is filled with `{mate: its delegation id}` for every mate that
    got a seat. The id is how the drain addresses that item's attempt record when the worker
    exits (`supervisor._report_batch_sessions`): a seat's code is spent once it is redeemed.
    """
    batch = [(seed, seed_code)]
    for mate in mates:
        args = {k: v for k, v in base_args.items() if k not in ("id", "lane",
                                                                "acknowledge_reach")}
        lane = str(((_brief_of(details_for[mate]).get("lane") or {}).get("value"))
                   or "backend")
        try:
            reply = planner.call("delegate", id=mate, lane=lane, batch_of=seed_delegation,
                                 **args)
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            observe.emit("batch_member_refused", item=mate,
                         detail=f"{mate}: not batched with {seed}: {exc}")
            continue
        got = reply.get("enrolment_code") if isinstance(reply, dict) else None
        if not got or (isinstance(reply, dict) and reply.get("bound_only")):
            # No seat, so nothing the seed's worker can claim it through; and a bound-only
            # seat is refused every claim once its own item leaves in_progress.
            observe.emit("batch_member_refused", item=mate,
                         detail=f"{mate}: not batched with {seed}: the server gave it no "
                                "bound seat the worker can redeem")
            continue
        delegated.add(mate)
        batch.append((mate, str(got)))
        if delegations is not None:
            delegations[mate] = str(reply.get("delegation_id") or "")
    if len(batch) > 1:
        observe.emit("batched", item=seed,
                     detail=f"{', '.join(i for i, _ in batch)} share files; one worker "
                            "builds them in order")
    return batch


def _follow_batch(child: object, seat: Seat, flags: dict | None,
                  owners: dict[str, object]) -> list[str]:
    """Tie the OTHER items of a batch seat to the child that was started on it.

    GRPH-2454 (P125 Batched hotspots: "if CI fails on one item in a batch, only that item
    goes back, to the same worker if its session is still warm"). The loop follows a seed
    through `owners[seed] = child`. A mate had no such row, so nothing tied it to the worker
    that holds it: sent back on red CI while that worker was still building the next item,
    it was released at any other child's exit and seated on a second child, and its rework
    could not name the worker's session, which was only ever recorded on the seed.

    Every mate goes in `owners`, so it is not delegated again while this child runs and is
    released, like the seed, when it exits (`_release_delegated`). `child.batch` carries
    `(item, delegation id)` for every item of the batch, seed first, for the exit report,
    which records the worker's session on each one it claimed
    (`supervisor._report_batch_sessions`). `flags` is the `bound_out` of the `_delegate_next`
    call that made the seat. Returns the mates; nothing is touched for a seat that is not a
    batch.
    """
    pairs = seat_mod.batch_of(seat)
    if not pairs:
        return []
    ids = (flags or {}).get("batch_delegations") or {}
    child.batch = tuple((item, str(ids.get(item) or "")) for item, _code in pairs)
    mates = [item for item, _code in pairs[1:]]
    for item in mates:
        owners[item] = child
    return mates


def _session_holder(details: dict, live: list | None) -> object | None:
    """A running child that was started to resume the session a rework of this item would
    resume, else None (GRPH-2454).

    One batch worker's session is recorded on every item it built. Two of them sent back at
    different times would otherwise each resume it: the second while the first rework is
    still running in it. An item that was not sent back resumes nothing and is never held.
    """
    if not str(details.get("bounce_reason") or "").strip():
        return None
    session = _brief_of(details).get("session")
    sid = str(session.get("session_id") or "") if isinstance(session, dict) else ""
    if not sid:
        return None
    for child in live or []:
        if getattr(child, "running", False) and getattr(child, "resumed_session", "") == sid:
            return child
    return None


def _candidate_in_merge_set(merger: Merger, details: dict) -> bool:
    """Whether this candidate may name a dependency as a merge (GRPH-2729).

    `scopes is None` is a `--prd` or `--line` wave: a hold outside that one scope
    is still the merge that clears it. A drain replaces `scopes` every cycle from
    the merge choice, including the empty set when no PRD opted into
    `watcher_merge`. A candidate outside that set opens a PR and does not merge,
    so its dependency is not handed to the merger.
    """
    scopes = merger.scopes
    if scopes is None:
        return True
    prds, lines = scopes
    line = str(details.get("line_id") or "")
    if line and line in lines:
        return True
    prd = str(details.get("prd_id") or "")
    return bool(prd) and prd in prds


#: GRPH-3549. Prefix of a `refused_text` entry held on an S attempt cap; the wait's key
#: follows. `_refusal_print` is a JSON list, so no refusal of the other kind starts with it.
_S_CAP_HELD = "s_attempt_cap wait="


def _note_moved(bound_out: dict | None, item_id: str, exc: Moved) -> None:
    """An item changed under this pass, so nothing was written; the next pass decides."""
    observe.emit("delegate_moved", item=item_id, detail=str(exc))
    if bound_out is not None:
        bound_out.setdefault("moved", []).append(item_id)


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
    batch_cap: int | None = None,
    model_hold: Callable[[str, dict, str], str | None] | None = None,
    lane_tiers: LaneTiers | None = None,
    wave: Wave | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Write the delegation for the seed of the next free cluster, before its seat is minted.

    GRPH-2913. `lane_tiers` is the drain's `--lane-tier`: a seed in a lane named there is
    requested at that tier, every other lane at `--request` or the brief's suggestion.
    A delegation a lane preference set says so in its note.

    GRPH-2451. Up to `batch_cap - 1` of the seed's cluster mates that share its files, tier
    and reach are handed to the seed's worker (`batch_mates`), each through a bound seat of
    its own; `bound_out["batch"]` is the `(item, code)` list, seed first, for the worker's
    `Seat`. Absent when nothing was batched, which is every call at the default cap of 1. A
    bound-only seat is never batched: the server refuses it every claim once its bound item
    leaves in_progress. `batch_cap=None`, which is what the loop sends, is `BATCH_CAP` as it
    stands at this call. In a multi-scope drain a mate is on the scope the seed was seated
    under: its seat is minted with that scope.

    GRPH-2452. Only a cluster grouped on DECLARED touchpoints is batched. One the server
    marked `predicted: true` gets the seed's seat and nothing else, and its other members are
    left undelegated for seats of their own on later passes (`_grouped_on_a_guess`).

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
    GRPH-3549: an item refused at the S attempt cap is offered again once the wait the
    refusal named is `done`.
    """
    # GRPH-2816. The calls of this pass the server never answered. Handed back even when
    # empty, so a pass that read everything clears what the last one could not.
    unread: list[dict] = []
    if bound_out is not None:
        bound_out["unread"] = unread

    def _missed(what: str, items: list[str], exc: BaseException) -> None:
        if isinstance(exc, ServerUnreachable):
            unread.append({"read": what, "items": list(items), "error": str(exc)})

    if scopes is not None and spend is not None:
        scopes = _spend_gate(scopes, spend)
        if not scopes:
            return None, None, None
    if scopes is not None and owner is None:
        # GRPH-2971. One map for the divvy and for each seat's binding below.
        owner = sched.CycleOwners(scopes)
    try:
        clusters = _clusters(planner, prd, line, scopes=scopes, ours=ours, owner=owner,
                             leased=leased, wave=wave)
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        observe.emit("delegate_skipped", detail=f"collision_clusters: {exc}")
        _missed(getattr(exc, "tool", "") or "collision_clusters", [], exc)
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
    # GRPH-2701. Paths that name no file in this repo, collected for the whole pass.
    no_file_rows: list[dict] = []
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
                got = _member_details(planner, item_id) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
                observe.emit("delegate_refused", item=item_id, detail=str(exc))
                _missed(f"get_item_details({item_id})", [item_id], exc)
                continue
            if not isinstance(got, dict):
                continue
            if recheck:
                # GRPH-2430. Same text as the refusal: the server will say the same thing,
                # so it is not asked again. Changed text: offered again, as read now.
                refusal = str(refused_text.get(item_id))
                if refusal.startswith(_S_CAP_HELD):
                    # GRPH-3549. An S cap hold ends when its question is answered, not when
                    # the text changes: `delegate` is not called while the wait is open.
                    wait_key = refusal[len(_S_CAP_HELD):]
                    if str(got.get("status") or "") not in ("next", "backlog"):
                        continue
                    try:
                        answered = _member_details(planner, wait_key) or {}
                    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
                        observe.emit("delegate_skipped", item=item_id,
                                     detail=f"{item_id}: wait {wait_key} unread: {exc}")
                        _missed(f"get_item_details({wait_key})", [item_id], exc)
                        continue
                    if str(answered.get("status") or "") != "done":
                        continue
                    why = f"its S attempt cap wait {wait_key} is answered"
                elif _refusal_print(got) == refusal:
                    continue
                else:
                    why = "text changed since its delegation was refused"
                delegated.discard(item_id)
                refused_text.pop(item_id, None)
                observe.emit("delegate_reread", item=item_id,
                             detail=f"{item_id}: {why}; offered again")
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
            kind, paths = _classify_touchpoints(details, tree if tree is not _UNREAD else None)
            if kind == "outside":
                _note_outside(candidate, paths, base)
                # GRPH-2589. The event is the log line; the loop also has to hear the
                # skip. An outside-repo item stays ready, so `_wanted_workers` keeps
                # counting its cluster, and nothing else (cooled, refused, stopped)
                # names the skip. Without this the review branch, which spawns only
                # at `need <= 0`, never starts.
                if bound_out is not None:
                    skipped = bound_out.setdefault("outside_repo", [])
                    if candidate not in skipped:
                        skipped.append(candidate)
                continue
            if kind == "no_file":
                # GRPH-2701. The top-level directory is in this repo, so this is not
                # another repo's item. Not delegated: there is no file to build, and a
                # child would burn a branch on a path that names nothing. The loop hears
                # the skip the same way it hears outside_repo, or the cluster stays
                # wanted and a review row never gets a seat.
                _note_no_file(candidate, paths)
                no_file_rows.append({"item": candidate, "paths": list(paths)})
                continue
            _settle_outside(candidate)
            _settle_no_file(candidate)
            # GRPH-1414. Not marked delegated: when that child exits the item is offered again.
            if (builder := _live_builder(candidate, details, live, owners)) is not None:
                observe.emit("redelegate_skipped_live_child", item=candidate,
                             detail=f"{candidate}: child {getattr(builder, 'branch', '?')} is still "
                                    "running on it; not delegated again")
                continue
            # GRPH-2454. Not marked delegated either: offered again when that child exits.
            if (holder := _session_holder(details, live)) is not None:
                observe.emit("redelegate_skipped_live_session", item=candidate,
                             detail=f"{candidate}: its builder's session is being resumed by "
                                    f"child {getattr(holder, 'branch', '?')}, which is still "
                                    "running; not delegated until that child exits")
                continue
            # GRPH-798. A child branches from `base`, so an item whose finished dependency is not
            # THERE would be built without it. SKIPPED, not fatal: the rest of the wave is still
            # buildable, and stopping would turn one unmerged branch into an idle fleet.
            absent, unknown = deps.check(planner, candidate, repo, base) if base else ([], [])
            if absent:
                observe.emit("delegate_held", item=candidate,
                             detail=deps.explain(candidate, absent, base))
                try:
                    _hold(planner, candidate, details, absent, base)
                except Moved as exc:
                    _note_moved(bound_out, candidate, exc)
                    continue
                # Marked delegated so the next tick does not re-offer it and spin. It is held for
                # this wave, not refused forever — a merge changes the answer, and under
                # `--merge` (GRPH-846) the dependency it names is the next merge to finish.
                delegated.add(candidate)
                if held is not None:
                    held[candidate] = [str(d.get("id") or "") for d in absent]
                # GRPH-2729. A candidate whose own PRD is outside the drain's merge set
                # does not hand its dependency to the merger. The merger is enabled on
                # every shared drain (`--merge --follow-watcher-merge`); naming the hold
                # anyway landed a PRD that never opted in.
                if merger is not None and _candidate_in_merge_set(merger, details):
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
                         "items": list(items),
                         "predicted": _grouped_on_a_guess(cluster)})
    # Set even when empty, so a pass that found none clears last pass's list. Absent
    # only when this call returned before it could read the clusters.
    if bound_out is not None:
        bound_out["touchpoints_missing"] = no_file_rows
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
            under = ""
            if scopes is not None:
                # The seat is bound to a scope the item is in (GRPH-2396, GRPH-2971): the
                # cluster's when it holds this member, else the member's own. Checked before
                # the lease, so a member no seat can carry does not lease its cluster.
                got_scope, why_not = _bound_scope(
                    candidate, row["seat_scope"], scopes,
                    owner.get(planner) if owner is not None else {}, live_scopes)
                if got_scope is None:
                    observe.emit("delegate_out_of_scope", item=candidate,
                                 detail=f"{candidate}: {why_not}; not delegated under "
                                        f"{row['seat_scope'] or 'another scope'}")
                    continue
                under = got_scope
            # GRPH-2411. Several hosts serve one drain: the cluster is leased from the server
            # before it is seated, and the server grants it to one host only. Refused (another
            # host holds it, or a lapsed one is held for a person) or unread, this cluster is
            # not seated here; the next one in the drain's order is offered.
            if leases is not None and not leases.acquire(candidate, row["items"]):
                lease_unread = str(getattr(leases, "unread", "") or "")
                if lease_unread:
                    unread.append({"read": "cluster lease", "items": list(row["clean"]),
                                   "error": lease_unread})
                elif bound_out is not None:
                    # `acquire` says why once per change; the loop hears it every pass.
                    bound_out.setdefault("lease_refused", []).extend(row["clean"])
                break
            details = details_for[candidate]
            brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
            lane = str(((brief.get("lane") or {}).get("value")) or "backend")
            # GRPH-933. A bounce that NAMED the tier the work needs outranks `--tier`: the
            # flag is a default for unknown work, and re-seating at a tier a reviewer has
            # already said cannot do it is the loop this closes (a cheap child bounced for a
            # sabotage receipt it cannot produce, re-seated cheap, bounced again).
            # GRPH-2913. Then the lane preference, then `--request`, then the brief.
            want, tier_basis = choose_tier(brief, lane, request, lane_tiers)
            if tier_basis == "needs_tier":
                otherwise = (lane_tiers.for_lane(lane) if lane_tiers is not None
                             else None) or request
                if otherwise and otherwise != want:
                    observe.emit("tier_raised", item=candidate,
                                 detail=f"{candidate}: last bounce needs_tier={want}; "
                                        f"requesting it instead of {otherwise}")
            elif tier_basis.startswith("lane_preference"):
                observe.emit("tier_lane_preference", item=candidate,
                             detail=f"{candidate}: lane {lane}; requesting {want} "
                                    f"({tier_basis})")
            # GRPH-2837. A block goes to one parent at frontier or above, whatever `--tier`
            # or the brief says. One whose record cannot be read is refused by name rather
            # than built as a plain item.
            try:
                block = _block_ready(planner, candidate, details)
            except block_mod.BlockUnreadable as exc:
                why = f"block record unreadable: {exc}"
                observe.emit("delegate_refused", item=candidate, detail=f"{candidate}: {why}")
                if refused_text is not None:
                    refused_text[candidate] = _refusal_print(details)
                if bound_out is not None:
                    bound_out.setdefault("refused", []).append((candidate, why))
                delegated.add(candidate)
                continue
            except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
                observe.emit("delegate_refused", item=candidate,
                             detail=f"{candidate}: its block's paths were not declared: {exc}")
                _missed(f"update_item({candidate})", [candidate], exc)
                continue
            if block is not None and block_mod.parent_tier(want) != want:
                observe.emit("tier_raised", item=candidate,
                             detail=f"{candidate}: a block of {len(block.pieces)} pieces; "
                                    f"requesting frontier instead of {want}")
                want = block_mod.parent_tier(want)
                tier_basis = "block"
            # GRPH-2665. A tier whose only model is usage-limited is not delegated until
            # the vendor's reset. The next candidate — another model on the same adapter —
            # is still seated. Not marked delegated: after the reset the same walk offers it.
            if model_hold is not None:
                held_reason = model_hold(candidate, details, want)
                if held_reason:
                    observe.emit("model_limited_hold", item=candidate, detail=held_reason)
                    if bound_out is not None:
                        held_ids = bound_out.setdefault("model_holds", [])
                        if candidate not in held_ids:
                            held_ids.append(candidate)
                    continue
            note = f"gbfleet until, wave {wave_name}"
            if tier_basis.startswith("lane_preference"):
                # The delegation record says why this item ran where it did (GRPH-2913).
                note = f"{note}; tier {want} by {tier_basis}"
            code: str | None = None
            seed_delegation = ""
            # GRPH-1311. `acknowledge_reach=true` is recorded on the delegation the same
            # way the MCP argument is. Only the items named on `--acknowledge-reach` get
            # it; every other call stays the call it was, with the argument absent.
            bind = (prd, line)
            if scopes is not None:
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
                seed_delegation = str((reply.get("delegation_id") if isinstance(reply, dict)
                                       else None) or "")
                got_code = reply.get("enrolment_code") if isinstance(reply, dict) else None
                code = str(got_code) if got_code else None
            except Moved as exc:
                # GRPH-3546. A `ToolFailed`, but not a refusal: nothing was sent. Not
                # marked delegated, not remembered and not noted on the item.
                _note_moved(bound_out, candidate, exc)
                continue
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
                if "s_attempt_cap=" in str(exc):
                    # GRPH-2786. The server parked the item on a wait:decision after two
                    # unsigned S attempts. A wait, not a spawn failure, and not retried
                    # this cycle: the item is blocked, and `delegate_refused` would turn
                    # an idle-with-waits exit into `stalled`.
                    observe.emit("delegate_s_cap", item=candidate, detail=str(exc))
                    if bound_out is not None:
                        cap_line = f"{candidate}: S attempt cap"
                        lines = bound_out.setdefault("pin_waits", [])
                        if cap_line not in lines:
                            lines.append(cap_line)
                    if refused_text is not None:
                        # GRPH-3549. The wait to watch; with none named, an edit re-offers.
                        named = re.search(r"\bwait=([A-Za-z0-9]+-\d+)", str(exc))
                        refused_text[candidate] = (
                            _S_CAP_HELD + named.group(1) if named
                            else _refusal_print(details))
                    delegated.add(candidate)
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
                _missed(f"delegate({candidate})", [candidate], exc)
                continue
            seed = candidate
            if bound_out is not None:
                bound_out["block"] = block
                # GRPH-2447. What a rework of this item needs, from the details read above —
                # before the spawn's launch post, after which the server answers "no session".
                bound_out["rework"] = warm_mod.read(candidate, details)
            if code and bound_out is not None and not bound_out.get("bound_only"):
                mates = batch_mates(seed, row["ranked"], details_for, request, batch_cap,
                                    scope=under if scopes is not None else None,
                                    prior=_prior_work_check(repo, base),
                                    lane_tiers=lane_tiers)
                if mates and row["predicted"]:
                    # GRPH-2452. Said, so "not batched" does not read as "nothing to batch".
                    observe.emit("batch_skipped", item=seed,
                                 detail=f"{seed}: its cluster is grouped on inferred touch "
                                        f"areas (predicted); {', '.join(mates)} not batched "
                                        "with it, one item at a time")
                    mates = []
                if mates and not seed_delegation:
                    # GRPH-2495. A mate's seat names the seed's delegation, which is what
                    # makes the worker's registrations one process to the server. With no
                    # id to name, a batch would rest on nothing: one item at a time.
                    observe.emit("batch_skipped", item=seed,
                                 detail=f"{seed}: the server returned no delegation id to "
                                        f"batch under; {', '.join(mates)} not batched with it")
                    mates = []
                batch_delegations: dict[str, str] = {seed: seed_delegation}
                batch = _delegate_batch(planner, seed, code, mates, details_for,
                                        delegate_args, delegated,
                                        seed_delegation, batch_delegations) if mates else []
                if len(batch) > 1:
                    bound_out["batch"] = batch
                    # GRPH-2454. How each item's attempt record is addressed at exit.
                    bound_out["batch_delegations"] = batch_delegations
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
            # GRPH-2612. The wait ends when this drain seats the item, including batch mates.
            # A reservation that merely clears is not a seating.
            _reservation_waits.seated(_seated_ids(seed, bound_out))
            return seed, code, want
    # No cluster was delegable
    return None, None, None


def _member_details(planner: Graphban, item_id: str) -> dict | None:
    """A cluster member as `_delegate_next` needs it: with its brief, if it could be seeded.

    The brief is what this read is for (lane, tier, `blocked_by`, session). A member this
    tick already read in a status that cannot be a seed only occupies its touchpoints, and
    the row it has says those: it is not read again for a brief nothing opens (GRPH-2791).
    """
    reads = getattr(planner, "reads", None)
    seen = reads.seen_item(item_id) if isinstance(reads, TickReads) else None
    if seen and str(seen.get("status") or "") not in ("", "next", "backlog"):
        return seen
    return planner.call("get_item_details", id=item_id, include_brief=True)


def _refusal_print(details: dict) -> str:
    """What a delegation refusal was judged on: the item's text and its reach reading.

    GRPH-2430. Evidence, status and tags are left out: a note the drain writes on the item
    must not read as the edit that clears the refusal.
    """
    brief = details.get("brief") if isinstance(details.get("brief"), dict) else {}
    reach = brief.get("reach") if isinstance(brief.get("reach"), dict) else {}
    ack = details.get("reach_ack") if isinstance(details.get("reach_ack"), dict) else None
    return json.dumps(
        [str(details.get("title") or ""), str(details.get("description") or ""),
         reach.get("value"), reach.get("signals") or [],
         # GRPH-3484. A planner's acknowledgement is a change the drain must see.
         [ack.get("by"), ack.get("reason")] if ack else None],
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

    A standing drain (`limits.standing`, GRPH-2993) has no total: its queue is as long as
    its record, and a total emptied every seat until the last child exited. It is held to
    `_cap_standing` instead.
    """
    if limits.standing:
        _cap_standing(wave, item)
        return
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


#: A standing drain ends `cap` after this many exited children in a row delivered nothing,
#: or after this many exited children for one item (GRPH-2993).
STANDING_FRUITLESS_CHILDREN = 8


def _cap_standing(wave, item: str | None = None) -> None:
    """The runaway guard of a drain with no total (GRPH-803, GRPH-949, GRPH-2993).

    In a row, not in total: a run that lives for days meets eight unlucky children among
    hundreds, and ending on them would empty its seats again. The second limit is for an
    item that takes every child it gets while other items deliver, which never makes a row.
    """
    streak = _fruitless_streak(wave)
    if streak >= STANDING_FRUITLESS_CHILDREN:
        raise CapError(
            "cap",
            f"standing drain: the last {streak} children that exited delivered nothing "
            f"(limit {STANDING_FRUITLESS_CHILDREN}); {len(wave.spawned)} process(es) "
            "spawned this wave",
        )
    if not item:
        return
    tries = sum(1 for c in wave.spawned if not c.running and item in _items_of(c))
    if tries >= STANDING_FRUITLESS_CHILDREN:
        raise CapError(
            "cap",
            f"standing drain: {tries} children have exited for {item} and it is ready again "
            f"(limit {STANDING_FRUITLESS_CHILDREN})",
        )


def _items_of(child) -> set[str]:
    """Every build item the roster read this child holding."""
    return {str(i) for i in (*(getattr(child, "ever_held", None) or []),
                             *(getattr(child, "held_items", None) or [])) if i}


def _fruitless_streak(wave) -> int:
    """Exited children, newest first, up to the first that delivered or still holds work.

    A child delivered nothing when it never claimed anything, or when every item it held was
    still its own at reap and was released. An item that moved on without it (to review, or
    to another holder) counts as delivered here: this side cannot tell the two apart. A
    child adopted from another run without a known claim is skipped; its history is not ours.
    """
    streak = 0
    for child in reversed(wave.spawned):
        items = _items_of(child)
        claimed = bool(items or getattr(child, "ever_claimed", False))
        if child.running:
            if claimed:
                break
            continue
        if not claimed and getattr(child, "attached", False):
            continue
        if claimed and not (items and items <= set(getattr(child, "gave_back", None) or [])):
            break
        streak += 1
    return streak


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
    wave: Wave | None = None,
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
    ledger = ledger_mod.of(wave)
    if scopes is not None and spend is not None:
        scopes = _spend_gate(scopes, spend)
        if not scopes:
            if ledger is not None:
                ledger.note_divvy(stopped="no slot: a spend limit stops every scope")
            return 0
    clusters = _clusters(planner, prd, line, scopes=scopes, ours=ours, owner=owner,
                         leased=leased, wave=wave)
    # FREE clusters, not all of them (GRPH-803). An item's lease and its areas are different
    # holds: `claimable` excludes an item somebody claimed and says nothing about one whose
    # files are reserved by an agent working something else. Counting every cluster spawned a
    # child per blocked cluster, each of which registered, was refused by `claim_cluster`, and
    # exited — one real wave burned all ten children and minted nothing, failing purely by
    # arriving early.
    free, blocked = _free_and_blocked(clusters)
    if ledger is not None:
        # GRPH-2816. Before the review-unstaffed clusters are dropped below: those are held
        # with no `contention` line, so this is the only place that says so per item.
        ledger.note_divvy(_held_items(blocked))
        if line and not prd:
            ledger.note_ready(line, clusters.get("line_ready") or ())
        for key, items in (owner.ready if owner is not None else {}).items():
            ledger.note_ready(key, items)
    # GRPH-2612. Every cluster the divvy returned, before review-unstaffed clusters are
    # dropped from the contention log. A spend-gate return above never got this far: a
    # failed read is not "nobody waited".
    _reservation_waits.observe(clusters.get("clusters") or [])
    total = len(free)
    # GRPH-1832: a review hold nobody is reviewing is a wait for a reviewer, which the
    # unheld-review branch staffs. It still spawns no builder, but it is not contention.
    blocked_all = blocked
    # GRPH-2841: nor is a review cluster that keeps nobody out.
    blocked = [c for c in blocked if not c.get("review_unstaffed") and not _nobody_waits(c)]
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
    # `view="roster"` (GRPH-2301; the client's default since GRPH-2791): this read wants the
    # requeue and nothing else, and every other view builds the whole measured matrix — 371KB
    # of a 382KB reply on the box, which timed the poll out at 45s and exited drains `roster_unreadable`. An older server reads
    # an unknown view as `lean`, so this is no worse there.
    # GRPH-2675: this read fires the offline sweep too, so count what it clears here — the
    # sweep is idempotent and a later watch_tick read would report nothing for the same row.
    note_requeued_offline(wave, supervisor.call("fleet_status", view="roster"))
    if scopes is not None:
        seated = sched.plan(free, scopes, live_n=live_n, max_workers=max_workers,
                            capacity=capacity, live_scopes=live_scopes)
        if seated.bound != "work" or seated.capped:
            key = f"{seated.bound}:{len(seated.chosen)}/{seated.free}:{','.join(seated.capped)}"
            if _drain_bound.changed(key):
                observe.emit("drain_bound", detail=_bound_sentence(seated, capacity))
        else:
            _drain_bound.clear()
        if ledger is not None:
            chosen = {i for c in seated.chosen for i in c.get("items") or []}
            why = "no slot: " + _bound_sentence(seated, capacity)
            ledger.note_divvy({**_held_items(blocked_all),
                               **{i: why for c in free for i in c.get("items") or []
                                  if i not in chosen}})
        return len(seated.chosen)
    need = max(0, min(max_workers - live_n, total))
    if ledger is not None and not need:
        why = f"no slot: max_workers is {max_workers} with {live_n} child(ren) live"
        ledger.note_divvy({**_held_items(blocked_all),
                           **{i: why for c in free for i in c.get("items") or []}})
    return need


def _held_items(blocked: list[dict]) -> dict[str, str]:
    """`{item: "held: ..."}` for every member of a held cluster (GRPH-2816).

    GRPH-3798. A review or maintenance hold names the ready siblings it strips in
    `held_because[].held`; they are ready tickets in scope too, so the cycle's log names
    them and the ticket or seat holding them, not only the cluster's own members.
    """
    out: dict[str, str] = {}
    for cluster in blocked:
        why = "held: " + _waiting([cluster])
        keys = [str(i) for i in cluster.get("items") or []]
        for hold in cluster.get("held_because") or []:
            if isinstance(hold, dict):
                keys.extend(str(k) for k in (hold.get("held") or []) if k)
        for key in keys:
            out.setdefault(key, why)
    return out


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
    raise CapError("cap", f"mint: {last}" if last else "mint budget exhausted") from last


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


# Sibling `until_*` modules refer to each other, so they are imported LAST: every name
# above is bound before a sibling that is still loading asks for it (GRPH-2455).
from .until_notices import CapError, SlotStall, SpawnTransient, transient_spawn_failure
from .until_review import (
    _child_touches, _has_claimed, _lift_stale_review_holds, _offer_merged_for_review,
)
from .until_merge import _in_base_reason
