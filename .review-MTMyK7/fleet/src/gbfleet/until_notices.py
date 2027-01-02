"""Notices and stalls for `gbfleet until` (split from `until.py`, GRPH-2455).

The run `Report`, the spawn and capacity errors, slot stalls, the drain's outcome notices,
the fruitless / no-progress backstop, and the sentences that name why a scope is stuck.
"""

from __future__ import annotations

import re
import subprocess
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Collection
from . import cycle_ledger as ledger_mod
from . import drain_outcome as outcome_mod
from . import propose as propose_mod
from . import worktree as wt_mod
from . import observe
from . import waits as wait_mod
from .client import Graphban, NotPermitted, ObservationRefused, ServerUnreachable, ToolFailed
from .state import repo_key, repo_root, state_root
from . import spend as spend_mod
from .supervisor import unreaped as unreaped_of, Wave
from .until_record import _prd_open_items, service_drain

#: GRPH-2426. A pass that spawned children and none of them ever claimed anything delays
#: the next pass's start: this long after the first such pass, doubled for each one in a
#: row, capped. A pass where any child claims anything resets the count.
FRUITLESS_BACKOFF_S = 60.0
FRUITLESS_BACKOFF_MAX_S = 600.0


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
    #: GRPH-3323. `[{item, reason}]` refusals this pass dropped because the item left the
    #: ready set (merged, in review, claimed, blocked). They no longer make the exit a stall,
    #: but the report still says they happened. Empty when none were dropped.
    past_refused: list[dict] = field(default_factory=list)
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
    #: GRPH-2594. `joined <record>` when a `--prd` / `--line` run joined another host's
    #: record. Absent when this run did not join. One value per start, not per cycle.
    joined: str | None = None
    #: GRPH-2428. `{count, stalled, reason, stopped}`: passes in a row that spawned children
    #: and moved nothing, whether that reached the limit (with the reason), and the items
    #: the drain no longer spawns for. None when the run ended before a pass could be
    #: counted (a config refusal, a server error).
    no_progress: dict | None = None
    #: GRPH-2457. `{"items": {item: {stage: seconds}}, "completed": [{item, completed_at,
    #: totals}]}`: the time each touched item spent in each stage since the last pass. None
    #: when the run ended before a pass could be timed.
    #: GRPH-2445. A run that waits between cycles (`until.hold_cycles`) adds `"wakes"`: one
    #: `{by: "event" | "poll", waited, items, ...}` per wait, in order, where `items` is what
    #: the cycle that wake started charged when it ended: the wait and the cycle's own
    #: length (`events.Wake.record` for the rest). Absent on a run that never waits; `[]`
    #: when it could have and no cycle was held.
    stages: dict | None = None
    #: GRPH-2612. Time items waited because a reservation held their cluster, and the paths
    #: they waited on. Always present in `as_json`. `measured: false` is "not looked", not
    #: "nothing waited". None on the dataclass means "read the live recorder".
    reservation_waits: dict | None = None

    def as_json(self) -> dict:
        ledger = ledger_mod.of(self.wave)
        left = ledger.left() if ledger is not None else []
        unread = ledger.unread_rows() if ledger is not None else []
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
            # GRPH-2576. Absent when the drain did not read links. "" means it
            # read and none are gone; the sentence means one filing says gone.
            **({"link_status": self.wave.link_status}
               if self.wave and self.wave.link_status is not None else {}),
            # GRPH-2579. Absent when briefs were not read. [] means they were
            # read and no item waits on a linked project. A sentence names the
            # other project's item.
            **({"cross_project_waits": list(self.wave.cross_project_waits)}
               if self.wave and self.wave.cross_project_waits is not None else {}),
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
            # GRPH-2594. Once per start, the record a `--prd` / `--line` run joined.
            **({"joined": self.joined} if self.joined else {}),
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
            # GRPH-3323. Only when non-empty: refusals dropped because the item is no longer
            # ready to delegate. They are history, not a stall — but the log still says they
            # happened, so a clean exit cannot be read as "nothing was ever refused".
            **({"past_refused": [dict(row) for row in self.past_refused]}
               if self.past_refused else {}),
            # GRPH-2701. Always present. Empty means this pass found no touchpoint that
            # names a directory of this repo and no file in it. A missing key reads as
            # "another repo", which is how a wrong path sat for hours with no notice.
            "touchpoints_missing": [dict(row) for row in (
                self.wave.touchpoints_missing if self.wave else [])],
            # GRPH-2816. Only when non-empty: the reads this cycle got no answer to, with
            # the items each left unread, and the ready items it did not delegate, with why.
            **({"unread": unread} if unread else {}),
            **({"left": left} if left else {}),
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
            # GRPH-2662. Always present. "" means this run saw no usage record that
            # disagreed with its request, not that the ledger was never consulted.
            # A missing key would read the same way, which is how a free sign-in
            # would keep serving a model the drain never named.
            "model_notice": self.wave.model_notice if self.wave else "",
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
        # GRPH-2665. Always present. adapter -> model -> the vendor's reset. Empty means
        # no model was held; a missing key would read as that, including when a limit
        # was what stopped the adapter.
        payload["models_limited"] = (
            outcome_mod.models_limited_view(self.wave.adapters) if self.wave else {})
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
        # GRPH-2457. Only when a pass was timed: absent means this run timed none.
        if self.stages is not None:
            payload["stages"] = dict(self.stages)
        if self.detail:
            payload["detail"] = self.detail
        # GRPH-2612. Always present. A missing key reads as "nothing waited", which is the
        # reading an unmeasured drain must not give. The field, when set, is the snapshot
        # `run` froze; otherwise the live recorder, which is unmeasured until it looks.
        waits = self.reservation_waits
        if waits is None:
            from .until_delegate import reservation_summary
            waits = reservation_summary()
        payload["reservation_waits"] = waits
        return payload


def _prd_stuck(planner: Graphban, prd: str, wave: Wave, waits: list[str],
               ) -> tuple[dict[str, str], list, list[dict]] | None:
    """`(unfinished, items, holds)` for `prd`, or None when the PRD could not be read.

    `unfinished` maps each build item that is neither done nor parked to why it is not
    moving (GRPH-1962). None is not empty: the exit keeps the reason it had.
    """
    holds: list[dict] = []
    try:
        items = _prd_open_items(planner, prd, holds, ledger=ledger_mod.of(wave),
                                open_waits=list(waits))
    except (NotPermitted, ToolFailed, ServerUnreachable):
        return None
    stuck = outcome_mod.unfinished(
        items, dependency_holds=holds,
        review_waits=list(wave.review_waits) + list(waits),
        delegate_refused=list(wave.delegate_refused),
        touchpoints_missing=list(wave.touchpoints_missing))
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
            review_waits=list(wave.review_waits),
            delegate_refused=list(wave.delegate_refused),
            touchpoints_missing=list(wave.touchpoints_missing))
        open_items = [{"item": i, "reason": why} for i, why in sorted(found.reasons.items())]
        # GRPH-2935. The ready tickets this cycle held back, and why. Absent for a stand-in
        # wave that keeps no ledger: the server then reads "not reported", not "none".
        ledger = ledger_mod.of(wave)
        extra = {"held": ledger.held()} if ledger is not None else {}
        got = planner.post_drain_notice(prd=prd, outcome=found.state, open_items=open_items,
                                        **extra)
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


def notify_spent_account(planner: Graphban, wave: Wave, prd: str | None, items: list[str], *,
                         on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """One notice that spent vendor accounts stopped the drain's work (GRPH-3357).

    Each waiting item carries the vendor and its own words, reset text included, so the
    text is the same every cycle: the server (a PRD run) or the service's last recorded
    notice (a `--line` / `--drain` run) then sends it once, not once per restart.
    """
    if not wave.vendor_out:
        return None
    spent = "; ".join(f"{name} is out of quota: {words}"
                      for name, words in sorted(wave.vendor_out.items()))
    open_items = [{"item": item, "reason": f"waiting: {spent}"}
                  for item in sorted(items) or ["adapter"]]
    drain = service_drain(prd)
    if prd:
        try:
            got = planner.post_drain_notice(prd=prd, outcome=outcome_mod.STALLED,
                                            open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            observe.emit("drain_notice_failed", detail=str(exc))
            return None
        if not got.get("changed"):
            return None
    elif drain is not None:
        from . import service as service_mod

        last = service_mod.last_notice(drain["service"]) or {}
        if last.get("outcome") == outcome_mod.STALLED and last.get("open") == open_items:
            return None
    notice = {"prd": prd or None, "outcome": outcome_mod.STALLED, "open": open_items,
              "reason": spent, "sent_at": datetime.now(timezone.utc).isoformat()}
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    return notice


def rate_limit_text(events) -> str:
    """The sentence a drain posts for its active GitHub holds (GRPH-2633): one clause per
    identity, naming the limit and the reset. Empty when nothing holds — the reset passed.
    The limit is capitalised as the hosts view capitalises it: GitHub's GraphQL limit."""
    parts = []
    for ev in events:
        reset = (ev.reset_at.strftime("%Y-%m-%dT%H:%M:%SZ") if ev.reset_at
                 else "the reset could not be read")
        label = {"graphql": "GraphQL", "rest": "REST"}.get(ev.limit, ev.limit)
        parts.append(f"waiting on GitHub's {label} limit for {ev.identity} until {reset}")
    return "; ".join(parts)


def notify_rate_limit(planner: Graphban, drain: str, *,
                      posted: str | None = None) -> str | None:
    """Post this drain's GitHub rate-limit wait once per change (GRPH-2633).

    `posted` is the last text this run landed (None: never posted). The same text is not
    posted again; when the reset passes, the empty text clears the notice. A failed post
    returns `posted` unchanged, so the next cycle retries. No item status is written.
    Returns the new `posted` value.
    """
    from . import github_rate
    if not drain:
        return posted
    text = rate_limit_text(github_rate.active())
    if text == (posted or ""):
        return posted
    post = getattr(planner, "post_drain_notice", None)
    if not callable(post):
        return posted
    try:
        post(outcome="rate_limit", drain=drain, text=text)
    except Exception as exc:  # noqa: BLE001 — an unread notice is posted next cycle
        observe.emit("wait", item="", kind="rate_limit_notice",
                     detail=f"rate-limit notice not posted: {exc}")
        return posted
    return text


#: How long an unchanged set of local wave branches is trusted before the prune asks again.
#: The answer only moves when a branch moves or a PR changes state; this bounds the second.
PRUNE_RECHECK_SECONDS = 600.0
#: How many PRs the prune reads. Older merged heads are kept as unique, never deleted.
PRUNE_PR_LIMIT = 1000


def _wave_prs(repo: Path) -> list[dict] | None:
    """Every PR's state and head, or None when `gh` cannot answer (GRPH-2234).

    None is "unknown", and the prune then deletes nothing: an unread listing is not
    "no open PR". Read over conditional REST (GRPH-2635): a 304 reuses the rows this
    run already has and spends no GraphQL points and no REST quota.
    """
    from . import github_budget, github_rate, github_token

    def _run(argv, timeout=120.0):
        # GRPH-2633. The listing is a conditional REST read (GRPH-2635), so it draws on
        # the REST core quota: a spent REST budget is not asked again before the reset.
        # The gate's answer reads as the same limit, so this is an unread listing — the
        # prune deletes nothing.
        refused = github_token.refused_gh(argv[1:])
        if refused is not None:
            return refused  # GRPH-2874: unread, never read as the person
        blocked = github_rate.gate(repo, limit="rest")
        if blocked is not None:
            return blocked
        done = subprocess.run(
            argv, cwd=str(repo), capture_output=True, text=True, timeout=timeout,
            env=github_token.env())
        github_rate.note(done, repo=repo)
        github_budget.note_call(argv)
        github_budget.note_result(done)
        return done

    try:
        rows, _line = github_budget.listing(
            repo, "all", "state,headRefName,headRefOid", PRUNE_PR_LIMIT, run=_run)
    except (OSError, subprocess.SubprocessError):
        return None
    return rows


def notify_worktree_unavailable(planner: Graphban, *, item: str, path: str,
                                prd: str | None = None,
                                on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """One drain notice when a spawn cannot get a worktree (GRPH-2679).

    The notice names the item and the path. A line drain has no PRD to post
    against; the service record and `on_notice` still carry it. The same text
    posted again changes nothing.
    """
    reason = f"no worktree: {path}"
    open_items = [{"item": item or "adapter", "reason": reason}]
    if prd:
        try:
            got = planner.post_drain_notice(prd=prd, outcome=outcome_mod.STALLED,
                                            open_items=open_items)
        except (NotPermitted, ToolFailed, ServerUnreachable, ObservationRefused) as exc:
            observe.emit("drain_notice_failed", detail=str(exc))
            return None
        if not got.get("changed"):
            return None
    notice = {"prd": prd or None, "outcome": outcome_mod.STALLED, "open": open_items,
              "reason": reason, "item": item, "path": str(path),
              "sent_at": datetime.now(timezone.utc).isoformat()}
    drain = service_drain(prd)
    if drain is not None:
        from . import service as service_mod

        last = service_mod.last_notice(drain["service"]) or {}
        if (not prd and last.get("outcome") == outcome_mod.STALLED
                and last.get("open") == open_items):
            return None
        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    observe.emit("worktree_unavailable", item=item or "", path=str(path), detail=reason)
    return notice


def _live_worktree_paths(children) -> list[Path]:
    """Checkouts a running child holds. An exited child holds nothing."""
    paths: list[Path] = []
    for child in children or []:
        if not getattr(child, "running", False):
            continue
        path = getattr(child, "worktree", None)
        if path:
            paths.append(Path(path))
    return paths


def _prune_wave_slots(wave, repo: Path, wave_name: str, base: str, state: dict,
                      *, prs: Callable[[Path], list[dict] | None] = _wave_prs,
                      clock: Callable[[], float] = time.monotonic,
                      leases=None, children=None,
                      done_items: Collection[str] | None = None,
                      done_of: Callable[[], Collection[str] | tuple] | None = None,
                      finished_branches: Collection[str] | None = None):
    """Delete this wave's spent local branches at the start of a cycle (GRPH-2234).

    The rules are `wt_mod.prune_wave_branches`. Here is only when to ask: not when the
    wave has no local slot branch, and not again while the set of branches and tips is
    unchanged and was asked about less than PRUNE_RECHECK_SECONDS ago. One `branch_prune` event per run,
    with the count removed and each kept branch's reason. A failure is logged, never
    raised: a prune that cannot run must not stop the drain.

    `leases` is the drain record's lease rows (`fleet_status.drains[].leases`), every
    host and every scope. A live row's branch is kept. None is "this run has no record".

    Before the branch delete, a checkout is removed when no running child holds it
    and its item is done or its lease has lapsed (GRPH-2679). The item is the
    lease row, or — once that row is gone — the branch's item record and the seat
    instruction in the checkout. The branch is kept when it still has commits the
    trunk does not. A dirty checkout is left and named on the `branch_prune`
    event. `done_items` is the done set; `finished_branches` is branches whose
    recorded items are all done. `done_of` is asked only when this cycle actually
    prunes, so a skipped cycle does not read the ledger. It may return the done
    set, or `(done ids, finished branches)` from one read. An unread answer is
    not "every item is done".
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
        recorded = finished_branches
        if done_items is None and done_of is not None:
            try:
                got = done_of()
            except Exception:  # noqa: BLE001 — unread is not "every item is done"
                got = ()
            # One ledger read returns the done ids and the branches they record.
            # A bare set is the ids alone, which removes nothing the lease does not.
            if (isinstance(got, tuple) and len(got) == 2
                    and not isinstance(got[0], (str, bytes))):
                done_items, recorded = got
            else:
                done_items = got
        # GRPH-2679. Drop finished checkouts first, so a branch whose only keeper
        # was the worktree can then be judged by the branch rules. A dirty checkout
        # and one a live child holds stay, and the event names the dirty ones.
        # `recorded` is the item's branch, not the lease: the lease row is gone
        # by the time a finished child is pruned.
        released = wt_mod.release_finished_worktrees(
            repo, wave_name, leases=leases, done_items=done_items,
            live_paths=_live_worktree_paths(children),
            finished_branches=recorded)
        # GRPH-2597. The record's live leases, not this host's own. Dropping `leased`
        # here deletes a branch another host is building, including one on a scope
        # this host does not seat.
        pruned = wt_mod.prune_wave_branches(
            repo, wave_name, base, prs(repo),
            leased=wt_mod.live_lease_branches(leases))
        for name in released.dirty:
            pruned.kept[name] = wt_mod.KEPT_DIRTY
        for name in released.held:
            pruned.kept[name] = wt_mod.KEPT_LIVE
        pruned.worktrees_removed = list(released.removed)
        pruned.left_dirty = list(released.dirty)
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
        dirty=list(pruned.left_dirty),
        worktrees_removed=list(pruned.worktrees_removed),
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
                 "reason": item_stall_reason(stall, item)}
        if row is not None:
            _write_no_progress_blocker(planner, item, entry)
        stopped[item] = entry
    return stopped


def refusal_subject(line: str) -> str:
    """The item a refusal line is about: its leading `<item>:` (after an optional
    `review-needs-person: `), or "" for a line that names no item first (GRPH-2487)."""
    m = _ITEM_LINE.match(" ".join(str(line or "").split()))
    return m.group(1) if m else ""


def refusals_about(item: str, refusals) -> list[str]:
    """Only the refusal lines about `item` (GRPH-2487). A refusal recorded for another item
    in the same pass is never one of them, nor is a line that names no item."""
    return [r for r in refusals or [] if refusal_subject(r) == item]


def item_stall_reason(stall: dict, item: str) -> str:
    """The stall's sentence for one item: its count and spend, and only what the children
    were told about that item (GRPH-2487).

    The stall's own `reason` quotes every item's refusals. Written onto each item's blocker,
    GRPH-2408 carried "the children were told: GRPH-2432: bound_seat_refused (reach)", a
    refusal of a different item, and read as a person-only step.
    """
    return outcome_mod.no_progress_reason(
        {**stall, "refusals": refusals_about(item, stall.get("refusals"))})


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
        # GRPH-2487. The backstop's own blocker is the stop, not something a child was told.
        own_hold = no_progress_hold(row)
        for why in (review_refusal(row), "" if own_hold else review_needs_person(row),
                    _latest_refusal(row)):
            if why:
                # GRPH-2499: a `review_refused: <id>: ...` refusal already names its item.
                add(why if why.startswith(f"{REVIEW_REFUSED}: ") else f"{item}: {why}")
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
        # `review_refusal` reads each row's unfinished dependencies.
        blockers = ReviewBlockers(planner)
        rows = {item: blockers.onto(row) for item in items
                if (row := _details(planner, item)) is not None}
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


# ---- GRPH-2457: stage timings ----
#
# `drain_outcome.note_stages` is the arithmetic; this reads the rows a pass touched, keeps
# the record between `until` processes (one per repository and scope, beside the
# no-progress record) and mirrors the last completed item for `gbfleet service status`.

_ITEM_LINE = re.compile(r"^(?:" + re.escape(outcome_mod.NEEDS_PERSON) + r")?([A-Za-z]+-\d+):")


def stage_timings_path(repo: Path | str, state: Path | str | None = None, *,
                       scope: str = "") -> Path:
    """Where the stage-timings record for this repository and scope persists."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(scope or "")) or "all"
    if state:
        return Path(state) / f"stage-timings.{tag}.json"
    return state_root() / f"{repo_key(repo_root(repo))}.stage-timings.{tag}.json"


def reservation_waits_path(repo: Path | str, state: Path | str | None = None, *,
                           scope: str = "") -> Path:
    """Where this drain's open reservation waits persist, beside the stage record (GRPH-2612)."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(scope or "")) or "all"
    if state:
        return Path(state) / f"reservation-waits.{tag}.json"
    return state_root() / f"{repo_key(repo_root(repo))}.reservation-waits.{tag}.json"


def _pass_items(wave: Wave, progress: dict, record: dict) -> list[str]:
    """The items a pass touched: spawned for, merged or waited on, plus every item the record
    tracks in a stage (an item waiting on CI or a reviewer is touched by nobody, and its wait
    is exactly what has to be measured). A parked item is read again only when the pass
    touches it: nothing is charged while it is parked, so there is nothing to read it for."""
    found = set((progress.get("items") or {}).keys())
    found.update(str(k) for k in (getattr(wave, "merged", None) or {}))
    for line in [*(getattr(wave, "review_waits", None) or []),
                 *(getattr(wave, "merge_pending", None) or [])]:
        m = _ITEM_LINE.match(str(line or ""))
        if m:
            found.add(m.group(1))
    found.update(item for item, entry in (record.get("items") or {}).items()
                 if isinstance(entry, dict) and entry.get("stage") in outcome_mod.STAGES)
    return sorted(i for i in found if i)


def _merge_candidate(row: dict) -> bool:
    """Whether a merger would take this `done` row up: the same two facts `Merger` asks of a
    row before it watches it (a `fleet.sign_off` naming a commit, and a PR to merge)."""
    return bool(propose_mod.reviewed_commit(row) and propose_mod.pr_selector(row))


def time_stages(planner: Graphban, wave: Wave, path: Path, progress: dict, *,
                merging: Collection[str] | None = None,
                clock: Callable[[], float] = time.time) -> dict:
    """Read each touched item once, charge the time since the last pass to its stages, and
    persist. Returns `{"items": {item: {stage: seconds}}, "completed": [...]}` for the
    summary. Best effort: a row that cannot be read is skipped this pass (its span is charged
    on the next read), and a record that cannot be written costs the measurement, never the
    run.

    `merging`: the items this drain's merger is still watching, or None when the drain has
    no working merger. A `done` item is waiting to merge only while a merger here can still
    end the wait: it is watched, or it is a merge candidate this pass's merger gave no final
    answer on. Any other `done` item ends at `done` (`DONE_UNMERGED`), and one whose merge
    landed by any route (merged this pass, or a merge receipt on the row) is complete.
    """
    try:
        record = json.loads(path.read_text())
        record = record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        record = {}
    tracked = record.get("items") if isinstance(record.get("items"), dict) else {}
    verdicts = getattr(wave, "merged", None) or {}
    seen: dict[str, str] = {}
    rows: dict[str, dict] = {}
    landed: dict[str, str] = {}
    unread = 0
    for item in _pass_items(wave, progress, record):
        got = verdicts.get(item)
        if getattr(got, "ok", False):
            # Merged this pass. The row could add nothing, so it is not read. An item
            # signed off and merged between two passes was never read `done`, so the
            # verdict the merger already holds is its acceptance: the PR it merged.
            seen[item] = outcome_mod.COMPLETE
            landed[item] = str(getattr(got, "url", "") or "")
            continue
        try:
            row = _details(planner, item)
        except Exception as exc:  # noqa: BLE001 - a measurement never ends the run
            observe.emit("stage_timings_unread", item=item, detail=str(exc))
            row = None
        if row is None:
            unread += 1
            continue
        rows[item] = row
        waits = merging is not None and (
            item in merging
            or (_merge_candidate(row) and not getattr(got, "final", False)))
        stage = outcome_mod.stage_of(
            row, merged=bool(propose_mod.merge_receipt(row)), merging=waits)
        if stage in outcome_mod.STAGES or item in tracked:
            seen[item] = stage
    # No extra item or forge reads. The cycle already narrowed ready candidates to
    # this PRD, line or drain. A joined host sees only the scopes it seats.
    cycle = ledger_mod.of(wave)
    project = getattr(planner, "project_id", "")
    verification = None
    if project and cycle is not None:
        scopes = set(cycle.ready) if cycle.only is None else set(cycle.only)
        groups = [ids for key, ids in cycle.ready.items() if key in scopes]
        missing = cycle.unread_rows()
        verification = {
            "project_id": project, "unread": unread + len(missing),
            "ready": sorted(set().union(*groups)) if groups and not missing else None,
            "rows": {i: row for i, row in rows.items()
                     if row.get("project_id") == project and (
                         not scopes or row.get("prd_id") in scopes or row.get("line_id") in scopes)},
            # No row to scope by: the merger takes this run's scopes and what holds them.
            "merged": {i: url for i, url in landed.items() if url},
        }
    new, this_pass, completed = outcome_mod.note_stages(
        record, seen, clock(), verification=verification)
    if "verification" in new:
        # An idle cycle must keep the no-write shortcut below.
        observe.emit("verification_cycle", **new.pop("verification"))
    if new != record:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(new))
        except OSError as exc:
            observe.emit("stage_timings_unrecorded", detail=str(exc))
    if completed:
        drain = service_drain()
        if drain is not None:
            from . import service as service_mod

            service_mod.record_stage_totals(drain["service"], completed[-1])
    return {"items": this_pass, "completed": completed}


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


# ---- GRPH-2619: a line or shared drain that keeps exiting without progress tells a person ----
#
# The no-progress backstop above counts PASSES that spawned children and moved nothing. A run
# that exits `stall` (or `server_unreachable`, `config`, ...) before it seats anything never
# counts a pass, and a `--line` / `--drain` run has no PRD for `notify_outcome` to post against
# — so a service restarting a dead drain every 15 minutes said nothing for hours (GRPH-2614).
# This counts the run EXITS themselves, one record per repository and scope, and raises one
# notice through the channels a drain without a PRD has: the service record (`gbfleet service
# status`) and the `--on-notify` hook, as `notify_adapter_dead` does.

#: Exit reasons that count as a non-progress failure of a line or shared drain run. Limit
#: exits (`cap`, `vendor_limit`, `spend_cap`, `budget`) are the operator's own stated stops,
#: and `waiting` / `merge-pending` are waits, not failures: none of them counts.
STALL_EXIT_REASONS = frozenset({
    "stall", "stalled", "server_unreachable", "server_error", "config",
    "handoff-failed", "roster_unreadable", "receipts",
})

#: Consecutive failing runs before the one notice. A single stall followed by a healthy run
#: posts nothing: services restart through transient failures all the time.
STALL_EXIT_AFTER = 2


def stall_exits_path(repo: Path | str, state: Path | str | None = None, *,
                     scope: str = "") -> Path:
    """Where the consecutive stall-exit count for this repository and scope persists."""
    tag = re.sub(r"[^A-Za-z0-9_.-]", "_", str(scope or "")) or "all"
    if state:
        return Path(state) / f"stall-exits.{tag}.json"
    return state_root() / f"{repo_key(repo_root(repo))}.stall-exits.{tag}.json"


def stall_exits_record(path: Path) -> dict:
    """The persisted record; `{}` for a missing or unreadable one."""
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def _save_stall_exits(path: Path, record: dict) -> None:
    """Persist the count. Best effort: an unwritable record costs the notice, never the run."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
    except OSError as exc:
        observe.emit("stall_exits_unrecorded", detail=str(exc))


def note_stall_exit(report: Report, *, name: str, kind: str, scope: str,
                    repo: Path | str, state: Path | str | None = None,
                    on_notice: Callable[[dict], None] | None = None) -> dict | None:
    """Count this run's exit for a `--line` or `--drain` drain; one notice after two in a row.

    `name` is the line id or the drain record's name, `kind` is "line" or "drain", `scope`
    keys the persisted count (the operator's flag, stable across runs). A run that seated
    work (spawned or minted) or exited idle is progress: it resets the count, and a notice
    already raised is cleared with a `working` record. A failing exit adds one; at
    `STALL_EXIT_AFTER` one notice goes out naming the drain, the reason, the detail (the
    stuck frame, once GRPH-2617 records it) and how long the streak has run. Later failing
    runs of the same streak post nothing. Any other exit (a cap, a wait) leaves the count
    as it is. Returns the stalled notice when one was posted, else None.

    The record persists between processes because a service starts a new one every pass.
    """
    path = stall_exits_path(repo, state, scope=scope)
    record = stall_exits_record(path)
    if report.spawned or report.minted or report.reason in ("idle", "idle-with-waits"):
        if not record:
            return None
        _save_stall_exits(path, {})
        if not record.get("noticed"):
            return None
        cleared = {"prd": None, "drain": name, "kind": kind, "outcome": outcome_mod.WORKING,
                   "open": [], "reason": f"{name} is moving again ({report.reason})",
                   "sent_at": datetime.now(timezone.utc).isoformat()}
        drain = service_drain()
        if drain is not None:
            from . import service as service_mod

            service_mod.record_notice(drain["service"], cleared)  # supersedes the stall
        observe.emit("stall_exits_cleared", detail=cleared["reason"])
        return None
    if report.reason not in STALL_EXIT_REASONS:
        return None
    now = datetime.now(timezone.utc)
    count = int(record.get("count") or 0) + 1
    first_at = str(record.get("first_at") or "") or now.isoformat()
    try:
        stalled_for = max(0, int((now - datetime.fromisoformat(first_at)).total_seconds()))
    except ValueError:
        stalled_for = 0
    new = {"count": count, "reason": report.reason, "first_at": first_at,
           "noticed": bool(record.get("noticed"))}
    if count < STALL_EXIT_AFTER or new["noticed"]:
        _save_stall_exits(path, new)
        return None
    why = f"{count} consecutive runs exited {report.reason}"
    if stalled_for:
        why += f" over {stalled_for}s"
    if report.detail:
        why += f": {report.detail}"
    notice = {"prd": None, "drain": name, "kind": kind, "outcome": outcome_mod.STALLED,
              "open": [{"item": name, "reason": why}],
              "reason": report.reason, "detail": report.detail,
              "since": first_at, "stalled_for": stalled_for, "count": count,
              "sent_at": now.isoformat()}
    new["noticed"] = True
    _save_stall_exits(path, new)
    drain = service_drain()
    if drain is not None:
        from . import service as service_mod

        service_mod.record_notice(drain["service"], notice)
    if on_notice is not None:
        try:
            on_notice(notice)
        except Exception as exc:  # noqa: BLE001 - a hook never stops the drain
            observe.emit("drain_notice_hook_failed", detail=str(exc))
    observe.emit("stall_exits_stalled", detail=why)
    return notice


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


# Sibling `until_*` modules refer to each other, so they are imported LAST: every name
# above is bound before a sibling that is still loading asks for it (GRPH-2455).
from .until_review import (ReviewBlockers, no_progress_hold, review_needs_person, review_refusal,
                           REVIEW_REFUSED)
from .until_merge import _latest_refusal
