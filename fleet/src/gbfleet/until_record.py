"""The drain record and the scope it drains (split from `until.py`, GRPH-2455).

A `--prd` / `--line` / `--drain` run reads and keeps its one-scope drain record here
(GRPH-2395), resolves the PRD or line it names, and asks the server whether that scope is
still open. Nothing in this module imports a sibling `until_*` module: the others build on it.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable
from . import deps
from . import cycle_ledger as ledger_mod
from . import drain_outcome as outcome_mod
from . import github_rate
from . import observe
from . import waits as wait_mod
from . import watcher as watcher_mod
from .client import (Graphban, NotPermitted, ObservationRefused, ServerUnreachable, ToolFailed,
                     is_restarting)
from .tiers import TierTable
from . import spend as spend_mod
from .headroom import Headroom
from . import headroom as headroom_mod
from . import scheduler as sched
from .supervisor import Wave

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # annotations only: this base module imports no sibling at run time
    from .until_notices import Report


#: Statuses that still have work a restart might pick up (GRPH-1645). `done` is
#: not one of them: counting it is the scan an idle drain must not do.
_OPEN_STATUSES = ("backlog", "next", "in_progress", "review", "blocked")

#: 4xx-shaped server refusals that will not change this process. Quota is config, not idle.
_CONFIG_CODES = frozenset({
    "forbidden", "not_permitted", "unauthorized", "unauthorised",
    "quota", "revoked", "validation", "role",
})


class ConfigError(RuntimeError):
    """Operator/credential/adapter. Exit 2. Not a cap and not idle."""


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
    #: The failed read `error` names was a restarting server (GRPH-3024).
    restarting: bool = False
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
    #: GRPH-2594. A `--prd` / `--line` run that found its scope in another host's record.
    #: `seat_only` limits seating (clusters and review seats) to those scope keys. Reads,
    #: notices and the merger lease stay on the whole record. `joined_phrase` is
    #: `joined <record>`, said once at start.
    seat_only: frozenset[str] = field(default_factory=frozenset)
    joined: bool = False
    joined_phrase: str = ""
    #: GRPH-2690. The repository the record is pinned to (`drains[].repo`), "" when it is
    #: not pinned. The divvy is asked for that repository's items only.
    repo: str = ""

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
            self.restarting = is_restarting(exc)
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
        self.restarting = False
        self.reads += 1
        self.name = str(record.get("name") or self.ref)
        fresh = [sched.Scope.from_record(row) for row in record.get("scopes") or []
                 if isinstance(row, dict) and row.get("scope")]
        changed = fresh != self.scopes
        self.scopes = fresh
        self.leases = [r for r in record.get("leases") or [] if isinstance(r, dict)]
        self.repo = str(record.get("repo") or "")
        # GRPH-2633. The identity's allowance is shared by every host serving the record:
        # a hold another host posted is this host's wait too, so the gate seeds from the
        # last good read without having to hit the limit itself.
        github_rate.seed_from_record(record.get("github_rate_limits"))
        return changed

    def keys(self, kind: str) -> set[str]:
        return {s.key for s in self.scopes if s.kind == kind}

    def merge_scopes(self, merge_prds: "frozenset[str] | None" = None
                     ) -> tuple[set[str], set[str]]:
        """The `(PRD keys, line keys)` a merger for this record may land (GRPH-2729).

        `merge_prds`, when given, narrows the PRDs to that set: a standing watcher puts every
        opted-in PRD on one record but only the PRDs whose own `watcher_merge` says merge are
        landed — the rest open PRs and stop. None merges every PRD scope, as a plain `--drain
        --merge` run does. Lines are unaffected: the watcher records PRDs, and a line a person
        added keeps the merge choice the run was started with."""
        prds = self.keys("prd")
        if merge_prds is not None:
            prds = prds & set(merge_prds)
        return prds, self.keys("line")

    def watcher_merge_choice(self, planner: Graphban) -> tuple[frozenset[str], tuple[str, ...]]:
        """PRD scopes whose `watcher_merge` is on right now, and the ones this read missed.

        A standing watcher's drain lives as long as the record has work (GRPH-2729), so
        the set named at spawn is not the choice an owner makes later. Each cycle asks
        `get_prd` for every PRD scope. A PRD this read did not answer for is the second
        value, not a member of the first: unread is not an opt-in, and it is not a
        withdrawal. The caller says so and asks again next cycle.
        """
        chosen: set[str] = set()
        unread: list[str] = []
        for key in sorted(self.keys("prd")):
            try:
                got = planner.call("get_prd", prd_id=key) or {}
            except (ToolFailed, NotPermitted, ServerUnreachable):
                unread.append(key)
                continue
            if not isinstance(got, dict):
                unread.append(key)
                continue
            if got.get("watcher_merge"):
                chosen.add(key)
        return frozenset(chosen), tuple(unread)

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
        """(this drain's review rows, everyone else's). An outside item is never this
        drain's (GRPH-3050): only the review watcher staffs it."""
        from .until_review import outside_item
        return ([r for r in rows if self.owns(r) and not outside_item(r)],
                [r for r in rows if not self.owns(r) or outside_item(r)])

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
    #: The held set this run last posted (GRPH-3118), drain-wide: the server keeps one set
    #: per drain, so any scope's post replaces it. None until a post with one landed.
    held: list[dict] | None = None

    def due(self, now: float) -> bool:
        return self.last_check is None or now - self.last_check >= self.every


def _scope_notice(planner: Graphban, drain: "DrainView", key: str,
                  found: "outcome_mod.Outcome", *,
                  on_notice: Callable[[dict], None] | None = None,
                  held: list[dict] | None = None,
                  watch: ScopeWatch | None = None) -> dict | None:
    """Post one scope's outcome, naming the drain. The notice when the server took it as new.

    `held` (GRPH-3118): the drain's held set, as `notify_outcome` sends it for a single-PRD
    drain. None (a stand-in wave with no ledger) sends no field, which the server reads as
    "not reported"; `[]` is a drain that held nothing. A post that landed records it on
    `watch`, so an unchanged set is not posted again.
    """
    open_items = [{"item": i, "reason": why} for i, why in sorted(found.reasons.items())]
    name = drain.name or drain.ref
    extra = {"held": held} if held is not None else {}
    try:
        got = planner.post_drain_notice(prd=key, outcome=found.state, open_items=open_items,
                                        drain=name, **extra)
    except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
        observe.emit("drain_notice_failed", detail=f"{key}: {exc}")
        return None
    if watch is not None and held is not None:
        watch.held = held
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


def _line_held_notice(planner: Graphban, drain: "DrainView", key: str,
                      held: list[dict], watch: ScopeWatch) -> None:
    """Report the drain's held set through a line scope (GRPH-3118). A line never finishes,
    so this posts `working` only, which the server stores as the held set and nothing else:
    no drained or stalled alert."""
    try:
        planner.post_drain_notice(line=key, outcome=outcome_mod.WORKING, open_items=[],
                                  drain=drain.name or drain.ref, held=held)
    except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
        observe.emit("drain_notice_failed", detail=f"{key}: {exc}")
        return
    watch.held = held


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
    ledger = ledger_mod.of(wave)
    if ledger is not None:
        ledger.keep_scopes(s.key for s in drain.scopes)
    # GRPH-3118. The ready tickets this drain held back, sent with every scope notice; None
    # for a stand-in wave that keeps no ledger ("not reported", never "none held"). Read at
    # each post: a scope's read just above it tells the ledger which items are ready.
    held: list[dict] | None = None
    for scope in list(drain.scopes):
        if scope.kind != "prd":
            continue
        key = scope.key
        holds: list[dict] = []
        try:
            items = _prd_open_items(planner, key, holds, ledger=ledger)
        except (NotPermitted, ToolFailed, ServerUnreachable) as exc:
            observe.emit("drain_scope_unread", detail=f"{key}: {exc}")
            continue
        if not items:
            # A scope joins a drain only with tasks (`add_to_drain` refuses gaps), so a listing
            # with no rows at all is a read that said nothing, not a PRD with everything done.
            observe.emit("drain_scope_unread", detail=f"{key}: its item listing was empty")
            continue
        held = ledger.held() if ledger is not None else None
        found = outcome_mod.scope_state(
            items, seated=key in seated, closed=_prd_status(planner, key) == "closed",
            dependency_holds=holds, review_waits=list(wave.review_waits),
            delegate_refused=list(wave.delegate_refused),
            touchpoints_missing=list(wave.touchpoints_missing))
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
            _scope_notice(planner, drain, key, found, on_notice=on_notice, held=held,
                          watch=watch)
            watch.posted[key] = found.state
            continue
        # `working` again only when the held set moved: the server keeps the last one, so an
        # unchanged set is not re-sent, and a changed one does not wait for a state change.
        if found.state == outcome_mod.WORKING and watch.posted.get(key) == found.state \
                and (held is None or held == watch.held):
            continue
        _scope_notice(planner, drain, key, found, on_notice=on_notice, held=held, watch=watch)
        watch.posted[key] = found.state
    # A line scope never leaves and has no outcome, but a drain whose only scope is a line
    # still reports what it held back; with PRD scopes too it resends only a moved set.
    held = ledger.held() if ledger is not None else None
    for scope in drain.scopes:
        if scope.kind == "line" and held is not None and held != watch.held:
            _line_held_notice(planner, drain, scope.key, held, watch)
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

    A scope held by a drain that is NOT this run's own record is joined (GRPH-2594): the
    sentence is `joined <record>`, nothing is taken back (no `add_to_drain` — the server
    keeps a scope in one drain only), and `run` seats that record limited to this scope.
    It does not say to uninstall this unit: the record may be another host's (a second
    host installs its own unit under a new name so the two units do not replace each
    other, GRPH-2553), and then this unit is the one just installed, not an old one.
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
        held = _record_holding(got, key)
        if held:
            if held == own:
                return f"{key} is recorded as drain {held!r}"
            # GRPH-2594. The log line, once per start, in place of the GRPH-2556 sentence.
            return f"joined {held}"
        # GRPH-2960. `add_to_drain` is planner-gated, and on a credential already running a
        # fleet the server refuses an unidentified caller. This runs before `run_until`
        # registers its planner, so the write says who it is here, only when it writes (a
        # reused record costs no roster row). The server still decides the role.
        agent_id = _planner_identity(planner, label="gbfleet until scope record")
        planner.call("add_to_drain", drain=own, scope=key,
                     **({"agent_id": agent_id} if agent_id else {}))
        return f"{key} recorded as drain {own!r}"
    except Exception as exc:  # noqa: BLE001 — a record that cannot be written changes nothing
        return f"no drain record for this run ({exc}); it drains its one scope as before"


def _record_holding(got, key: str) -> str | None:
    """The drain name (or id) whose scopes include `key`, or None when this payload does not."""
    if not isinstance(got, dict):
        return None
    for row in got.get("drains") or []:
        if not isinstance(row, dict):
            continue
        for scope in row.get("scopes") or []:
            if isinstance(scope, dict) and scope.get("scope") == key:
                return str(row.get("name") or row.get("id") or "")
    return None


def foreign_record(planner: Graphban, *, scope: str, own: str = "") -> str | None:
    """The drain that already holds `scope` under a name other than this unit's, or None.

    None means there is no record, the record is this unit's own (the service name, else
    the scope key), the server keeps no drains, or the read failed. A failed read stays
    best-effort: the caller keeps the one-scope run (GRPH-2594). A name is the record
    `run` joins, seating only `scope`.
    """
    try:
        got = planner.call("fleet_status")
    except Exception:  # noqa: BLE001 — an unread record is not a foreign one
        return None
    if not isinstance(got, dict) or "drains" not in got:
        return None
    held = _record_holding(got, scope)
    name = (own or scope).strip()
    if not held or held == name:
        return None
    return held


def record_repo(planner: Graphban, *, scope: str) -> str:
    """The repository pinned on the drain record holding `scope`, else "" (GRPH-2690).

    A project with several repositories runs one drain per repository, and a drain takes
    only its own repository's items. "" (no record, an unpinned one, a server that keeps no
    drains, a failed read) asks for no filter: the run divvies as it did before items
    carried a repository.
    """
    try:
        got = planner.call("fleet_status")
    except Exception:  # noqa: BLE001 — an unread record filters nothing
        return ""
    if not isinstance(got, dict):
        return ""
    held = _record_holding(got, scope)
    if not held:
        return ""
    for row in got.get("drains") or []:
        if isinstance(row, dict) and held in (row.get("name"), row.get("id")):
            return str(row.get("repo") or "")
    return ""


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
    return _planner_identity(planner, label="gbfleet service uninstall")


def _planner_identity(planner: Graphban, *, label: str) -> str:
    """Register as a planner under `label` and return the agent_id, or "" on any failure.

    The record writes (`add_to_drain`, `remove_from_drain`) are planner-gated and refuse an
    unidentified caller on a credential running a fleet (GRPH-2473, GRPH-2960). "" means the
    write is still asked without an id: a key running no fleet accepts it, and a genuine
    refusal comes back from the server with its own reason.
    """
    try:
        payload = planner.call("register_agent", label=label, role_hint="planner")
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


def _prd_open_items(planner: Graphban, prd: str, holds: list[dict] | None = None, *,
                    ledger: "ledger_mod.CycleLedger | None" = None,
                    open_waits: list[str] | None = None,
                    ) -> list[outcome_mod.OpenItem]:
    """The PRD's items as the classifier needs them. Raises when the listing is unread.

    `ledger` is told which reads got no answer, and which items are ready (GRPH-2816). A
    dependency that timed out leaves its item `ready` here, as it always has: the caller that
    decides an exit asks the ledger whether that was read or assumed.

    `open_waits` is the project's open wait ids `_finish` already holds (GRPH-3325). A
    blocker that names one and is absent from this listing (the wait has no `prd_id`) is
    read, and parks its dependent when the read says it is an open person wait. The list
    names `wait:merge` waits too, so being in it parks nothing. None means the caller did
    not bring them; an empty list means it looked and found none.
    """
    try:
        got = planner.call("search_items", prd_id=prd, fields="full", limit=10_000)
    except ServerUnreachable as exc:
        if ledger is not None:
            ledger.scope_unread(prd, "search_items", exc)
        raise
    rows = got.get("results") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        raise ToolFailed("search_items", "error", "PRD listing carried no results list")
    # attach_to_claim parks the work on a separate decision item. Index the open
    # person waits first so the dependent can precede its blocker in the listing.
    # GRPH-3325. The wait's prd_id is whatever its filer passed, so it is often
    # missing from this listing and the dependent stayed unfinished. A blocker the
    # caller's open waits name is read; a listed row is judged by its own row.
    listed_ids: set[str] = set()
    person_wait_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        item_id = str(row["id"])
        listed_ids.add(item_id)
        if _open_person_wait(row):
            person_wait_ids.add(item_id)
    items = []
    unread: list[dict] = []
    person_wait_ids |= _person_waits_outside(
        planner, rows, _ids_in_open_waits(open_waits or []) - listed_ids, unread)
    for row in rows:
        if not isinstance(row, dict):
            continue
        status = str(row.get("status") or "")
        tags = set(row.get("tags") or [])
        item_id = str(row.get("id") or "")
        blocker = str(row.get("blocker") or "")
        blocked_on_person = status == "blocked" and blocker in person_wait_ids
        ready = status == "next" and not row.get("blocker")
        if ready and item_id:
            # GRPH-1942. `blocker` is free text; a dependency link never sets it. An item
            # whose dependency is not done is held, as the server's clusters hold it.
            waiting = _dependencies_not_done(planner, item_id, unread)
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
            blocker=blocker,
            parked=bool(tags & PERSON_WAIT_TAGS) or blocked_on_person,
            missing=_missing_for_build(row) if status != "done" else (),
            held_by=holder,
            ci_red=outcome_mod.ci_red_on_head(row) if status == "review" else ""))
    if ledger is not None:
        ledger.note_unread(f"scope:{prd}", [{**row, "scope": prd} for row in unread])
        ledger.note_ready(prd, (i.id for i in items if i.ready and not i.live
                                and not i.walk and not i.parked))
    return items


#: Typed waits on a person (GRPH-1962). An item carrying one is deliberately parked, so
#: it does not keep a `--prd` drain from exiting `idle`. `wait:merge` waits on a merge,
#: not a person, and is not here.
PERSON_WAIT_TAGS = frozenset(
    f"wait:{kind}" for kind in wait_mod.WAIT_KINDS if kind != "merge")

#: An item key, as `until_merge._ITEM_KEY` matches one. Kept here so this module
#: does not import a sibling `until_*` module.
_ITEM_ID = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


def _open_person_wait(row: dict) -> bool:
    """Whether this row is a blocked item waiting on a person. A `wait:merge` is not."""
    return (row.get("status") == "blocked"
            and watcher_mod.person_wait(row) in PERSON_WAIT_TAGS)


def _ids_in_open_waits(lines: list[str]) -> set[str]:
    """Item ids the open-wait lines `_finish` holds may name as a person wait (GRPH-3325).

    These are candidates, not person waits. `wait_mod.ids` contributes a bare id for
    EVERY wait tag, `wait:merge` included, so a bare id says only "an open wait". A
    refusal that found the wait after the listing contributes `GRPH-1: wait:decision …`.
    A review-wait line names no person-wait tag and a `wait:merge` line is a merge, so
    neither is a candidate. `_person_waits_outside` reads each candidate before it parks
    anything.
    """
    found: set[str] = set()
    for line in lines:
        text = str(line or "").strip()
        if not text or "wait:merge" in text:
            continue
        if _ITEM_ID.fullmatch(text):
            found.add(text)
            continue
        head, _, rest = text.partition(":")
        head = head.strip()
        if _ITEM_ID.fullmatch(head) and any(tag in rest for tag in PERSON_WAIT_TAGS):
            found.add(head)
    return found


def _person_waits_outside(planner: Graphban, rows: list, candidates: set[str],
                          unread: list[dict]) -> set[str]:
    """The `candidates` a read says are open person waits (GRPH-3325).

    `candidates` are open-wait ids outside the PRD listing, so no listed row says what
    kind of wait each is. An unlisted `wait:merge` parked its dependent when the id alone
    was trusted. Each one that a blocked row of this PRD names as its blocker is read
    once, and counts only when the read shows a blocked item carrying a person-wait tag.

    A read that fails parks nothing: the dependent stays unfinished, as it was before
    this read existed. One the server never answered is appended to `unread`, naming the
    dependents, so the exit says the read is missing and not that the work is stuck.
    """
    dependents: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "blocked":
            continue
        blocker = str(row.get("blocker") or "")
        if blocker in candidates:
            dependents.setdefault(blocker, []).append(str(row.get("id") or ""))
    found: set[str] = set()
    for blocker, items in dependents.items():
        try:
            got = planner.call("get_item_details", id=blocker)
        except ServerUnreachable as exc:
            unread.append({"read": f"get_item_details({blocker})",
                           "items": [i for i in items if i], "error": str(exc)})
            continue
        except (ToolFailed, NotPermitted):
            continue
        if isinstance(got, dict) and _open_person_wait(got):
            found.add(blocker)
    return found


def _missing_for_build(row: dict) -> tuple[str, ...]:
    """What the server row says a build lacks. A field the row does not carry is not
    missing: absence is unreported, not empty."""
    missing: list[str] = []
    if "description" in row and "## Acceptance" not in str(row.get("description") or ""):
        missing.append("acceptance")
    if "touchpoints" in row and not row.get("touchpoints"):
        missing.append("touchpoints")
    return tuple(missing)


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


def _dependencies_not_done(planner: Graphban, item_id: str,
                           unread: list[dict] | None = None) -> list[dict]:
    """Dependency rows whose status is not `done`.

    `deps.check` only sees done rows: a done-but-unmerged dependency is the gap
    `blocked_by` cannot see. When `merge.reopen_on_red` moves that row back to next,
    in_progress or review, it drops out of `deps.check`, and an empty absent list is
    not "in base" (GRPH-1605). A failed read is empty — not evidence the work is
    unfinished. A row that does not say its status is not counted: absence is not
    "not done".

    GRPH-2816. Empty is not evidence it is finished either. A read the server never answered
    is appended to `unread` as `{"read", "items", "error"}`. A refusal is an answer, and one
    that repeats for ever (a linked project's item), so it is not.
    """
    def _missed(what: str, exc: BaseException) -> None:
        if unread is not None and isinstance(exc, ServerUnreachable):
            unread.append({"read": f"get_item_details({what})", "items": [item_id],
                           "error": str(exc)})

    try:
        got = planner.call("get_item_details", id=item_id) or {}
    except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
        _missed(item_id, exc)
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
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            _missed(dep_id, exc)
            continue
        status = row.get("status") if isinstance(row, dict) else None
        if not isinstance(status, str) or not status or status == "done":
            continue
        out.append({"id": dep_id, "status": status})
    return out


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


def _split_by_prd(rows: list[dict], prd: str | None,
                  line: str | None = None) -> tuple[list[dict], list[dict]]:
    """(this run's review rows, everyone else's) — GRPH-1188, GRPH-1697. Without `--prd` or
    `--line` every row is this run's, as before. With `--prd`, a row with another `prd_id`, a
    `line_id`, or neither is outside. With `--line`, only the line's own rows are inside."""
    if line or prd:
        # GRPH-3050: a scoped run never staffs an outside item; only the review watcher (a
        # run with no scope) picks one up. Read from the row's own tags, so no call is added.
        from .until_review import outside_item
        beyond = [r for r in rows if outside_item(r)]
        rows = [r for r in rows if not outside_item(r)]
        inside, rest = _split_scoped(rows, prd, line)
        return inside, rest + beyond
    return rows, []


def _split_scoped(rows: list[dict], prd: str | None,
                  line: str | None) -> tuple[list[dict], list[dict]]:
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
