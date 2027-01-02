"""Agents as first-class, and the one clock that governs them (PRD-17 / GRPH-331).

Nothing counted agents before this. `agent_id` was a self-declared string defaulting to the
API key's name, so three terminals sharing a key were **one agent** to the server: nothing
could assign roles between them, nothing could stop one signing off its own work, and the
roster's basic question — who is out there — had no answer at all.

This module owns the derived vocabulary that the registry, the divvy and the Fleet view all
read. It deliberately holds no endpoints: GRPH-331 is the data model, and D1/D2/D3 build on
top of it.
"""
# area: fleet
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Sequence
from typing import NoReturn
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session, object_session

from app.models import Agent, ApiKey, AreaReservation, Enrolment, Item, Project
from app.services import harness as harness_svc
from app.services import items as items_svc
from app.services import keys as keys_svc
from app.services.items import DEFAULT_LEASE_SECONDS

# The two roles, in the order a fleet fills them. `worker` is the default because a lone
# agent that registered without a hint should be able to do work rather than wait to be told.
# `reviewer` merged into `worker` in S3 (PRD-39): a worker now claims, builds, AND reviews.
ROLES = ("planner", "worker")
DEFAULT_ROLE = "worker"


def published_box_channel() -> str:
    """The channel agents and tools install for (GRPH-2625).

    Callers look this up at call time (`fleet.published_box_channel()`), so a later
    choice — GRPH-2624, or a test — is what the reply says. The choice itself is
    `instance_update.box_channel`. A value that is not Stable or Beta is published
    as unknown: a typo must not go out as the Stable default.
    """
    from app.services.instance_update import (
        CHANNEL_BETA,
        CHANNEL_STABLE,
        CHANNEL_UNKNOWN,
        box_channel,
    )

    chosen = box_channel()
    if chosen in (CHANNEL_STABLE, CHANNEL_BETA):
        return chosen
    return CHANNEL_UNKNOWN

#: One company, one spelling, for COMPARISON (GRPH-1090; the grok half was
#: GRPH-1120). The matrix row says the company (`xai`, `anthropic`, `google`,
#: `alibaba`, `deepseek`, `cursor`, `openai`). A child that copies the adapter
#: name (`grok`, `claude`, `agy`, `qwen-code`, `dsh`, `cursor-agent`, `codex`)
#: writes the other. Grok's enumerated model ids (`grok-4.7`) are a third
#: spelling of xAI and the only model-id fold: a string this map has not seen is
#: not a company.
#: Registration does NOT store this fold for any name but grok. Harness
#: recommendation rows are keyed by the raw adapter string the caller declared
#: (`claude`, `qwen-code`). Rewriting those onto the company spelling makes the
#: cell miss the resolution's harness and the cards come back empty. `grok` is
#: stored as `xai` because measured cells are already keyed by `xai`.
#: The fleet package holds the same comparison map on each adapter's `vendor`
#: and `adapters.canonical_vendor`. This service cannot import it (PRD-22 D-e).
#: A new pair is an entry in both, or the seat and the gate disagree again.
_CANONICAL_VENDOR = {
    "grok": "xai",
    "xai": "xai",
    "claude": "anthropic",
    "anthropic": "anthropic",
    "agy": "google",
    "google": "google",
    "qwen-code": "alibaba",
    "alibaba": "alibaba",
    "dsh": "deepseek",
    "deepseek": "deepseek",
    "cursor-agent": "cursor",
    "cursor": "cursor",
    "codex": "openai",
    "openai": "openai",
    "gbagent": "gbagent",
}


#: agy's packaged model ids (GRPH-2295). agy 1.5.25 lists only
#: `gemini-4-hydrogen-{low,medium,high,xhigh}` and the matrix names two of them,
#: so a child that declares the model id as its vendor is Google. Only this
#: family is folded: `gemini-` alone has not been seen as a vendor string.
_GOOGLE_MODEL_PREFIXES = ("gemini-4-hydrogen-",)


def canonical_vendor(vendor: str) -> str:
    """The company spelling of `vendor`, or `vendor` itself when it is not an alias.

    Adapter names fold onto the company the matrix already records (`claude` is
    `anthropic`, `grok` is `xai`, and the rest of `_CANONICAL_VENDOR`). A grok
    model id used as a vendor (`grok-4.7`) is xAI too, and an agy model id
    (`gemini-4-hydrogen-high`) is Google (GRPH-2295). An empty string and
    `undeclared` stay as they are: two unknowns are not one vendor, and a missing
    field must not become a company. Any other spelling is returned unchanged —
    this is not a guess about vendors the ledger has not seen twice.
    """
    if not isinstance(vendor, str):
        return vendor
    key = vendor.strip().lower()
    if not key or key == "undeclared":
        return vendor
    if key.startswith("grok-"):
        return "xai"
    if key.startswith(_GOOGLE_MODEL_PREFIXES):
        return "google"
    return _CANONICAL_VENDOR.get(key, vendor)


def recorded_vendor(vendor: str) -> str:
    """The vendor a registration stores. Not the comparison spelling.

    `grok`, `xai`, and a grok model id become `xai` (GRPH-1120). Measured cells
    and the matrix are already keyed by `xai`; storing the adapter name would
    split those rows.

    Every other spelling is stored as given. `canonical_vendor` still treats
    `claude` and `anthropic` as one company when a predicate compares them, but
    writing that fold onto the row changes the key harness cards join on
    (`qwen-code:`, `claude:sonnet`) and those cards come back empty (GRPH-1090).
    """
    if not isinstance(vendor, str):
        return vendor
    key = vendor.strip().lower()
    if not key or key == "undeclared":
        return vendor
    if key == "grok" or key == "xai" or key.startswith("grok-"):
        return "xai"
    return vendor


def _canonicalize_recorded_capabilities(capabilities: dict | None) -> dict:
    """The capabilities a registration stores. Only the grok spelling collapses."""
    caps = dict(capabilities or {})
    vendor = caps.get("vendor")
    if isinstance(vendor, str) and vendor.strip():
        caps["vendor"] = recorded_vendor(vendor)
    return caps


def _resolve_stored_role(role: str) -> str:
    """Map a stored `"reviewer"` to `"worker"` on read (S3 / PRD-39 D-b).

    No migration rewrites `api_keys.roles` or `enrolments.role`: a rewrite has no inverse,
    and resolving on read makes rollback restore the old behaviour exactly. A key stored as
    `["reviewer"]` resolves to exactly `("worker",)` — asserted explicitly, never "not empty",
    because the fallthrough for an empty tuple is "all roles" and that is a silent widening.
    """
    if role == "reviewer":
        return "worker"
    return role

# The fourth posture, and NOT a role: an agent doing everything, because nobody else is here.
#
# Graphban has two deployments and they are both first-class. The DEFAULT is a single dev with
# one agent — this session's shape — where the human is the reviewer and no server-side gate
# applies. The POWER-USER posture is a fleet, where roles are specialised and the server
# arbitrates between them. One substrate, two ways to hold it.
#
# Before this existed, registering made you strictly WORSE off: an all-in-one agent that called
# `register_agent` was labelled `worker` by default and the D2 ceiling then refused it
# `status: done` — so the correct move for a solo agent was to skip registration, which is
# also the move that hides it from the roster. The incentive pointed exactly the wrong way.
ALL_IN_ONE = "all-in-one"

# ---- who is calling -------------------------------------------------------------------------
#
# Every fleet tool that stamps a name onto a row resolves it the same way: the `agent_id` the
# caller sent, or — in the single-agent posture, where nobody has registered — the CREDENTIAL.
# That fallback is deliberate and predates PRD-17: a solo agent must be able to work without
# registering. What it lacked was a mark. `items.reviewed_by` could hold an agent id or an API
# key's name with nothing to tell them apart, and on 2026-08-21 four items were signed off by
# `wave-refetch-2` — the label on a key minted for an unrelated probe — which reads in the
# ledger and the UI exactly like an agent that reviewed them. Nobody could have said otherwise
# from the row (GRPH-437).
#
# `key:` is that mark. It is applied in ONE place because consistency is load-bearing rather
# than cosmetic: the self-review ban is `item.built_by == agent_id`, and both sides get their
# value from here. Prefixing where work is claimed but not where it is signed off would make
# the two sides of that comparison stop matching, and the ban would pass silently — which is a
# worse bug than the one being fixed.
CREDENTIAL_PREFIX = "key:"


def caller_identity(agent_id: str | None, api_key) -> str:
    """The name to stamp on a row for this call.

    A registered agent's id is used as-is. Everything else is the credential itself, marked so
    a reader can tell which of the two they are looking at.
    """
    if agent_id:
        return agent_id
    return f"{CREDENTIAL_PREFIX}{getattr(api_key, 'name', None) or getattr(api_key, 'id', '')}"


class NotYourAgent(Exception):
    """The caller named an agent that is not on its credential."""


def minter_for(db: Session, agent_id: str, api_key) -> str:
    """Resolve a self-declared `agent_id` to a minter, refusing one that is not yours.

    `caller_identity` takes the id as given, which is right for stamping provenance on a
    row: a wrong name there is a bad record, recoverable. It is NOT right for scoping a
    destructive call. §6 says `retire_wave` "cannot reach another planner's seats", and
    a self-declared id makes that a promise rather than a property.

    So this checks the named agent is on the calling credential. **Say exactly what that
    buys and no more**: agents provisioned by one planner share its credential by
    design (PRD-19 — one credential, many seats, which is the whole point), so this
    stops a DIFFERENT credential's planner and does not separate siblings on the same
    one. Between those, the role gate is what remains. That is a coordination scope, not
    an authorization boundary, and PRD-22 D-k is explicit there is no security boundary
    here to begin with.
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise NotYourAgent(f"no registered agent {agent_id!r}")
    key_id = getattr(api_key, "id", None)
    if key_id and agent.api_key_id and agent.api_key_id != key_id:
        raise NotYourAgent(
            f"agent {agent_id!r} was registered on a different credential; you can only "
            "retire seats you minted"
        )
    return agent.id


def is_credential(identity: str | None) -> bool:
    """Was this row stamped by a credential rather than by a registered agent?

    The question the ledger could not answer before: a `reviewed_by` that nobody can attribute
    to an agent is a weaker record than one that can, and the difference should be visible
    rather than inferred from whether the string happens to look like an agent id.
    """
    return bool(identity) and identity.startswith(CREDENTIAL_PREFIX)

# Recorded on a credential when all-in-one was CHOSEN, as opposed to a key that simply never
# set roles. Both resolve to all three, so without this the two are indistinguishable and a
# client-supplied `role_hint` can silently narrow a posture a human picked in the UI.
POSTURE_SINGLE = "single"

# How long a seat is redeemable. Thirty minutes is long enough to paste a prompt into four
# terminals and short enough that a code in a transcript is worth little by the time anyone
# reads it. Deliberately NOT bound to a credential or an IP as well: single-use already binds
# a seat to exactly one redemption, so binding would only break a seat whose agent moved
# machines — two mechanisms enforcing one fact.
ENROLMENT_TTL_MINUTES = 30

# Unambiguous under a human reading a code off a screen: no O/0, no I/1/L.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

# States an agent can be in. `offline` is DERIVED (see `presence_state`) and never written as
# a transition — an agent that dies does not get to tell us. `quarantined` is the opposite: it
# IS stored, because it describes an agent that is demonstrably alive and still being refused.
STATES = ("idle", "working", "reviewing", "offline", "quarantined")

# Neither may be set by the agent itself. `offline` is a contradiction from something that is
# calling us; `quarantined` is a verdict about the caller, and a caller does not get to
# withdraw it by asserting a different state.
_NOT_SELF_ASSERTABLE = ("offline", "quarantined")


def _aware(dt: datetime | None) -> datetime | None:
    """UTC-aware, whatever the dialect handed back. SQLite returns naive datetimes and
    Postgres returns aware ones, so comparing a stored timestamp to `now()` without this
    raises on one engine and silently passes on the other."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def presence_ttl_seconds(lease_seconds: int = DEFAULT_LEASE_SECONDS) -> int:
    """How long since `last_seen_at` before an agent counts as offline.

    **Derived from the lease clock rather than a constant of its own**, and that is the whole
    design: one number governs item leases, reservation horizons, the bounce pin and presence
    together. A project that raises `lease_seconds` for long builds automatically gets a
    longer presence window — with an independent constant it would instead start declaring
    healthy workers dead mid-edit, on exactly the projects whose work takes longest.
    """
    return max(1, lease_seconds // 4)


def heartbeat_interval_seconds(lease_seconds: int = DEFAULT_LEASE_SECONDS) -> int:
    """How often an agent should call `heartbeat`: a third of the TTL.

    The 3× gap absorbs latency — an agent must miss three consecutive heartbeats before it is
    declared offline, so one slow network round trip never releases a working agent's items.
    Deliberately not per-agent configurable: a fleet whose members disagree about what "alive"
    means makes the roster's one job unanswerable.
    """
    return max(1, presence_ttl_seconds(lease_seconds) // 3)


def seen_floor_seconds(lease_seconds: int = DEFAULT_LEASE_SECONDS) -> int:
    """How stale a presence stamp must be before an ordinary call rewrites it (GRPH-932).

    Half a heartbeat interval. DERIVED rather than a constant, for the same reason the TTL
    is: the three numbers must not drift. A stamp at most one interval old can never be read
    as offline, because the TTL is three intervals — so this bounds the write rate without
    ever narrowing the window it protects.
    """
    return max(1, heartbeat_interval_seconds(lease_seconds) // 2)


def seen(db: Session, agent_id: str | None, *, api_key_id: str | None = None,
         now: datetime | None = None,
         lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
    """Record that this agent is alive because it just called us (GRPH-932).

    **Presence only.** It never extends an item lease, never changes `state`, and never
    creates a row. Returns True when a stamp was written.

    WHY THIS EXISTS. Presence used to be refreshed by `heartbeat` alone, so an agent that
    spent its turns READING — `get_item_details`, `search_code`, a long `conftest.py` dump —
    was declared offline while the server was busy answering its calls. The supervisor then
    released its item (GRPH-850) and the agent's next heartbeat was refused as `not the lease
    holder`. Measured on wave p48a: four of six children died that way in one wave, 6.73
    MILLION tokens for zero deliverables, every one exiting `success` with `is_error: false`.
    Reading is not a failure to work, and a ledger that watches an agent make authenticated
    calls and calls it dead is measuring the wrong thing.

    **`state` is deliberately untouched.** `touch` moves an agent to `working` because a
    heartbeat carrying an item id says what it is doing; an arbitrary read says only that it
    is there. Writing `working` here would report a reviewer reading a diff as building, and
    would let a QUARANTINED agent read its way back to healthy.

    **Ownership is required, not assumed.** Only a call on the credential that owns the agent
    refreshes it. Without that check any key could keep another credential's dead agent
    looking alive, which is this repo's favourite defect wearing a new hat.
    """
    if not agent_id or is_credential(agent_id):
        return False
    agent = db.get(Agent, agent_id)
    if agent is None:
        return False
    if api_key_id is not None and agent.api_key_id != api_key_id:
        return False
    now = now or datetime.now(timezone.utc)
    seen_at = _aware(agent.last_seen_at)
    if seen_at is not None and now - seen_at < timedelta(seconds=seen_floor_seconds(lease_seconds)):
        return False
    agent.last_seen_at = now
    db.commit()
    return True


def retired(agent: Agent, *, now: datetime | None = None) -> bool:
    """Can this agent never come back? (GRPH-814)

    DERIVED, never written, the same shape as `presence_state` — there is no sweep to forget
    to run and no window in which a roster shows a process that stopped an hour ago.

    THE SEAT TTL IS THE ANCHOR, and it is why this is a claim rather than a guess. A seat is
    single-use and lives 30 minutes. An agent that has been silent for longer than that cannot
    resume: its seat can no longer be redeemed, so anything that came back would have to
    register on a NEW seat and would be a new row. "Offline" says we have not heard from it;
    this says the thing it would have to use is gone.

    A dismissed agent is retired whatever its clock says — somebody decided.
    """
    if agent.dismissed_at is not None:
        return True
    seen = _aware(agent.last_seen_at)
    if seen is None:
        # Never seen at all. Not retired: an agent registers before its first heartbeat, and
        # calling that gone would retire every child in the second between the two.
        return False
    now = now or datetime.now(timezone.utc)
    return (now - seen) > timedelta(minutes=ENROLMENT_TTL_MINUTES)


def presence_state(agent: Agent, *, lease_seconds: int = DEFAULT_LEASE_SECONDS,
                   now: datetime | None = None) -> str:
    """`idle|working|reviewing` as stored, or `offline` when presence has lapsed.

    Computed on read rather than swept, the same shape as `memory.age_state`. There is no
    sweep to forget to run, and no window in which the roster shows green for a process that
    stopped an hour ago.
    """
    now = now or datetime.now(timezone.utc)
    # Checked BEFORE the clock. A quarantined agent may still be heartbeating — that is what
    # got it quarantined — so deriving from `last_seen_at` would report it healthy.
    if agent.state == "quarantined":
        return "quarantined"
    seen = _aware(agent.last_seen_at)
    if seen is None:
        return "offline"
    if now - seen > timedelta(seconds=presence_ttl_seconds(lease_seconds)):
        return "offline"
    return agent.state if agent.state in STATES else "idle"


#: A service drain (`gbfleet service install --every N`) records its restart interval on the
#: supervisor's own registration (GRPH-1649): `capabilities.drain = {service, every, prd}`.
#: Between cycles it reads `scheduled` while its last record is inside `every` plus this margin,
#: which covers the presence-stamp floor and the platform's restart jitter.
DRAIN_RESTART_MARGIN_SECONDS = 120
#: How far back a service record is looked for at all. Only bounds the read: a record older
#: than its own `every + margin` is already stale, whatever this says.
DRAIN_RECORD_HORIZON = timedelta(days=2)


def drain_record(agent: Agent) -> dict | None:
    """The service-drain record a supervisor declared at `register_agent`, or None.

    `{"service": str, "every": int > 0, "prd": str | None, "stopped": bool}`. Anything that
    is not that shape is no record — a registration that did not say it is a service is a
    one-off `until`, which nothing restarts.
    """
    caps = agent.capabilities if isinstance(agent.capabilities, dict) else {}
    raw = caps.get("drain")
    if not isinstance(raw, dict):
        return None
    service = raw.get("service")
    every = raw.get("every")
    if not isinstance(service, str) or not service.strip():
        return None
    if isinstance(every, bool) or not isinstance(every, int) or every <= 0:
        return None
    prd = raw.get("prd")
    return {"service": service.strip(), "every": every,
            "prd": prd.strip() if isinstance(prd, str) and prd.strip() else None,
            "stopped": raw.get("stopped") is True}


def _scheduled_records(db: Session, project_id: str, now: datetime) -> list[dict]:
    """Active service-drain records for the project, newest per service name (GRPH-1649).

    Per service name only its NEWEST registration counts: a later record supersedes an
    earlier one, so a service whose last word was `stopped` is stopped. A record counts while
    the supervisor was last seen within its own `every` plus the margin — the interval the
    operator installed, never a constant.
    """
    rows = db.execute(
        select(Agent).where(Agent.project_id == project_id,
                            Agent.enrolment_id.is_(None),
                            Agent.last_seen_at >= now - DRAIN_RECORD_HORIZON)
        .order_by(Agent.last_seen_at.desc())).scalars().all()
    latest: dict[str, tuple[Agent, dict]] = {}
    for agent in rows:
        record = drain_record(agent)
        if record is None or record["service"] in latest:
            continue
        latest[record["service"]] = (agent, record)
    active = []
    for agent, record in latest.values():
        if record["stopped"] or agent.state == "quarantined":
            continue
        seen = _aware(agent.last_seen_at)
        window = timedelta(seconds=record["every"] + DRAIN_RESTART_MARGIN_SECONDS)
        if seen is None or now - seen > window:
            continue
        active.append(record)
    return active


def _scheduled_covers(prd_id: str | None, records: list[dict],
                      resolved: dict[str, str | None]) -> bool:
    """Does any active service drain cover this PRD?

    A drain scoped to another PRD does not count; an unscoped one drains the whole project
    and does. A ticket with no PRD uses the project-wide state.
    """
    for record in records:
        scope = record["prd"]
        if prd_id is None or scope is None or scope == prd_id:
            return True
        if resolved.get(scope) == prd_id:
            return True
    return False


def drain_status_many(db: Session, project_id: str, prd_ids: Iterable[str | None], *,
                      lease_seconds: int = DEFAULT_LEASE_SECONDS,
                      now: datetime | None = None) -> dict[str | None, str]:
    """`drain_status` for every PRD named, from one project agent read and one service read.

    The feed asks about every distinct PRD a Needs-you row holds. Asking `drain_status` once
    per PRD repeats those two project-wide reads, so the statement count grew with the PRDs
    (GRPH-3344). A failed read is `unknown` for every named PRD, never `not_live`.
    """
    wanted = list(dict.fromkeys(prd_ids))
    if not wanted:
        return {}
    now = now or datetime.now(timezone.utc)
    try:
        rows = db.execute(
            select(Agent, Enrolment.prd_id).join(Enrolment, Agent.enrolment_id == Enrolment.id)
            .where(Agent.project_id == project_id)).all()
        live_seats = [
            seat_prd for agent, seat_prd in rows
            if presence_state(agent, lease_seconds=lease_seconds, now=now) in (
                "idle", "working", "reviewing")]
        records = _scheduled_records(db, project_id, now)
        resolved = {scope: keys_svc.resolve_prd(db, scope)
                    for scope in {r["prd"] for r in records if r["prd"]}}
        out: dict[str | None, str] = {}
        for prd_id in wanted:
            if prd_id is None:
                live = bool(live_seats)
            else:
                live = any(seat in (None, prd_id) for seat in live_seats)
            if live:
                out[prd_id] = "live"
            elif _scheduled_covers(prd_id, records, resolved):
                out[prd_id] = "scheduled"
            else:
                out[prd_id] = "not_live"
        return out
    except Exception:  # noqa: BLE001 — any failed read is "unknown", by contract
        return {prd_id: "unknown" for prd_id in wanted}


def drain_status(db: Session, project_id: str, prd_id: str | None, *,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS,
                 now: datetime | None = None) -> str:
    """`live | scheduled | not_live | unknown` — is a drain running for this PRD (GRPH-1529, P75 D5).

    Live means an agent on a seat scoped to `prd_id`, or on an unscoped seat in the project,
    is inside presence (`presence_state`, the one presence rule). A ticket with no PRD uses the
    project-wide state: any enrolled agent seen in the window. A read that raises is
    `unknown`, never `not_live`: "no drain" must not be said on a failed check.

    `scheduled` (GRPH-1649): nothing is live, but a service drain the supervisor RECORDED
    (`drain_record`) is between cycles — its last record is inside its own interval plus a
    margin, and it will pick the ticket up on its next run. A one-off `until` that exited, a
    finished child, or a service past its window or recorded as stopped is `not_live`.
    """
    return drain_status_many(
        db, project_id, [prd_id], lease_seconds=lease_seconds, now=now)[prd_id]


def held_review(db: Session, agent_id: str, *,
                lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Item | None:
    """The item this agent is holding a LIVE review claim on, if any.

    Reads the claim through `review_claim_holder`, so an expired hold is not one — the same
    definition `claim_review` uses to decide whether the item is available to somebody else.
    Two different answers to "is this claim live" is how a board and a queue disagree.
    """
    stmt = select(Item).where(Item.status == "review",
                              Item.review_claimed_by == agent_id)
    for it in db.scalars(stmt).all():
        if review_claim_holder(it, lease_seconds=lease_seconds) == agent_id:
            return it
    return None


def holder_presence(agent: Agent, *, lease_seconds: int = DEFAULT_LEASE_SECONDS,
                    now: datetime | None = None) -> str:
    """What an agent HOLDING A LIVE REVIEW CLAIM is doing, for the queue (GRPH-771).

    **One question, one answer.** `presence_for_heartbeat` derives `reviewing` from the live
    hold because the server owns the truth about that hold; the queue used to read the
    agent's STORED state, which is only right if the agent happens to have heartbeat since
    claiming. `claim_review` touches no agent state, so for the first heartbeat interval of
    every review the queue said `idle` — and the board painted a healthy reviewer in the
    blocked colour, with the exact contradiction this ticket was reported as. A review that
    decided in under fifty seconds was red for its whole life.

    Caught by an independent reviewer bouncing the change that introduced it, which is what
    review is for; the test that "covered" it heartbeat first and so only ever exercised the
    case that already worked.

    A live holder reads `reviewing` whatever its stored state says — including `working`,
    which a build lease alongside a review claim legitimately produces (GRPH-429): the
    queue's question is about the review, not about everything else the agent is doing.
    Offline and quarantined pass through, because those are the states where a hold really
    is a problem and the only ones worth flagging.
    """
    state = presence_state(agent, lease_seconds=lease_seconds, now=now)
    return "reviewing" if state in ("idle", "working", "reviewing") else state


def presence_for_heartbeat(db: Session, agent_id: str) -> str:
    """What a presence-only heartbeat means for an agent that holds a review (GRPH-771).

    **`reviewing` was in `STATES` and nothing ever set it.** A review claim is not an item
    lease — the lease is `claimed_by`, the hold is `review_claimed_by` — so a reviewer
    heartbeats with no `id`, and that branch hardcoded `idle`. The roster then reported every
    working reviewer as idle, which is how a review that had stalled and a review in progress
    became the same picture.

    That is what made GRPH-771's evidence read as a contradiction: an agent "alive and idle"
    while holding a claim was not an agent misbehaving, it was the server describing a
    reviewer with the only word it ever used.

    Derived here, never asserted by the client. An agent saying "I am reviewing" would be a
    claim about a lease the server already owns the truth of.
    """
    return "reviewing" if held_review(db, agent_id) is not None else "idle"


def is_single_posture(api_key) -> bool:
    """Was all-in-one CHOSEN for this credential, as opposed to merely unspecified?

    Only a deliberate `all-in-one` mint sets this. A legacy key and a key a fleet shares both
    read NULL and keep honouring `role_hint` — which is what a fleet running off one credential
    depends on, and why this is a separate field rather than an inference from `roles`.
    """
    return getattr(api_key, "posture", None) == POSTURE_SINGLE


def eligible_roles(api_key) -> tuple[str, ...]:
    """The roles a credential permits — the CEILING, not the assignment.

    An empty or missing list means all roles. That is the migration position for keys minted
    before PRD-17 (nothing in flight breaks), and it is safe only because this is a ceiling:
    a key still cannot grant a role that does not exist, and `assign_role` is what actually
    moves an agent. Read it as "unspecified", not as "none" — a key resolving to no roles at
    all would silently make every agent on it unable to work, which is an absence behaving
    like a decision.

    Stored `"reviewer"` values resolve to `"worker"` on read (S3 / PRD-39 D-b). A key stored
    as `["reviewer"]` returns exactly `("worker",)` — asserted explicitly, never "not empty",
    because the fallthrough for an empty tuple is "all roles" and that is a silent widening.
    """
    if is_signin_credential(api_key):
        # GRPH-3073: an MCP sign-in's credential holds NO role. Its `roles=[]` means "none",
        # not "unspecified" — the person approved a client, not a fleet seat (GRPH-P148
        # non-goal). Only this origin reads an empty list that way; every other key keeps the
        # migration reading above.
        return ()
    roles = getattr(api_key, "roles", None) or []
    resolved = tuple(_resolve_stored_role(r) for r in roles if r in ROLES or r == "reviewer")
    return resolved or ROLES


#: The role a sign-in credential's calls carry (GRPH-3073). No tool requires it, so every
#: tool in `TOOL_ROLES` refuses it, and it is never `"*"`, so nothing reads it as unrestricted.
SIGNIN_ROLE = "signed-in"

#: Tools a signed-in client may not call, by NAME as well as by role (GRPH-P148 owner
#: decision, 2026-12-25). Named because `register_agent` sits in no `TOOL_ROLES` entry, and
#: the role map can change under these without the sign-in decision changing with it: a
#: client must not join a fleet, claim work, sign off work or send it back, so an app can
#: never approve work it asked to have reviewed. `delegate` hands work to a child — planner
#: work it cannot do either. Left out of the manifest and refused when called.
SIGNIN_REFUSED_TOOLS = frozenset({
    "register_agent", "claim_next", "next_cluster", "claim_cluster",
    "claim_review", "sign_off", "bounce", "release_item", "delegate",
})


def is_signin_credential(api_key) -> bool:
    """Is this the credential an MCP sign-in minted (`apikey.OAUTH_ORIGIN`, GRPH-3072)?"""
    from app.security.apikey import OAUTH_ORIGIN

    return getattr(api_key, "origin", None) == OAUTH_ORIGIN


def signin_refuses(tool: str) -> bool:
    """Whether a signed-in client is refused `tool`: by name, or because a role gates it."""
    return tool in SIGNIN_REFUSED_TOOLS or tool in TOOL_ROLES


# ---- D1: the registry ---------------------------------------------------------------------

def register_agent(db: Session, *, project_id: str, api_key, label: str = "",
                   capabilities: dict | None = None, worktree: str = "",
                   branch: str = "", role_hint: str | None = None,
                   parent_agent_id: str | None = None,
                   enrolment_code: str | None = None,
                   assigned_out: dict | None = None,
                   lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Agent:
    """Register a connected process as an agent, and tell it what role it holds.

    `assigned_out`, when given, is filled with the PRD-36 D3/D4 answer for a BOUND seat:
    `{"item", "state", "reason", "held_by"}` with `state` one of `claimed`, `taken`, `none`.
    Registration itself is never refused for the claim's sake — the child must exist to be
    told what happened (D4).

    **Always creates a row. Never reuses one by label.** Two identical Claude Code windows on
    one machine is a legitimate fleet shape, and matching an existing agent by label would
    merge two live terminals into one — the precise condition that made the old self-declared
    `agent_id` useless. The per-project sequence gives simultaneous registrations distinct ids
    by construction, so two windows racing on one key cannot collide.

    `role_hint` is a request, not an instruction: it is honoured when the credential permits
    that role, IGNORED outright on a credential minted as all-in-one, and silently clamped to
    the default otherwise. Silently, because the hint comes from a client config file — refusing the registration would strand an agent over a
    preference, and the authoritative answer is returned in `active_role` either way.
    """
    # Redeemed FIRST, and it raises before anything is written: a seat the credential may not
    # honour must not burn, and a registration that is going to be refused must not mint an
    # agent id. `consume_enrolment` only reads.
    if is_signin_credential(api_key):
        # GRPH-3073. The dispatcher refuses this by name; the service refuses it too, since a
        # sign-in credential resolves to no role and would otherwise fall through to a default.
        _signin_refused("register_agent")
    seat = None
    if enrolment_code:
        seat = consume_enrolment(db, code=enrolment_code, project_id=project_id,
                                 api_key=api_key)
    stored_id, number = keys_svc.mint(db, project_id, "agent")
    allowed = eligible_roles(api_key)
    if seat is not None:
        # The seat IS the grant. A hint alongside it is ignored rather than merged — two
        # sources for one fact is how the role ended up self-declared in the first place.
        # A pre-merge reviewer seat redeemed after the deploy registers as worker (S3 D-b).
        role = _resolve_stored_role(seat.role)
        if role != seat.role:
            # Kept on the agent, not only in the reply: the reply is read once by a client
            # that may not print it, and the Fleet view is where a human asks "why is this
            # seat a worker when I minted a reviewer". Same shelf as `directive_reason`.
            capabilities = dict(capabilities or {})
            capabilities["role_stored"] = seat.role
    elif is_single_posture(api_key) and set(allowed) >= set(ROLES):
        # All-in-one was chosen for this credential, so a hint cannot narrow it. The ceiling is
        # re-checked rather than trusted: posture may only decline to NARROW, never WIDEN, or a
        # `single` marker on a role-restricted key would resolve to all-in-one — which
        # `role_for_call` treats as unrestricted, turning a label into an escalation. The hint is a
        # string from a client config; this is a posture a human selected in the UI. Honouring
        # the hint here would cost the agent `done` and `sign_off` — which is exactly the
        # "registering must never cost capability" clause below, applied to the hinted branch
        # too rather than only when no hint is given.
        role = ALL_IN_ONE
    elif role_hint in allowed:
        role = role_hint
    elif set(allowed) >= set(ROLES):
        # An unnarrowed credential and no preference stated: this is the single-dev posture,
        # so say so rather than guessing `worker`. Registering must never cost an agent
        # capability it already had — that is what made skipping registration rational.
        role = ALL_IN_ONE
    else:
        role = DEFAULT_ROLE if DEFAULT_ROLE in allowed else allowed[0]
    if seat is not None and seat.launched:
        # GRPH-3117. What the supervisor launched outranks what the child says it is. Only
        # the fields it recorded: a launch on no named model leaves the child's own answer,
        # or `undeclared`.
        capabilities = {**(capabilities or {}), **seat.launched}
    # Before the row is written. `grok` is stored as `xai` (GRPH-1120) because
    # measured cells are keyed by `xai`. Other adapter names stay as declared
    # (GRPH-1090): recommendation cards join on that raw string, and folding
    # `claude` onto `anthropic` here empties them. `review_diversity` folds
    # those names on read, so the receipt still calls them one vendor.
    capabilities = _canonicalize_recorded_capabilities(capabilities)
    now = datetime.now(timezone.utc)
    agent = Agent(
        id=stored_id, number=number, project_id=project_id,
        api_key_id=getattr(api_key, "id", None),
        label=label or "", capabilities=capabilities,
        parent_agent_id=parent_agent_id or None,
        worktree=worktree or "", branch=branch or "",
        enrolment_id=seat.id if seat is not None else None,
        active_role=role, role_assigned_at=now, role_acked_at=now,
        state="idle", registered_at=now, last_seen_at=now,
    )
    db.add(agent)
    if seat is not None:
        # Consumed in the SAME transaction as the agent row. Marking it first would spend a
        # seat on a registration that then failed; marking it after would let two agents race
        # onto one seat, and two agents sharing an enrolment cannot review each other.
        seat.consumed_at = now
        seat.consumed_by = agent.id
    db.commit()
    db.refresh(agent)
    assigned = _claim_bound_seat(db, agent, seat, lease_seconds=lease_seconds)
    if assigned_out is not None:
        assigned_out.update(assigned)
    return agent


def bound_claim_refusal(
    db: Session, agent: Agent, item: Item, seat: "Enrolment | None", *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS, now: datetime | None = None,
) -> tuple[str, str | None] | None:
    """Why `agent` must not be handed `item`, or None when `claim_item` may try.

    None means the claim write may run. Returning `held` for an item that is still
    claimable would stop registration from ever claiming it. Scope, reach,
    review-only and a tier below `needs_tier` are named here too, so the roster
    says the same refusal the registration reply already returns (GRPH-1292): the
    supervisor reads the roster,
    not that reply. A bound seat is a spawned child, so `reach=deploy` is refused
    whenever the seat row is in hand.
    """
    now = now or datetime.now(timezone.utc)
    if item.blocker:
        return "blocked", item.claimed_by or None
    if not items_svc.claimable(item, lease_seconds=lease_seconds, now=now):
        holder = item.claimed_by or None
        if holder:
            holder_agent = db.get(Agent, holder)
            if (holder_agent is None or presence_state(
                    holder_agent, lease_seconds=lease_seconds, now=now) == "offline"):
                return "ghost", holder
            return "held", holder
        return f"status:{item.status}", None
    pin = bounce_pin_holder(item, now=now)
    if pin is not None and pin != agent.id:
        return "pinned", pin
    if seat is not None and seat.review_only:
        return "review-only", None
    if seat is not None and (item.reach or "repo") == "deploy":
        return "reaches-outside-the-repo", None
    scope = ((seat.prd_id or seat.line_id or "") if seat is not None
             else items_svc.seat_scope(db, agent.id))
    if not items_svc.in_scope(item, scope):
        return "out-of-scope", None
    # GRPH-1647. claim_item raises this after the pre-checks; the registration reply
    # stores the sentence. The roster has to name it too, or until reads `held` and
    # mints another seat on the next tick.
    block = items_svc.tier_block(db, item, agent.id)
    if block is not None:
        return str(block), None
    return None


def _claim_bound_seat(db: Session, agent: Agent, seat: "Enrolment | None", *,
                      lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict:
    """Claim a bound seat's item for the agent that just registered on it (PRD-36 D3).

    Runs AFTER registration has committed, so a refused claim leaves a registered agent that
    is told `taken` (D4). The claim goes through `claim_item`, which is the one write point
    every claim path uses and which links the delegation by seat lineage inside it (PRD-35
    D7); the item's touch areas are then reserved against this agent the way `claim_cluster`
    reserves a one-item cluster. Claim and reservations are one unit: if the reservations
    cannot be written, the claim is handed back with `release_item` and the reply reads
    `taken` with the reason — a claim without its reservations is the collision the divvy
    exists to prevent (D14).
    """
    if seat is None or not seat.item_id:
        return {"item": None, "state": "none", "reason": None, "held_by": None}
    from app.services import collision as collision_svc

    item = db.get(Item, seat.item_id)
    if item is None:
        return {"item": seat.item_id, "state": "taken", "reason": "missing", "held_by": None}
    out = {"item": item.key, "state": "taken", "reason": None, "held_by": None}
    now = datetime.now(timezone.utc)
    # GRPH-931: a holder that exists in the row but is offline (no heartbeat within
    # presence TTL) is a ghost lease. `bound_claim_refusal` names it so the child can
    # say "ghost lease, no live holder" instead of exiting silently. The holder id
    # stays set so fleet_status and release_item can point at it.
    refused = bound_claim_refusal(
        db, agent, item, seat, lease_seconds=lease_seconds, now=now)
    if refused is not None:
        out["reason"], out["held_by"] = refused
        return out
    try:
        claimed = items_svc.claim_item(db, item.id, agent.id, lease_seconds=lease_seconds)
    except items_svc.OutOfScope:
        # GRPH-827. A seat scoped to one PRD, bound to an item in another: the planner asked
        # for a contradiction and the child is the one that finds out. Reported as a reason
        # here rather than raised, because registration has already committed — an exception
        # would leave a registered agent holding a 500 instead of a sentence.
        out["reason"] = "out-of-scope"
        return out
    except items_svc.ReachesOutsideTheRepo:
        # GRPH-832, and its own reason rather than out-of-scope's: `delegate` refuses a
        # `deploy` item, so a bound seat can only reach here if the item was declared AFTER
        # the delegation was written. The child says so and stops.
        out["reason"] = "reaches-outside-the-repo"
        return out
    except items_svc.TierBelowNeeds as e:
        # GRPH-1647. Registration has already committed, so this is a reason on `assigned`
        # rather than a 500. The sentence names `needs_tier`. An undeclared tier does not
        # raise, and claiming it is the decision the mismatch rule leaves open.
        out["reason"] = str(e)
        return out
    if claimed is None:
        db.refresh(item)
        out["reason"] = "held"
        out["held_by"] = item.claimed_by
        return out
    try:
        areas, source = collision_svc.touch_areas(db, item, item.project_id)
        reserve_areas(db, agent_id=agent.id, item_id=item.id, areas=areas,
                      expires_at=now + timedelta(seconds=lease_seconds),
                      predicted=(source == "predicted"))
        db.commit()
    except Exception as exc:  # noqa: BLE001 — hand the claim back rather than hold it unreserved
        db.rollback()
        items_svc.release_item(db, item.id, agent.id)
        out["reason"] = f"reservation failed: {exc.__class__.__name__}"
        return out
    return {"item": item.key, "state": "claimed", "reason": None, "held_by": None}


def touch(db: Session, agent_id: str, *, state: str | None = None) -> Agent | None:
    """Extend an agent's presence. Returns None when no such agent — never creates one.

    Called by `heartbeat` alongside the item lease, so one call keeps both alive. Creating on
    miss would resurrect an id the roster had already aged out and quietly give it a second
    identity.
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        return None
    agent.last_seen_at = datetime.now(timezone.utc)
    if state in STATES and state not in _NOT_SELF_ASSERTABLE and agent.state != "quarantined":
        # `offline` is derived, never asserted — an agent claiming to be offline while it is
        # calling us is a contradiction. And a QUARANTINED agent cannot heartbeat its way back
        # to `working`: the recovery path is to register again, which is a new row, so the
        # verdict stays attached to the process that earned it.
        agent.state = state
    db.commit()
    db.refresh(agent)
    return agent


STATUS_MAX = 200
STATUS_FILES_MAX = 20


def report_status(db: Session, agent: Agent, status: str | None,
                  files: list | None) -> bool:
    """Store what an agent says it is doing (PRD-34 D5). Returns whether anything CHANGED.

    Change means the trimmed line differs, or the SET of files differs — order is irrelevant
    (D17). Compared against the row, never an in-process cache, so a restart cannot forget
    the last report and write it twice. The caller writes a `reported` feed row only when
    this returns True (D6): a lease-extend that repeats yesterday's status is presence, not
    news.
    """
    text = (status or "").strip()[:STATUS_MAX] if isinstance(status, str) else ""
    paths: list[str] = []
    for f in (files or []) if isinstance(files, list) else []:
        if isinstance(f, str) and f.strip() and f.strip() not in paths:
            paths.append(f.strip()[:512])
        if len(paths) >= STATUS_FILES_MAX:
            break
    if status is None and files is None:
        return False
    changed = (text != (agent.status_text or "")) or (set(paths) != set(agent.status_files or []))
    agent.status_text = text
    agent.status_files = paths
    agent.status_at = datetime.now(timezone.utc)
    if changed:
        _queue_arbiter_writing(db, agent, text)
    db.commit()
    return changed


def _queue_arbiter_writing(db: Session, agent: Agent, text: str) -> None:
    """An arbiter child saying it is writing moves its question from looking to writing on the
    synced record (GRPH-3446): queue that item. Anyone else's status is none of its business."""
    from app.models import ApiKey
    from app.services import rulings as rulings_svc

    if not text.lower().startswith(rulings_svc.WRITING_STATUS_PREFIX) or not agent.api_key_id:
        return
    key = db.get(ApiKey, agent.api_key_id)
    if key is None or not key.arbiter_question_id:
        return
    question = db.get(Item, key.arbiter_question_id)
    if question is not None:
        rulings_svc.queue_for_sync(db, question)


def status_state(agent: Agent, *, ttl_seconds: int | None = None,
                 now: datetime | None = None) -> str:
    """`unreported` | `reported` | `stale` (PRD-34 D11). Stale is older than the presence TTL —
    a status the agent has not repeated for longer than it takes the roster to call it
    offline is a claim nobody has renewed."""
    if not agent.status_at:
        return "unreported"
    at = agent.status_at if agent.status_at.tzinfo else agent.status_at.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    ttl = ttl_seconds if ttl_seconds is not None else presence_ttl_seconds()
    return "stale" if (now - at).total_seconds() > ttl else "reported"


#: Most ids bound in one IN list. SQLite allows 32,766 parameters per statement and Postgres
#: 65,535; a roster query that binds an id per agent (or two) must stay under both however
#: many agents a project has accumulated (GRPH-1668).
ROSTER_BATCH = 10_000


def _batches(ids: Sequence[str]) -> list[Sequence[str]]:
    """`ids` in slices of at most ROSTER_BATCH, so an IN list never outgrows the driver."""
    ids = list(ids)
    return [ids[i:i + ROSTER_BATCH] for i in range(0, len(ids), ROSTER_BATCH)]


def list_agents(db: Session, project_id: str | None = None, *,
                lease_seconds: int = DEFAULT_LEASE_SECONDS,
                now: datetime | None = None, where=None, limit: int | None = None,
                offset: int = 0) -> list[dict]:
    """The roster: every agent with its DERIVED presence and what it is holding.

    Offline agents are listed rather than hidden. An agent that died holding a branch is
    exactly what a human needs to see, and dropping it from the roster would answer "who is
    out there" with a tidier lie.
    """
    stmt = select(Agent)
    if project_id:
        stmt = stmt.where(Agent.project_id == project_id)
    # `where`, `limit` and `offset` narrow WHICH agents are built (GRPH-1253): the REST roster
    # and Live ask for the few they show and count the rest in SQL (`roster_counts`). Left
    # out, this is the whole roster; MCP `fleet_status` passes `listed_clause` (GRPH-2319).
    if where is not None:
        stmt = stmt.where(where)
    stmt = stmt.order_by(Agent.project_id, Agent.number)
    if limit is not None:
        stmt = stmt.limit(limit).offset(offset)
    agents = list(db.scalars(stmt).all())
    # A revoked credential means the agent cannot act, whatever its last heartbeat said. Read
    # as offline IMMEDIATELY rather than waiting out the TTL — and derived, not written, so
    # "End wave" never has to backdate `last_seen_at` into a time we know to be false.
    from app.models import ApiKey

    # The whole key table, not just the revoked ones: the roster also reports WHICH credential
    # each agent authenticated with. A stale key in a client config is otherwise invisible from
    # the UI — the agent, its role and its state all look correct, and the one fact that
    # explains a surprising role is the one thing not shown (found on the D-h walk, where a
    # fresh all-in-one credential was minted and the client kept presenting the previous one).
    keys = {k.id: k for k in db.scalars(select(ApiKey)).all()}
    dead_keys = {kid for kid, k in keys.items() if k.revoked}
    # BOTH kinds of hold. The roster's question is "what is stuck with them", and a review
    # claim stops an item as surely as a build lease does — but grouping on `claimed_by`
    # alone answered `holdings: []` for every reviewer in the fleet. Measured on the live
    # instance: 0 of 3044 agents reported a holding, while an item in review named its holder
    # on the ITEM and nowhere on the roster. A wave then spun for the better part of an hour
    # on "1 cluster(s) held by review; no expiry reported" — no holder, no clock — because
    # the one surface built to say who holds what could not see that kind of hold (GRPH-1001).
    #
    # An item claimed by one agent and reviewed by another belongs on both rows, so the two
    # arms are tested separately rather than with an elif.
    held: dict[str, list[tuple[Item, str]]] = {}
    if agents:
        ids = [a.id for a in agents]
        mine = set(ids)
        # In batches: two parameters per agent overflowed Postgres's 65,535-parameter limit
        # once the project passed 32,767 agents, and every propose_allocation 500ed (GRPH-1668).
        rows: dict[str, Item] = {}
        for batch in _batches(ids):
            for it in db.scalars(select(Item).where(
                    or_(Item.claimed_by.in_(batch), Item.review_claimed_by.in_(batch)))).all():
                rows[it.id] = it
        for it in rows.values():
            if it.claimed_by in mine:
                held.setdefault(it.claimed_by, []).append((it, "build"))
            if it.review_claimed_by in mine:
                held.setdefault(it.review_claimed_by, []).append((it, "review"))
    assigned, delegations = _assigned_for(db, agents)
    out = []
    for a in agents:
        state = ("offline" if a.api_key_id in dead_keys
                 else presence_state(a, lease_seconds=lease_seconds, now=now))
        out.append({
            "id": a.id,      # frozen, internal — what `claimed_by` and `reviewed_by` store
            "key": a.key,    # rendered from the project's CURRENT tag (PRD-13)
            "label": a.label,
            # Pre-merge "reviewer" resolves to "worker" on read (S3 D-b).
            "active_role": _resolve_stored_role(a.active_role),
            "state": state,
            "capabilities": a.capabilities or {},
            # The DISPLAY PREFIX only — `gb_sk_ab12`. Never the plaintext, which is not stored
            # and could not be emitted even deliberately, and never the row id, which says
            # nothing a human can match against a client config.
            "credential": getattr(keys.get(a.api_key_id), "prefix", None),
            # Why an all-in-one credential produces an all-in-one agent, shown next to it.
            # `single` means a role hint cannot narrow this key; NULL means it can (GRPH-362).
            "credential_posture": getattr(keys.get(a.api_key_id), "posture", None),
            # THE CEILING, on the row (GRPH-780). Without it a role selector can only offer
            # every role and discover per click which ones the key refuses — a control that
            # always fails is the interface form of absence reading clean. Empty list means
            # there is no key to ask, which is not the same as "no roles permitted".
            "credential_roles": list(eligible_roles(keys[a.api_key_id]))
                                if a.api_key_id in keys else [],
            # WHAT this agent was last told no for, and why (GRPH-774). Null once it makes a
            # successful call: consecutive is the property that matters, and a refusal an
            # agent has already recovered from is history, not a state.
            "last_refusal": a.last_refusal,
            # Un-enrolled means the single-agent posture — legitimate, but not part of a
            # fleet, which is why the view groups them apart rather than mixing them in.
            "enrolled": a.enrolment_id is not None,
            # The SEAT, not just whether there is one. PRD-22 §6's specific complaint is
            # that `enrolled` carries "the consequences of revocation, never the
            # transition" — a planner watching its fleet could see an agent vanish and
            # not know which seat went with it. It is also what a supervisor needs to
            # match a child it spawned to the roster row it became: PRD-22's acceptance
            # walk step 3 asks for exactly this and could not be run without it.
            #
            # Safe to emit. It is the seat's ROW id, never its code — the code is hashed
            # and `list_enrolments` deliberately returns no fragment of it.
            "enrolment_id": a.enrolment_id,
            # The seat's delegation, so a supervisor can tell THIS child's batch
            # registrations from another seat that redeemed on the same worktree
            # (GRPH-3576). None is "no seat, or a seat with no delegation", which is
            # a different claim from the key being absent — an older server omits it.
            # Read off the seat `_assigned_for` already loaded. Not a new query.
            "delegation_id": delegations.get(a.id),
            "dismissed": a.dismissed_at is not None,
            # Derived (GRPH-814): silent for longer than a seat can live, so it cannot return.
            "retired": retired(a),
            "worktree": a.worktree,
            "branch": a.branch,
            "branch_orphaned": has_orphaned_branch(a, state),
            # ISO string, not a datetime: this dict crosses the MCP boundary as JSON, and a
            # raw datetime raises there rather than at the call site that built it.
            "last_seen_at": a.last_seen_at.isoformat() if a.last_seen_at else None,
            # When this row was created. A reused worktree is not unique: the previous
            # run stays on the roster until it ages out, and the supervisor keeps the
            # row registered after the child started (GRPH-1088). Lean keeps this — it
            # is not display. A JSON field on the roster is not a migration.
            "registered_at": a.registered_at.isoformat() if a.registered_at else None,
            # What it is holding right now. The roster's second question after "who is out
            # there" is "what is stuck with them".
            # `phase` and `phase_basis` are DERIVED server-side rather than reported by the child,
            # because three of the four adapters are vendors we do not control — see
            # `holding_phase`. They cost no extra query: `held` already loaded the full rows.
            "holdings": [_holding_dict(i, state, hold) for i, hold in held.get(a.id, [])],
            # PRD-36 D15: what a BOUND seat handed this agent, derived from the seat and the
            # item at read time so the supervisor can echo it from the roster. None on an
            # unbound seat or no seat.
            "assigned": assigned.get(a.id),
        })
    return out


#: Fields dropped by `lean`, NAMED — a denylist, not an allowlist, and that choice cost 25
#: percentage points of saving on purpose.
#:
#: The first version listed what to KEEP, chosen from what `gbfleet` reads. It was 64% smaller
#: and it silently dropped `enrolled`, which PRD-22 §6 put on the roster deliberately — caught
#: by the test that exists to hold that contract. An allowlist erodes a contract every time
#: somebody adds a field and forgets this list; a denylist keeps new fields flowing and only
#: loses the ones somebody argued for losing.
#:
#: Each of these is display: `capabilities` is the fattest thing on a row (64 chars), and
#: `label`, `last_seen_at`, `credential_roles` and `last_refusal` are read by the Fleet view,
#: which uses REST and never this tool.
_FAT_AGENT_FIELDS = ("capabilities", "credential_roles", "last_refusal", "last_seen_at",
                     "label")

#: Display halves of a holding. `phase` stays — the supervisor reads it; `phase_basis` is the
#: sentence explaining it to a person.
_FAT_HOLDING_FIELDS = ("phase_basis", "bounced")


def roster_clauses(db: Session, *, now: datetime,
                   lease_seconds: int = DEFAULT_LEASE_SECONDS,
                   recent_seconds: int | None = None) -> dict:
    """The roster's derived facts as SQL predicates (GRPH-1253), so a scoped load and the
    counts of what it leaves out never build a row just to drop it.

    Each mirrors its Python twin: `offline` is `list_agents`' state rule (revoked credential,
    else `presence_state`), `held` is any lease or review claim, `orphaned` is
    `has_orphaned_branch` for an offline agent, and `collapsed` is `_collapse_kind` not None.
    Every arm is NULL-safe, because `NOT (NULL)` would drop a row the Python rule keeps.
    """
    from app.models import ApiKey

    recent = ROSTER_RECENT_SECONDS if recent_seconds is None else recent_seconds
    dead = [kid for (kid,) in db.execute(select(ApiKey.id).where(ApiKey.revoked.is_(True)))]
    ttl_cut = now - timedelta(seconds=presence_ttl_seconds(lease_seconds))
    stale = and_(Agent.state.is_distinct_from("quarantined"),
                 or_(Agent.last_seen_at.is_(None), Agent.last_seen_at < ttl_cut))
    offline = (or_(and_(Agent.api_key_id.isnot(None), Agent.api_key_id.in_(dead)), stale)
               if dead else stale)
    # Uncorrelated IN, not a correlated EXISTS (GRPH-2152). `items.claimed_by` has no index,
    # so the EXISTS scanned the item table once per agent: 52,113 agents x 2,017 items made
    # this predicate ~2.7 s of each roster query. The subquery runs once. `IS NOT NULL` keeps
    # it NULL-safe: `x IN (…, NULL)` is NULL rather than false when x is absent.
    held = or_(Agent.id.in_(select(Item.claimed_by).where(Item.claimed_by.isnot(None))),
               Agent.id.in_(select(Item.review_claimed_by)
                            .where(Item.review_claimed_by.isnot(None))))
    orphaned = and_(Agent.branch.isnot(None), Agent.branch != "")
    quiet_cut = now - timedelta(seconds=recent)
    collapsed = and_(offline, ~held, Agent.dismissed_at.is_(None),
                     or_(orphaned, Agent.last_seen_at.is_(None),
                         Agent.last_seen_at < quiet_cut))
    return {"offline": offline, "held": held, "orphaned": orphaned, "collapsed": collapsed}


def listed_clause(db: Session, *, now: datetime,
                  lease_seconds: int = DEFAULT_LEASE_SECONDS,
                  recent_seconds: int | None = None):
    """Which agents MCP `fleet_status` builds in full (GRPH-2319): not offline, or holding a
    lease or review claim, or seen within `recent_seconds`. Everything else is only counted."""
    c = roster_clauses(db, now=now, lease_seconds=lease_seconds, recent_seconds=recent_seconds)
    recent = ROSTER_RECENT_SECONDS if recent_seconds is None else recent_seconds
    return or_(~c["offline"], c["held"],
               Agent.last_seen_at >= now - timedelta(seconds=recent))


def present_clause(db: Session, *, now: datetime, lease_seconds: int = DEFAULT_LEASE_SECONDS):
    """Agents `list_agents` could call anything but offline (GRPH-2319) — the SQL twin of its
    state rule, so a caller that drops offline rows never builds them first."""
    return ~roster_clauses(db, now=now, lease_seconds=lease_seconds)["offline"]


def roster_counts(db: Session, project_id: str | None, *, now: datetime,
                  lease_seconds: int = DEFAULT_LEASE_SECONDS,
                  recent_seconds: int | None = None) -> dict:
    """Totals for the whole roster from one grouped query (GRPH-1253): `total`, `online`,
    `by_role` (online, as `fleet_status` counts it) and the `collapsed` block that
    `collapse_roster` reports. Exact, and no Agent row is loaded."""
    c = roster_clauses(db, now=now, lease_seconds=lease_seconds, recent_seconds=recent_seconds)
    off = case((c["offline"], 1), else_=0).label("off")
    col = case((c["collapsed"], case((c["orphaned"], 2), else_=1)), else_=0).label("col")
    stmt = select(Agent.active_role, off, col, func.count()).group_by(
        Agent.active_role, off, col)
    if project_id:
        stmt = stmt.where(Agent.project_id == project_id)
    by_role = {r: 0 for r in ROLES}
    by_role[ALL_IN_ONE] = 0
    gone_roles: dict[str, int] = {}
    kinds = {COLLAPSE_QUIET: 0, COLLAPSE_ORPHANED: 0}
    total = online = 0
    for role, is_off, kind, n in db.execute(stmt).all():
        role = _resolve_stored_role(role)
        total += n
        if not is_off:
            online += n
            if role in by_role:
                by_role[role] += n
        if kind:
            kinds[COLLAPSE_ORPHANED if kind == 2 else COLLAPSE_QUIET] += n
            gone_roles[role] = gone_roles.get(role, 0) + n
    gone = sum(kinds.values())
    return {
        "total": total, "online": online, "by_role": by_role,
        "collapsed": {
            "count": gone, "by_state": {"offline": gone}, "by_kind": kinds,
            "by_role": gone_roles,
            "recent_seconds": ROSTER_RECENT_SECONDS if recent_seconds is None else recent_seconds,
        },
    }


def roster_view(payload: dict, view: str) -> dict:
    """Narrow a roster to what the caller asked for (GRPH-807).

    Measured on a live instance before choosing anything, because the reported remedy turned
    out to be the smaller half: 177 agents, 27,391 tokens — nearly twice the whole MCP
    manifest, paid on every poll — of which exactly ONE was live.

        full   27,391 tokens
        lean   16,861        (39% smaller; same agents, no display fields)
        live       ~0        (the one live agent)

    So the lean/full split this finding asked for is worth 39%, and the dominant term is dead
    agents nothing prunes (GRPH-814). `live` is the lever.

    `live` is OPT-IN. Fewer fields is a different act from fewer agents: a caller that quietly
    stopped seeing offline agents would stop being able to notice one, and only one of those
    two is safe to change by default.
    """
    if view == "full":
        return payload
    agents = payload.get("agents") or []
    # RETIRED agents go from every narrowed view (GRPH-814). Measured on the live instance:
    # 177 rows, 176 of them gone. This does not contradict `lean` keeping every OFFLINE agent
    # — those are different claims. Offline says we have not heard from it and it may be back
    # in a second; retired says the seat it would have to resume on has expired, so anything
    # that returns is a new row. Nobody needs to notice a process that cannot come back, and
    # `full` still carries them for whoever is reading history.
    retired_n = sum(1 for a in agents if a.get("retired"))
    agents = [a for a in agents if not a.get("retired")]
    if view == "live":
        agents = [a for a in agents if a.get("state") not in _ABSENT]
    lean = []
    for a in agents:
        row = {k: v for k, v in a.items() if k not in _FAT_AGENT_FIELDS}
        if "holdings" in a:
            row["holdings"] = [{k: v for k, v in h.items() if k not in _FAT_HOLDING_FIELDS}
                               for h in (a.get("holdings") or [])]
        lean.append(row)
    # Counted, not silently absent. A roster that shrank from 177 to 1 with no explanation is
    # the same class of surprise as one that never shrank.
    return {**payload, "agents": lean, "dropped": list(_FAT_AGENT_FIELDS), "view": view,
            "retired": retired_n}


def _assigned_for(db: Session, agents: list[Agent]) -> tuple[dict[str, dict], dict[str, str | None]]:
    """`({agent_id: {item, state, reason, held_by}}, {agent_id: delegation_id})`.

    The second map is the seat's `delegation_id`, including None when the bound seat
    names none. Agents with no bound seat are absent from it. `list_agents` emits that
    as `delegation_id` on the row (GRPH-3576).

    Two queries per `_batches` slice of the roster (GRPH-1668), plus one holder lookup
    when a taken row still names a claimant (ghost versus a live hold). `claimed` when
    the agent holds the seat's item. `taken` otherwise, with the same `reason` the
    registration reply uses — the supervisor reads this roster, not that reply
    (GRPH-1292). A claimable item this agent does not hold is `held`: the claim was
    refused after the pre-checks (a lost reservation) or has not landed.
    """
    seat_ids = [a.enrolment_id for a in agents if a.enrolment_id]
    if not seat_ids:
        return {}, {}
    seats = {s.id: s for batch in _batches(seat_ids) for s in db.scalars(select(Enrolment).where(
        Enrolment.id.in_(batch), Enrolment.item_id.isnot(None))).all()}
    if not seats:
        return {}, {}
    items = {i.id: i for batch in _batches(sorted({s.item_id for s in seats.values()}))
             for i in db.scalars(select(Item).where(Item.id.in_(batch))).all()}
    now = datetime.now(timezone.utc)
    out: dict[str, dict] = {}
    delegations: dict[str, str | None] = {}
    for a in agents:
        seat = seats.get(a.enrolment_id) if a.enrolment_id else None
        if seat is None:
            continue
        delegations[a.id] = seat.delegation_id or None
        item = items.get(seat.item_id)
        if item is None:
            out[a.id] = {"item": seat.item_id, "state": "taken", "reason": "missing",
                         "held_by": None}
        elif item.claimed_by == a.id:
            out[a.id] = {"item": item.key, "state": "claimed", "reason": None, "held_by": None}
        else:
            refused = bound_claim_refusal(db, a, item, seat, now=now)
            if refused is None:
                reason, held_by = "held", item.claimed_by
            else:
                reason, held_by = refused
            out[a.id] = {"item": item.key, "state": "taken", "reason": reason,
                         "held_by": held_by}
    return out, delegations


def dismiss_agent(db: Session, *, agent_id: str, undo: bool = False) -> Agent:
    """Hide an agent from the roster, or put it back. NEVER deletes.

    A row still holding work refuses: that agent is unfinished business, and hiding it would
    lose the one thing the roster exists to surface — a lease no living agent can finish, or a
    branch only a human can resolve.
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise ValueError(f"unknown agent: {agent_id}")
    if not undo:
        held = db.scalars(select(Item).where(Item.claimed_by == agent_id)).all()
        # The derived definition, so this guard covers the DEAD agent too (GRPH-396). While
        # the flag was a column written only by `quarantine()`, Dismiss went straight through
        # on a crashed agent that had left a branch — exactly the row an operator dismisses.
        if held or has_orphaned_branch(agent, presence_state(agent)):
            raise ValueError(
                f"{agent_id} still holds "
                + (f"{len(held)} item(s)" if held else "an unmerged branch")
                + " — release it first, or it disappears with the work still attached")
    agent.dismissed_at = None if undo else datetime.now(timezone.utc)
    db.commit()
    db.refresh(agent)
    return agent


def restore_on_work(db: Session, agent_id: str) -> None:
    """An agent that takes work is not gone, whatever the roster was told. Called from the one
    path that hands out a lease.

    The refusal in `dismiss_agent` guards work held at that INSTANT; this is the same invariant
    arriving late. On the real roster the two states overlap — of 24 rows, 8 were heartbeating
    within seconds — so an agent dismissed while idle can claim a minute later, and without
    this the roster would hide a live lease.

    PRESENCE IS DELIBERATELY NOT ENOUGH. A heartbeat is also how an abandoned process behaves,
    and restoring on one would make a chatty idle agent impossible to dismiss — which is most
    of what dismissal is for. Taking work is the act that has to be visible.
    """
    agent = db.get(Agent, agent_id)
    if agent is not None and agent.dismissed_at is not None:
        agent.dismissed_at = None
        db.commit()


def fleet_status(db: Session, project_id: str | None = None, *,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS,
                 minted_by: str | None = None,
                 caller_user_id: str | None = None,
                 collapsed: bool = False,
                 roster_only: bool = False,
                 release_offline: bool = True) -> dict:
    """The roster plus the clock every member must obey.

    The intervals travel WITH the roster on purpose: an agent that does not know the
    heartbeat cadence cannot stay alive, and making it read a constant out of documentation
    is how a fleet ends up with members that disagree about what alive means.

    `minted_by` adds the SEATS that agent issued, and it lives here rather than on a
    tool of its own for a reason that is not only budget: the roster's second question
    has always been "what became of the one I sent", and a seat's state is half that
    answer. §6's complaint is that `enrolled` reports "the consequences of revocation,
    never the transition" — an agent vanishing from the roster and a seat being revoked
    are the same event seen from two places, and separating them across two calls is
    what made the transition invisible.

    Omitted when not asked for, so nothing changes for an agent that does not mint.

    `caller_user_id` is the API key's owner (PRD-37 D14): their harness profile and the
    project's fleet policy ride on this roster because it is the call a supervisor already
    makes on every tick — no new tool, no schema property.

    `collapsed` (GRPH-1253) is the REST view: it returns what `collapse_roster` would make of
    the full roster, but loads only the agents that stay in it and counts the rest in SQL.
    MCP never sets it, so its output is unchanged.

    `roster_only` (GRPH-2301) is the `view=roster` read: the same roster without `measured`,
    `routing_guidance` or `probe_suggestions`. Those are the whole measured matrix — about
    371KB of a 382KB reply on a project with 53,792 agent rows — and building it on every
    worker-sizing poll timed drains out (`roster_unreadable`). The keys are ABSENT, not
    empty: an empty `measured` would read as "nothing measured", which is a different claim
    from "not asked for". Every other view still computes them.

    `release_offline` (GRPH-3278) defaults to the sweep. A Stack snapshot taken inside a
    PRD approval reads the roster with it off, so drawing the map does not commit.
    """
    from app.services import drains as drains_svc
    from app.services import fleet_matrix
    from app.services import fleet_profiles
    from app.services import projects as projects_svc

    # GRPH-850: release items held by offline agents BEFORE building the roster, so the
    # supervisor sees the freed rows on the same tick it detects the absence. Idempotent —
    # a second call on the same tick finds nothing to release.
    # GRPH-2675: the released ids ride back on the roster so a drain's pass summary can
    # count claims the sweep cleared instead of reading them as ordinary churn.
    requeued = (requeue_offline_items(db, project_id=project_id, lease_seconds=lease_seconds)
                if release_offline else [])
    # GRPH-2253: the project is read ONCE and held for the whole call. `item.key` in the
    # roster, `measured` and `policy_of` each reach for it, and the Session's identity map
    # holds rows weakly — so whether each of those was a fresh SELECT or a map hit depended on
    # whether some other object happened to keep the row alive at that moment. The roster's
    # statement count moved by one between otherwise identical calls (23 vs 22 on CI).
    # Loaded after the requeue, whose release commits and would expire it.
    routing_project = db.get(Project, project_id) if project_id else None
    if collapsed:
        now = datetime.now(timezone.utc)
        counts = roster_counts(db, project_id, now=now, lease_seconds=lease_seconds)
        agents = list_agents(db, project_id, lease_seconds=lease_seconds, now=now,
                             where=~roster_clauses(db, now=now, lease_seconds=lease_seconds)[
                                 "collapsed"])
        by_role, online, total = counts["by_role"], counts["online"], counts["total"]
    else:
        # GRPH-2319: the MCP roster used to build EVERY agent in the project and keep them all —
        # 53,939 rows on the box, 8.5 s and 431 KB per call for 5 agents worth reading. It now
        # builds only the agents a supervisor can act on: present ones (and quarantined), any
        # agent holding a lease or a review claim whatever its presence — the dead holder is
        # the row a human most needs — and offline agents seen inside ROSTER_RECENT_SECONDS,
        # so a child that just finished is still matched to its row. The rest are counted in
        # SQL, so `total` and `online` still cover the whole table.
        #
        # Counted BY ROLE, not just totalled. "4 agents online" is the same number whether it
        # is a balanced fleet or four workers with nobody to review them, and those need
        # opposite actions — the second is a review queue about to back up. `all-in-one` is
        # reported beside the roles rather than folded into one of them, because an
        # unspecialised agent is the DEFAULT posture and showing it as a worker would
        # misdescribe the commonest deployment. Pre-merge "reviewer" agents resolve to
        # "worker" on read (S3 D-b) — `roster_counts` applies the same rule.
        now = datetime.now(timezone.utc)
        counts = roster_counts(db, project_id, now=now, lease_seconds=lease_seconds)
        agents = list_agents(db, project_id, lease_seconds=lease_seconds, now=now,
                             where=listed_clause(db, now=now, lease_seconds=lease_seconds))
        by_role, online, total = counts["by_role"], counts["online"], counts["total"]
    seats = list_enrolments(db, project_id, minted_by=minted_by) if minted_by else None
    matrix = {} if roster_only else _measured_block(db, project_id, routing_project)
    return {
        "agents": agents,
        **({"collapsed": counts["collapsed"]} if collapsed else {}),
        **({"seats": seats} if seats is not None else {}),
        "online": online,
        "total": total,
        "by_role": by_role,
        "posture": "fleet" if any(by_role[r] for r in ROLES) else "single-agent",
        "roles": list(ROLES),
        "presence_ttl_seconds": presence_ttl_seconds(lease_seconds),
        "heartbeat_interval_seconds": heartbeat_interval_seconds(lease_seconds),
        **fleet_profiles.attach(db, {}, user_id=caller_user_id, project_id=project_id),
        **matrix,
        # GRPH-2675: item ids whose claim the offline sweep cleared on THIS call. Always
        # present: empty means nothing was released, not that nobody looked. A drain counts
        # these per pass so a planner sees a live holder's claim being cleared.
        "requeued": requeued,
        # GRPH-950: unstarted work that a blocker keeps out of every claim path — above all
        # the dependents `gbfleet until` holds while their dependency's PR is unmerged
        # ("waiting on #397 to merge"). The roster showed who is working; it could not show
        # what is waiting, so a held dependent was indistinguishable from one nobody wanted.
        # Always present: empty means nothing is held, not that nobody looked.
        "held": held_items(db, project_id),
        # GRPH-951: what each item in review keeps out of reach, by file. A review member
        # holds its own touchpoints and nothing else; "SA-576 holds CueQueue.tsx,
        # styles/queue.css" is the sentence an operator watching an idle wave needed and
        # could not read anywhere. Always present: empty means nothing is in review.
        "review_holds": review_holds(db, project_id),
        # GRPH-2427: items in review held by a dependency that cannot clear, both named.
        # Always present: empty means it looked and found none.
        "deadlocks": items_svc.dependency_deadlocks(db, project_id=project_id),
        # GRPH-1003: this deployment's tier map — which model each harness runs for a tier.
        # It rides here because the supervisor reads it at wave start on the call it already
        # makes, and because a wave's routing must be READ rather than inferred from the wheel
        # version: two boxes on one release can now route differently, by design.
        # Always present, and an empty `overrides` means the packaged matrix governs — a
        # different claim from "the server could not be reached", which never gets this far
        # (`gbfleet.mcp.read_status` catches that and spells it out instead).
        "tier_map": fleet_matrix.overrides_for(db, project_id),
        # GRPH-1109 (PRD-P57 S2): the branch the supervisor's merge rule watches, on the call
        # it already makes. `{ref, source}`, never a bare null: `unmeasured` means no rule is
        # installed, and nothing here infers `main`.
        "release_ref": projects_svc.release_ref_view(db, project_id),
        **_line_unready(db, project_id),
        # GRPH-2394 (P122 "Drain record"): this project's drain records, read on the call the
        # supervisor already makes each cycle, so a scope `add_to_drain` wrote lands with no
        # restart. Always present: `[]` means this project has no drain, not "not looked at".
        "drains": drains_svc.list_drains(db, project_id),
        # GRPH-3503: live drains that did not declare `review_keys`. Always present:
        # `[]` means it looked and found none, not that nobody looked.
        "stale_review_key_drains": drains_svc.stale_review_key_drains(agents),
    }


def _measured_block(db: Session, project_id: str | None, routing_project) -> dict:
    """`measured`, `routing_guidance` and `probe_suggestions` for `fleet_status` (GRPH-2301).

    The expensive half of the roster, split out so `view=roster` can skip it whole.

    GRPH-2792: both reads are memoised in this process (`delegation.measured`,
    `delegation.probe_suggestions`). A repeat call inside the ceiling re-reads the
    attempt watermark and does not rebuild the matrix. The guidance text is graded
    from that memo, so it stays with the cells it was graded from.
    """
    from app.services import delegation as delegation_svc

    measured = delegation_svc.measured(db, project_id)
    routing_tag = (getattr(routing_project, "tag", None) or getattr(routing_project, "name", None)
                   or project_id or "all projects")
    return {
        # PRD-41 D5: per vendor × model × capability, with `n`, `bands` and a `layer`.
        # The supervisor's matrix scores measured axes only past its own sample floor;
        # this side states counts. `probe_suggestions` is a list, empty when nothing is
        # new — an absence is not a clean "no probes needed" if we never looked, so the
        # key is always present on every view that computes it (all but `roster`).
        "measured": measured,
        # The routing table gbfleet is served, graded on the server (PREFER / OK / AVOID /
        # PROBE) from the same `measured` cells above. The Harness page's Guidance tab shows
        # this exact string; it does not grade anything itself.
        "routing_guidance": harness_svc.routing_guidance_text(
            harness_svc._routing_from_measured(measured, floor=harness_svc.FLOOR),
            project_tag=routing_tag, window_days=harness_svc.WINDOW_DAYS,
            floor=harness_svc.FLOOR, generated_at=_routing_stamp()),
        "probe_suggestions": delegation_svc.probe_suggestions(db, project_id),
    }


def _line_unready(db: Session, project_id: str | None) -> dict:
    """`{"line_unready": [{id, missing}]}` for a project with a maintenance line (GRPH-1839).

    The server already computes which line items are out of the claim pool for lacking an
    acceptance clause or a touchpoint (`items.unready_line_items`), but returned it only on a
    line seat's `claim_cluster`, which a planner and a supervisor never call. Four fixes sat
    unclaimable for days with nothing a planner reads saying so. An empty list means it
    looked and found none; the key is absent only when the project has no line (or the call
    is not scoped to one project), so absence is never read as "all ready".
    """
    from app.services import lines as lines_svc

    if not project_id or lines_svc.get_line(db, project_id) is None:
        return {}
    return {"line_unready": items_svc.unready_line_items(db, project_id)}


def _routing_stamp() -> str:
    """Minute precision: the table changes when a delegation finishes, not every second."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


#: How long an offline agent that holds nothing stays on the roster in full (GRPH-1237). One
#: hour: long enough that an agent that just finished is still on screen when its operator
#: looks, short enough that a day of wave churn (hundreds of short-lived children, every one
#: offline minutes after it started) is counted rather than sent. Was 24h in GRPH-1229, which
#: still sent ~1,000 rows on a busy project.
ROSTER_RECENT_SECONDS = 3600

#: Why an agent was folded out of the roster payload; `collapsed_agents(kind=...)` pages each.
COLLAPSE_QUIET = "quiet"
COLLAPSE_ORPHANED = "orphaned"


def _collapse_kind(a: dict, cutoff: datetime) -> str | None:
    """Why this agent folds into a count, or None if it stays in full.

    Offline, holding nothing (no lease, no review claim), not dismissed — and then either only
    an orphaned branch is left of it, or it has been quiet past the window. A lease or review
    claim is NEVER collapsed: that is the unfinished business the roster exists to show. An
    orphaned branch alone is not: gbfleet children leave one behind after every merge, so
    keeping them all in full sent 3,429 of 4,182 rows (GRPH-1237). They have their own group,
    exact in count and paged on demand, as Live already groups them. A dismissed agent is not
    collapsed either: the view lists it under "dismissed", where it can be restored.
    """
    if a["state"] != "offline" or a["holdings"] or a.get("dismissed"):
        return None
    if a["branch_orphaned"]:
        return COLLAPSE_ORPHANED
    seen = a["last_seen_at"]
    if seen is None or _aware(datetime.fromisoformat(seen)) < cutoff:
        return COLLAPSE_QUIET
    return None


def collapse_roster(status: dict, *, now: datetime | None = None,
                    recent_seconds: int = ROSTER_RECENT_SECONDS) -> dict:
    """The REST roster: online, holding and recently-offline agents in full, the rest counted.

    `fleet_status` (MCP) is untouched; this narrows only the view's payload. The counts are
    exact — `collapsed.count` plus `len(agents)` is `total` — and `collapsed.by_kind` says how
    many were folded for each reason, so nothing is truncated silently. The folded rows are
    listed on demand by `collapsed_agents`. Seats are narrowed the same way: unused and expired
    ones (actionable) stay, consumed and revoked ones are counted in `seats_collapsed`.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=recent_seconds)
    kept, gone = [], []
    by_kind = {COLLAPSE_QUIET: 0, COLLAPSE_ORPHANED: 0}
    for a in status["agents"]:
        kind = _collapse_kind(a, cutoff)
        if kind:
            gone.append(a)
            by_kind[kind] += 1
        else:
            kept.append(a)
    by_role: dict[str, int] = {}
    for a in gone:
        by_role[a["active_role"]] = by_role.get(a["active_role"], 0) + 1
    return {
        **status,
        "agents": kept,
        "collapsed": {
            "count": len(gone),
            "by_state": {"offline": len(gone)},
            "by_kind": by_kind,
            "by_role": by_role,
            "recent_seconds": recent_seconds,
        },
    }


def collapse_seats(seats: list[dict]) -> dict:
    """Seats for the REST roster: the ones you can act on in full, the rest as exact counts."""
    kept = [s for s in seats if s["state"] in ("unused", "expired")]
    by_state: dict[str, int] = {}
    for s in seats:
        if s not in kept:
            by_state[s["state"]] = by_state.get(s["state"], 0) + 1
    return {"seats": kept, "seats_collapsed": {"count": sum(by_state.values()),
                                               "by_state": by_state}}


def collapsed_agents(db: Session, project_id: str | None, *, offset: int = 0,
                     limit: int = 100, kind: str | None = None) -> dict:
    """One page of the agents `collapse_roster` folded away, optionally of one `kind`."""
    now = datetime.now(timezone.utc)
    c = roster_clauses(db, now=now)
    want = c["collapsed"]
    if kind == COLLAPSE_ORPHANED:
        want = and_(want, c["orphaned"])
    elif kind == COLLAPSE_QUIET:
        want = and_(want, ~c["orphaned"])
    elif kind is not None:
        want = and_(want, False)
    count = select(func.count()).select_from(Agent).where(want)
    if project_id:
        count = count.where(Agent.project_id == project_id)
    return {"total": db.scalar(count) or 0, "offset": offset, "limit": limit,
            "agents": list_agents(db, project_id, now=now, where=want, limit=limit,
                                  offset=offset)}


def _branch_ref_name(ref: str) -> str:
    """The branch name of a ref: `refs/heads/` and a single `origin/` stripped."""
    text = (ref or "").strip()
    if text.startswith("refs/heads/"):
        text = text[len("refs/heads/"):]
    if text.startswith("origin/"):
        text = text[len("origin/"):]
    return text


def branch_equals_base(db: Session, project_id: str | None, branch: str) -> str:
    """The measured gitops base name when `branch` names that ref, else "".

    GRPH-1843. The server has no git, so "the branch equals its base" is this name
    comparison. An unset base is not a match: absence is not "equals main", and
    refusing every review on an unmeasured project would stop the fleet. `origin/`
    is stripped from both sides so `origin/main` and `main` are one ref.
    """
    name = _branch_ref_name(branch)
    if not name or not project_id:
        return ""
    project = db.get(Project, project_id)
    if project is None:
        return ""
    from app.services import gitops as gitops_svc
    base = gitops_svc.base_branches(db, [project]).get(project.id)
    if not isinstance(base, str) or not str(base).strip():
        return ""
    base_name = _branch_ref_name(str(base))
    if name == base_name:
        return base_name
    return ""


def review_holds(db: Session, project_id: str | None) -> list[dict]:
    """Items in `review` and the declared areas each holds while it waits (GRPH-951).

    Declared only. Predicting areas embeds the item's text, and the roster is read every
    supervisor tick; an item with none says so rather than listing a guess.
    """
    out = []
    for it in items_svc.list_items(db, project_id=project_id, status="review"):
        areas = list(it.touchpoints or [])
        out.append({
            "id": it.key, "holds": areas,
            "detail": (f"{it.key} holds {', '.join(areas)}" if areas
                       else f"{it.key} declares no touchpoints; its hold is predicted"),
        })
    return out


def held_items(db: Session, project_id: str | None) -> list[dict]:
    """Backlog/next items carrying a `blocker`, with the blocker as the reason."""
    return [
        {"id": it.key, "title": it.title, "waiting_on": it.blocker}
        for it in items_svc.list_items(db, project_id=project_id, open_only=True)
        if it.status in ("backlog", "next") and (it.blocker or "").strip()
    ]


# ---- D2: the call gate ---------------------------------------------------------------------
#
# Which role a tool requires. Absent from this map = no role requirement, which is the correct
# default for reads and for the tools every role shares (`get_context`, `search_items`, …).
#
# **Enforced at CALL time, not by trimming the manifest** (PRD-17 D-b). `tools/list` is fetched
# once at client connect, BEFORE `register_agent` has run, and this endpoint returns single
# JSON with no SSE — so there is no channel to push `notifications/tools/list_changed` when a
# role is later assigned. A manifest can only fail to mention a tool; the gate refuses it.
TOOL_ROLES: dict[str, tuple[str, ...]] = {
    # Mint, list and retire are ONE capability with one scope (PRD-22 §6), so retiring
    # is gated exactly as minting is. The containment argument is the same and it is
    # structural: a planner cannot build, so it has no authored work that revoking its
    # own seats could launder.
    "retire_wave": ("planner",),
    # The orchestrator plans; it does not quietly do the work.
    "claim_next": ("worker",),
    "next_cluster": ("worker",),
    "claim_cluster": ("worker",),
    # The release verb is one verb for whichever hold you have, not one per role (GRPH-429).
    # S3 merged reviewer into worker, so the reviewer entry collapsed to worker alone.
    "release_item": ("worker",),
    # `heartbeat` is NOT here, and was, which is the bug. It does two jobs: extend an item
    # LEASE and extend agent PRESENCE. Grouping it with the claiming tools gated both — so a
    # reviewer or planner was refused the only call that keeps it on the roster, registered
    # fine, and vanished 150s later while its terminal sat open and healthy. Found on the
    # PRD-17 walk: `role_refused ... heartbeat` for the reviewer AND the planner, minutes
    # apart. The lease half needs no role gate because it is already bounded by ownership —
    # `items.heartbeat` only extends a lease the caller holds.
    # PRD authorship is the planner's.
    # S3 merged reviewer into worker: a worker now claims review, signs off, and bounces.
    # The self-review ban is keyed on authorship (`built_by != agent_id`), not on role,
    # so merging the roles costs no invariant that is keyed on authorship.
    "claim_review": ("worker",),
    # GRPH-3467: a spec reviewer is a worker; the planner has no use for the recording.
    "record_spec_review": ("worker",),
    "sign_off": ("worker",),
    # GRPH-1472: the planner (until) returns a red-CI review to its author once. It may not
    # `sign_off`: that stays worker-only, so a planner still cannot approve anything.
    "bounce": ("worker", "planner"),
    # Allocation is the planner's whole job. `propose_allocation` is a read and ungated so a
    # worker can see the shape of the fleet; committing it is not.
    "assign_role": ("planner",),
    # PLANNER-ONLY, and that restriction IS the safety argument rather than a check bolted
    # beside it. A worker that could mint would build an item, mint itself a reviewer seat,
    # register as a fresh agent — new id, new enrolment, therefore independent — and sign off
    # its own work, invisibly to an authorship ban keyed on agent id. Planners are refused
    # `claim_next` two entries up, so a planner has NO AUTHORED WORK TO LAUNDER. If this ever
    # gains a second role, that argument evaporates silently; a test asserts it does not.
    "mint_enrolment": ("planner",),
    # GRPH-2394 (P122 "Drain record"): only a planner adds a scope to a drain or removes one.
    # Adding one is what makes a supervisor mint seats for it, so it sits with minting.
    "add_to_drain": ("planner",),
    "remove_from_drain": ("planner",),
    # GRPH-2576. Opening or closing a project link is the planner's. A worker may
    # later file through a live link (GRPH-2577); it does not create or remove one.
    # A person removes through REST, which is not this gate.
    "create_project_link": ("planner",),
    "remove_project_link": ("planner",),
    # GRPH-1856. A planner opens a bench run: it mints seats on a scratch project, as it does
    # for a wave. A worker has no seats to mint.
    "bench": ("planner",),
    "create_prd": ("planner",),
    # GRPH-1681. Opening the project's one maintenance line is planner work over MCP; a
    # person does it through REST with the permission that accepts a request.
    "create_line": ("planner",),
    # GRPH-1275. The preamble is written by a person; the planner seat is the only agent role
    # near spec authorship, and `put_document` itself refuses an agent identity.
    "put_document": ("planner",),
    "put_preamble": ("planner",),
    # GRPH-1279: a set is opened and compiled by whoever builds the design; accepting it is
    # a different actor (later items).
    "open_design": ("planner", "worker"),
    "put_set_constraints": ("planner", "worker"),
    "confirm_tier": ("planner", "worker"),
    # GRPH-1280: compile and file as a builder; accepting is a person's, relayed by the planner.
    "compile_prompts": ("planner", "worker"),
    "put_canvas": ("planner", "worker"),
    "file_finding": ("planner", "worker"),
    "resolve_finding": ("planner", "worker"),
    # GRPH-1368: no accept tool remains; a set aligns to its PRD (spec_alignment).
    "update_prd": ("planner",),
    "decompose_prd": ("planner",),
    "grill_prd": ("planner",),
    # `answer_grill` joins its four siblings (GRPH-514). Authoring a PRD is planner work and
    # the other four verbs that do it — create, update, decompose, grill — have said so since
    # PRD-17. This one was ungated, which meant a worker mid-build could relay an answer into
    # an interrogation it is not part of.
    #
    # It does NOT change whether an AGENT may call it. AL-299 decided that deliberately —
    # `test_authority_gates.py` records the reason, "relays an author's answer into the grill;
    # recorded as agent-supplied" — and that stays true. Agent-callable and planner-only are
    # different axes, which is why `create_prd` has always been both.
    "answer_grill": ("planner",),
    # GRPH-1035. A WRITE that paints a Stack component cell green (or red). The agent with
    # the checkout reports findings the way `describe_code` reports structure, but a clean
    # scan at head is a quality claim about the running system — planners do not run
    # scanners and must not mint that badge. Reviewer-as-worker (PRD-39 S3) may still
    # report a scan it ran while reviewing; the self-review ban is authorship, not role.
    "record_scan": ("worker",),
    # PRD-62 S2 (GRPH-1248). Editing the org's entitlement registry decides what capacity
    # the fleet may route to — allocation input, so the planner's, like `assign_role`. A
    # worker that could register an entitlement could also point routing at itself.
    "set_entitlement": ("planner",),
    # PRD-62 S3 (GRPH-1249). The runner's own report of what happened on an entitlement it
    # holds — `headroom.report` refuses a reporter whose `entitlement_ids` does not name it;
    # a reviewer has no spawn to report.
    "report_entitlement_event": ("worker", "planner"),
    # PRD-62 S5 (GRPH-1480). The planner's count when a wave ends on capacity or leaves
    # work deferred to a vendor reset; the org rollup sums these, and absence is unknown.
    "report_utilization": ("planner",),
}

#: Prefix marking a tool that is open because NOBODY HAS ARGUED IT, as opposed to one that is
#: open for a stated reason. Both are entries in `OPEN_TOOLS`; only these are debt, and
#: `test_authority_gates.py` pins how many there may be so the list can shrink and not grow.
UNARGUED = "NOT ARGUED"

#: Why a tool carries NO role gate (GRPH-516).
#:
#: `TOOLS` already has a completeness guard: add a tool and you must classify it as a quality
#: gate or an authority one or the suite goes red. `TOOL_ROLES` had no equivalent, so the
#: default was silently "every role may call this", and forty tools reached that default
#: without anyone arguing for it. Some are certainly right; nobody could tell which from the
#: file. Every tool now appears in exactly one of these two maps, so a new one forces the
#: question rather than inheriting an answer.
#:
#: This records what is TRUE TODAY. It deliberately gates nothing new: `heartbeat` is the
#: warning — it was gated, that was the bug, and it broke presence for every reviewer and
#: planner, which registered fine and vanished 150s later. Four more gates today would be
#: four more chances to repeat that. The guard makes the next forty arrive already argued.
#:
#: The saving is not only about permissions. Role narrowing can only remove GATED tools, so
#: how complete `TOOL_ROLES` is bounds how much the session manifest can ever shrink — an
#: unargued list is also why the narrowing saves less than it looks like it should.
OPEN_TOOLS: dict[str, str] = {
    # ---- reads: the gate exists to stop ACTIONS, not sight -------------------------------
    # Every role has to be able to see the board it works on, and a role that could not read
    # would have to be told what it holds by another agent — which is a worse property than
    # anything reading could cost. None of these mutate.
    **{name: "a read; every role must be able to see the board it works on" for name in (
        "code_neighbors", "fleet_status", "generate_digest", "get_backlog", "get_code_map",
        "get_context", "get_item_details", "get_prd", "graph_query", "learning_loop",
        "list_projects", "prd_acceptance", "prd_coverage", "related_work", "search_code",
        "search_items", "search_memory", "get_lessons", "suggest_next",
        # GRPH-1035: Stack health overlay reads — never mutate, and every role looking at
        # the board must see whether a component is clean / has findings / never scanned.
        "scan_status", "scans_due",
        # PRD-62 S2: the entitlement registry read; the write is planner-gated above.
        "list_entitlements",
        # GRPH-P117: the tier routing savings rollup.
        "tier_savings",
        # GRPH-2986: the Flow page's read.
        "get_flow",
        # PRD-P63 S2a: the toggles read; there is no MCP write (D10).
        "get_rule_toggles", "unscoped_fixes",
        # P75 S1: any role may answer a peer's decision wait; the filer is refused in-service.
        "answer_wait",
        # GRPH-1275: document reads — governing specs, project-scoped, nothing written.
        "get_document", "search_docs",
        # GRPH-1279: the design-set read.
        "get_design_set",
    )},
    # GRPH-P104 S3: the PRD-link verbs. Every role is told of a link request or a thread
    # message on a PRD it works, so every role must be able to answer; authority is in the
    # service — writing the side's project, and a person for accept/decline/unlink/file by
    # default.
    **{name: "bounded in-service by the link's sides and the org's person-decides setting, "
             "not by role" for name in (
        "request_prd_link", "decide_prd_link", "post_comment", "list_threads",
        "file_suggested_item")},
    "setup_project": "a read despite the name — returns a checklist, changes nothing",
    "collision_clusters": "the divvy a planner allocates FROM; seeing the partition is not "
                          "taking from it, and a worker that could not see it would have to "
                          "be told which files are safe",

    # ---- the two whose absence is load-bearing -------------------------------------------
    "register_agent": "MUST stay open: a caller cannot hold a role before it registers, so "
                      "gating this deadlocks every agent at its first call",
    "heartbeat": "MUST stay open (PRD-17 walk): it extends agent PRESENCE as well as an item "
                 "lease. Gating it with the claiming verbs took reviewers and planners off "
                 "the roster 150s after they registered. The lease half needs no gate — it "
                 "only ever extends a lease the caller already holds",

    # ---- work verbs: bounded by ownership rather than by role ----------------------------
    "create_item": "any role may record work that needs doing; creating is not claiming",
    "request_review": "files a review item for an outside pull request, like create_item; filing is not reviewing",
    "recommend_ruling": "records a recommendation on a decision wait and nothing else (GRPH-3107): "
                        "the wait stays open, its dependents stay blocked, no claim moves",
    "update_item": "the worker's verb, and its authority is bounded by WORKER_STATUS_CEILING "
                   "and the branch write (GRPH-1031) below rather than by this map — a role "
                   "gate here would not add to it",
    "link_items": "a relation between two items is a statement about the work, not a claim "
                  "on it",
    "unlink_items": "the inverse of link_items and gated the same",
    "delegate": "writes what the caller ASKED a child to do and claims nothing (PRD-35 D3); "
                "a worker fanning out to a subagent delegates as much as a planner does, and "
                "the manifest tier — not a role — is what keeps it off a lone agent's list",

    # ---- shared context: memory and the code graph ---------------------------------------
    "propose_rule": "a suggestion, never an adoption (rules.person_adopts); a loosening is "
                    "flagged and a person adopts it alone, so no role gate adds to it",
    "add_memory": "memory is shared context; a role that could not contribute would make "
                  "every other role's context worse",
    "publish_memory": "promotes a shard already written; the authority question is the "
                      "human review gate on memory, not the caller's fleet role",
    "reject_memory": "the inverse of publish_memory and gated the same",
    "describe_code": "records what a symbol is. The code graph is shared context and a "
                     "worker is the role that has just read the code",
    "link_code": "attaches a path to an item — a statement about work already claimed",
    "unlink_code": "the inverse of link_code and gated the same",
    "report_graphban_issue": "feedback about Graphban itself, to its maintainers. It touches "
                             "no project data, so no project role bears on it",
    "list_project_links": "every role that files or waits across a link has to see "
                          "whether it is open or gone; a role that could not read that "
                          "would treat a removed link as if nobody had looked",
    "put_contract": "both ends of a link write or file a contract change, and a worker "
                    "on either project has to; a planner gate would hide the owning side's edit",
    "get_contract": "both ends read the contract the link carries, including a worker "
                    "whose brief must include it; a role that could not read it would omit the spec",

    # ---- open, and NOBODY HAS ARGUED IT (GRPH-516) ---------------------------------------
    # Each of these is a candidate the ticket names and none is obvious. They are recorded as
    # debt rather than given an invented rationale, because a fabricated argument here reads
    # exactly like a considered one and would close the question wrongly.
    "close_prd": f"{UNARGUED}: terminal and irreversible. test_authority_gates argues it is a "
                 f"quality gate, which is the human-vs-agent axis — it says nothing about a "
                 f"worker closing a PRD mid-build",
    "request_rebaseline": f"{UNARGUED}: asks for new governing intent, beside update_prd "
                          f"which is planner-only",
    "propose_allocation": f"{UNARGUED}: the orchestrator planning a fleet allocation, beside "
                          f"assign_role and mint_enrolment which are planner-gated",
    "submit_verdict": f"{UNARGUED}: review-shaped, while sign_off and bounce are "
                      f"worker-only",
    "review_recommendation": f"{UNARGUED}: approves or rejects a proposed artifact — the "
                             f"human boundary, and which fleet role may stand at it is "
                             f"undecided",
    "create_project": f"{UNARGUED}: self-host only and already refused once an instance is "
                      f"linked, but no argument records which roles may create one",
    "extract_lessons": f"{UNARGUED}: distils an item into memory. Reads like worker work "
                       f"and is gated as nobody's",
}


# `update_item` is special: the tool is a worker's, but ONE argument on it is not. A worker
# moves work as far as `review` and no further — `done` is the reviewer's word, and letting a
# worker write it would make the self-review ban decorative while leaving every test green.
WORKER_STATUS_CEILING = "review"
_BEYOND_WORKER = ("done",)


def seat_of(db: Session, agent: Agent | None):
    """The enrolment an agent holds, or None."""
    if agent is None or not agent.enrolment_id:
        return None
    return db.get(Enrolment, agent.enrolment_id)


def agent_for_session(db: Session, session_id: str | None) -> Agent | None:
    """The one live agent registered on this MCP connection, or None (PRD-19 E9a, PRD-34 D3).

    None means "cannot say", never "nobody": a client that sends no header, a connection with
    no registered agent, an expired seat, and — deliberately — TWO live agents on one
    connection all land here. An orchestrator and the subagent it spawns can share a
    transport, and guessing between them would trim one's manifest for the other and put one
    agent's calls under the other's name on the Live feed. Both consumers (`_session_role`
    in the dispatcher and the feed's attribution) read this one function so they cannot drift.
    """
    if not session_id:
        return None
    rows = db.scalars(select(Agent).where(Agent.mcp_session_id == session_id,
                                          Agent.dismissed_at.is_(None))).all()
    live = [a for a in rows if presence_state(a) != "offline"]
    if len(live) != 1:
        return None
    agent = live[0]
    # An expired seat grants no role, so it must not narrow the manifest either — the agent
    # needs `fleet_status` to collect the directive telling it to re-enrol.
    if session_expired(db, agent):
        return None
    return agent


def session_expired(db: Session, agent: Agent | None) -> bool:
    """Did this agent's SEAT stop being valid under it?

    Ending a wave revokes seats rather than credentials (PRD-19 D-e), which is the whole
    reason a credential no longer has to be per-wave: the config keeps authenticating and only
    the grant goes away.
    """
    seat = seat_of(db, agent)
    return seat is not None and enrolment_state(seat) != "consumed"


def role_for_call(db: Session, *, api_key, agent_id: str | None) -> tuple[str, str | None]:
    """The role this call carries, and the agent it belongs to (or None).

    Falls back to the KEY's ceiling when no registered agent is named. That keeps every
    existing single-agent setup working — a key eligible for all three roles is refused
    nothing, which is exactly the pre-PRD-17 behaviour — while still binding a RESTRICTED key,
    so `roles: ["worker"]` cannot be escaped by simply never calling `register_agent`.

    A sign-in credential (GRPH-3073) carries `SIGNIN_ROLE` whatever `agent_id` names: it
    holds no role, so naming an agent — its own or anybody's — cannot lend it one.
    """
    if is_signin_credential(api_key):
        return SIGNIN_ROLE, None
    if agent_id:
        agent = db.get(Agent, agent_id)
        if agent is not None:
            # THE SEAT IS THE GRANT, so losing it loses the role — not by rewriting
            # `active_role`, which stays as the record of what this agent held, but by
            # resolving to a role no tool requires. Ending a wave therefore stops an agent
            # working without touching the credential it authenticates with.
            if session_expired(db, agent):
                return "expired", agent.id
            # An all-in-one agent is unrestricted, exactly as it was before it registered.
            # Its ceiling is still the credential's, so a narrowed key cannot reach this.
            if agent.active_role == ALL_IN_ONE:
                return "*", agent.id
            # Pre-merge "reviewer" resolves to "worker" on read (S3 D-b).
            return _resolve_stored_role(agent.active_role), agent.id
    allowed = eligible_roles(api_key)
    if len(allowed) == 1:
        return allowed[0], None
    # An unrestricted credential with NO live specialised agents is the single-agent posture:
    # unrestricted, exactly as before PRD-17. But if this credential is running a fleet, an
    # anonymous call cannot be assumed to be the unrestricted one — that assumption is how a
    # worker wrote `done` on the acceptance walk. `update_item` did not even ADVERTISE
    # `agent_id`, so the gate was unreachable through the published schema and every test that
    # "proved" it passed the parameter by hand.
    if _has_specialised_agents(db, api_key):
        return "unidentified", None
    return "*", None


def _has_specialised_agents(db: Session, api_key) -> bool:
    """Does this credential have a LIVE agent holding a narrowed role?

    Live matters: yesterday's dead fleet must not lock out today's single agent. Cheap — one
    indexed lookup on a column already loaded for the roster.
    """
    key_id = getattr(api_key, "id", None)
    if not key_id:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=presence_ttl_seconds())
    return db.scalar(
        select(Agent.id)
        .where(Agent.api_key_id == key_id, Agent.active_role.in_(ROLES),
               Agent.last_seen_at >= cutoff)
        .limit(1)) is not None


def check_tool_role(db: Session, *, tool: str, api_key, agent_id: str | None,
                    args: dict | None = None) -> None:
    """Raise `authz.Forbidden` when this caller's role may not make this call.

    Deliberately raises the EXISTING error rather than a new class: the dispatcher already
    maps `Forbidden` to a JSON-RPC tool error with the stable `unauthorized` code, so an agent
    that already handles refusals needs no new branch. The `hint` is the machine-readable
    next step (AL-47), so a refused agent can act without parsing prose.
    """
    from app.security import authz

    role, resolved = role_for_call(db, api_key=api_key, agent_id=agent_id)
    if role == "*":
        return
    if role == SIGNIN_ROLE:
        _check_signin_call(tool, args)
        return

    who = resolved or f"key {getattr(api_key, 'name', '') or getattr(api_key, 'id', '?')}"

    # GRPH-1129. A project write key is enough to file a scan — CI and operators do not
    # register fleet seats. Key-only MCP calls stamp the credential (`caller_identity`);
    # `agent_id` is optional provenance when a worker ran the scan. Planners still do not
    # record scans; missing or invalid keys fail auth before this runs.
    if tool == "record_scan":
        if role == "unidentified":
            return
        if role == "planner":
            raise authz.Forbidden(
                f"planners do not record scans; {who} is registered as 'planner'",
                hint="register as a worker or call without agent_id to attribute the credential",
            )

    required = TOOL_ROLES.get(tool)
    if role == "unidentified" and (required or (tool == "update_item"
                                                and (args or {}).get("status") in _BEYOND_WORKER)
                                  or (tool == "update_item" and _writes_branch(args))
                                  or (tool == "release_item"
                                      and (args or {}).get("to_status", "next") in _BEYOND_WORKER)):
        # The evidence sentence is true of `update_item` only. `claim_next` and the
        # other role-gated tools have no evidence fields, and attaching the sentence
        # there tells the caller a write exists that the tool cannot do (GRPH-934).
        message = (
            f"{tool} needs to know which agent is calling: this credential is running a fleet, "
            "so an unidentified caller cannot be assumed to be unrestricted"
        )
        if tool == "update_item":
            message += (
                ". Only this call is gated — evidence and other fields write without an identity"
            )
        raise authz.Forbidden(message, hint=_identify_hint(api_key, tool, args))
    if required and role == "expired":
        # An expired session grants NO role, so every role-gated tool refuses — but only
        # those. The shared reads stay open deliberately: `fleet_status` is how the agent
        # collects the `session_expired` directive telling it to re-enrol, and refusing that
        # too would make the remedy unreachable from inside the agent. Found by the test for
        # the directive, which could not receive one.
        raise authz.Forbidden(
            f"{who}'s enrolment is no longer valid — the wave ended, or the seat was revoked "
            f"— so {tool} has no role behind it",
            hint="register again with a fresh enrolment code from the Fleet view")
    if required and role not in required:
        raise authz.Forbidden(
            f"{tool} requires role {' or '.join(repr(r) for r in required)}; "
            f"{who} is registered as {role!r}",
            hint=_hint_for(tool, role),
        )

    # The argument-level ceiling. A worker may call `update_item`; it may not write `done`.
    if tool == "update_item" and role == "worker":
        status = (args or {}).get("status")
        if status in _BEYOND_WORKER:
            raise authz.Forbidden(
                f"update_item(status={status!r}) is beyond the worker ceiling; "
                f"{who} is registered as 'worker'",
                hint="move it to 'review'; the self-review ban gates sign-off",
            )

    # GRPH-1031. `branch` is identity. A worker rewriting it under a live reviewer is
    # how GRPH-946's "reviewer has nothing to read" comes back. Empty is not a write,
    # so a worker sending `branch=""` must not be refused for a field it did not set.
    # GRPH-2006: `clear_branch` is the explicit clear, and the same rewrite.
    if tool == "update_item" and (str((args or {}).get("branch") or "").strip()
                                  or (args or {}).get("clear_branch") is True):
        if role == "worker":
            raise authz.Forbidden(
                f"update_item(branch=…) is planner/supervisor work; "
                f"{who} is registered as 'worker'",
                hint="a planner or the supervisor that cut the tree retargets the branch",
            )
        if role == "unidentified":
            raise authz.Forbidden(
                "update_item(branch=…) needs to know which agent is calling: this "
                "credential is running a fleet, so an unidentified caller cannot be "
                "assumed to be a planner",
                hint=_identify_hint(api_key, tool, args),
            )

    # `release_item` is how a worker hands work back — the release verb is shared across
    # holds, not a second peer to `sign_off`. A worker may release to `next`/`backlog`;
    # but not to anything beyond the review ceiling, or it undoes that ceiling entirely.
    if tool == "release_item" and role == "worker":
        to_status = (args or {}).get("to_status", "next")
        if to_status in _BEYOND_WORKER:
            raise authz.Forbidden(
                f"release_item(to_status={to_status!r}) is beyond the worker ceiling; "
                f"{who} is registered as 'worker'",
                hint="release_item does not write `done`; the self-review ban gates sign-off",
            )


#: The rule a signed-in client's refusals name (GRPH-3073, `services/rules.py`).
SIGNIN_RULE = "keys.signin_core_tools"


def _signin_refused(tool: str, why: str = "") -> NoReturn:
    """Refuse a signed-in client `tool`, naming `SIGNIN_RULE` (the one raise for the rule)."""
    from app.errors import Refused

    # GRPH-3074: the refusal itself says what CAN make the call, not only the hint — a
    # client that renders the detail and drops the hint still tells its person the way on.
    raise Refused(403, f"{tool} is not available to a signed-in client{why}; an API key "
                       "or a fleet seat can make this call",
                  rule_id=SIGNIN_RULE,
                  hint="a signed-in client has no planner or worker role; use an API key "
                       "or a fleet seat for fleet work")


def _check_signin_call(tool: str, args: dict | None) -> None:
    """The whole gate for a signed-in client (GRPH-3073): the core tools and nothing else.

    It holds no role, so the fleet's tools refuse it, and the ceilings a worker is held to
    hold it too — `update_item` may not write `done` or the branch, or the client could
    finish work through the door `sign_off` closes to it.
    """
    if signin_refuses(tool):
        _signin_refused(tool)
    if tool == "update_item" and (args or {}).get("status") in _BEYOND_WORKER:
        _signin_refused(tool, f" with status {(args or {}).get('status')!r}")
    if tool == "update_item" and _writes_branch(args):
        _signin_refused(tool, " with a branch write")


def _writes_branch(args: dict | None) -> bool:
    """`update_item` writes the branch: a non-empty `branch`, or `clear_branch` (GRPH-2006).

    Empty `branch` is not a write. The explicit clear is, and it is the same identity
    rewrite a retarget is, so it clears for the same roles.
    """
    a = args or {}
    return bool(str(a.get("branch") or "").strip()) or a.get("clear_branch") is True


def _identify_hint(api_key, tool: str, args: dict | None = None) -> str:
    """The route to an identity, naming the role that clears THIS call (GRPH-934).

    "Pass the agent_id register_agent returned" was a dead end for the session that hit it
    most: a planner driving the board on the fleet's own credential, which never registered
    because nothing it does needs a seat. `get_context` and `gban whoami` have no agent_id to
    give it. It does not need an enrolment code — this refusal only fires on a credential
    eligible for several roles, and `register_agent` without one grants a role the credential
    already permits.

    The role is the one the refused call needs, not a fixed planner. `update_item(status=
    "done")` and `update_item(branch=…)` clear for a planner; a worker is past the ceiling
    on both, so a worker hint would be refused again. Every other tool on this gate is in
    `TOOL_ROLES`, and naming planner for `claim_next` registers a planner that is still
    unauthorized ("claim_next requires role 'worker'"). A hint that names a route the call
    cannot take is the same dead end, reworded.
    """
    role = _role_that_clears(tool, args)
    if role not in eligible_roles(api_key):
        role = ""
    how = f"register_agent(role_hint={role!r})" if role else "register_agent"
    return (f"pass agent_id. A session that never registered gets one from {how} — no "
            "enrolment code needed on this credential — then passes the agent_id it returns")


def _role_that_clears(tool: str, args: dict | None) -> str:
    """The role a registration must hold for this call to pass the identity gate.

    `update_item` is open to every role. The unidentified refusal on it is the ceiling:
    `done` and a non-empty `branch` are planner work, so registering as worker would clear
    the identity check and fail one line later. A tool in `TOOL_ROLES` clears for a role
    that map allows. Worker is preferred where the tool accepts one — that is every worker
    tool on this gate, including `release_item`, whose `done` ceiling is a later refusal
    and not this one.
    """
    if tool == "update_item" and (
        (args or {}).get("status") in _BEYOND_WORKER
        or _writes_branch(args)
    ):
        return "planner"
    required = TOOL_ROLES.get(tool) or ()
    if "worker" in required:
        return "worker"
    if required:
        return required[0]
    return ""


def tools_off_limits(role: str) -> list[str]:
    """The gated tools this role will be refused, sorted.

    The manifest cannot say this. `tools/list` is fetched at connect, before any role exists,
    so a fleet agent holds the full list all session and finds the boundary by walking into
    it — three refusals in a row is also how `quarantine` decides an agent has stopped
    listening, so discovering the edge by trial is not free.

    This is NOT a security surface and must never be read as one: it names what WILL be
    refused, and the refusal itself is what enforces it. An agent that ignores this list is
    exactly as constrained as one that reads it.

    All-in-one is unrestricted, so the honest answer for it is an empty list rather than a
    reassuring sentence.

    Pre-merge "reviewer" resolves to "worker" on read (S3 D-b).
    """
    role = _resolve_stored_role(role)
    if role == ALL_IN_ONE or role not in ROLES:
        return []
    return sorted(name for name, allowed in TOOL_ROLES.items() if role not in allowed)


def _hint_for(tool: str, role: str) -> str:
    if role == "worker":
        return "your work moves to review; the self-review ban gates sign-off"
    if role == "planner":
        return "planners allocate rather than claim; use propose_allocation"
    return "call fleet_status to see the roles this project has available"


# How many refusals in a row before an agent is quarantined. A drifting agent that holds a
# cluster while producing nothing is strictly worse than no agent — it blocks the divvy. Not a
# setting: pick one number and let somebody hit it.
QUARANTINE_AFTER_REFUSALS = 3


def record_refusal(db: Session, *, agent_id: str | None, tool: str = "",
                   reason: str = "") -> int:
    """Count a refusal against an agent, remember what it was, and return the running total.

    Counted on the AGENT, not the key: a key may carry several terminals, and quarantining
    all of them because one drifted would take down the healthy ones with it.

    The REASON is kept too (GRPH-774). The count alone made the roster say "idle worker" for
    an agent being told no on every planner-only call it made, and diagnosing one took a
    database query against the events table. `{tool, reason}` on the row is the difference
    between a fleet a human can read and one they have to interrogate.
    """
    if not agent_id:
        return 0
    agent = db.get(Agent, agent_id)
    if agent is None:
        return 0
    caps = dict(agent.capabilities or {})
    count = int(caps.get("refusals", 0)) + 1
    caps["refusals"] = count
    agent.capabilities = caps
    agent.last_refusal = {"tool": tool, "reason": reason, "count": count,
                          "at": datetime.now(timezone.utc).isoformat()}
    db.commit()
    return count


def clear_refusals(db: Session, agent_id: str | None) -> None:
    """A successful call means the agent is complying again. Consecutive is the property that
    matters — three refusals spread across a productive hour is a client with one stale code
    path, not an agent that has stopped listening."""
    if not agent_id:
        return
    agent = db.get(Agent, agent_id)
    if agent is None or not ((agent.capabilities or {}).get("refusals") or agent.last_refusal):
        return
    caps = dict(agent.capabilities or {})
    caps.pop("refusals", None)
    agent.capabilities = caps
    # Cleared with the count, because a stale reason next to a zero count reads as a live
    # problem — which is the same defect this was added to fix, pointing the other way.
    agent.last_refusal = None
    db.commit()


def _release_to_open(db: Session, item: Item, status: str = "next") -> str:
    """Move a released item to `status` without leaving a live blocker on it (GRPH-1970).

    The fleet's release paths write `status` directly, so they never reach GRPH-1961's
    `reconcile_blocker_status`, and an `in_progress` row may carry a blocker. Landing that
    row on `backlog`/`next` as-is is the state GRPH-1961 exists to prevent: unready, with
    no `blocked` status to show it. The same rule as leaving `blocked` applies: while the
    blocker waits on an open item or a typed wait the row goes `blocked` instead; otherwise
    the blocker clears and its text is kept as a note. Mutates without committing.
    """
    if status == "next":
        # GRPH-3485. A held row that never started (`backlog` or `blocked` with a holder) and
        # has no type is not put in `next` by a release. A row leaving in_progress is.
        status = items_svc.next_or_held(item)
    current = (item.blocker or "").strip()
    if not current:
        item.status = status
        return status
    if items_svc.blocker_open_waits(db, item, current):
        item.status = "blocked"
        return "blocked"
    left = item.status
    item.blocker = ""
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "note",
        "detail": f"blocker cleared on leaving {left}: {current}",
    }])
    item.status = status
    return status


def quarantine(db: Session, agent_id: str) -> dict:
    """Stop an agent that has stopped listening: release its work and take it off the fleet.

    Called after `QUARANTINE_AFTER_REFUSALS` consecutive refusals — an agent that keeps
    calling its old role's tools after a directive is a drifting agent, and one holding a
    cluster while producing nothing is strictly worse than no agent at all, because it blocks
    the divvy for everyone else.

    **Only ever reached by an agent that is demonstrably alive.** Refusal and network silence
    are indistinguishable to a server, so silence is left entirely to the presence clock; this
    path requires the agent to be actively calling tools and being told no.

    Recorded as `quarantined` rather than backdating `last_seen_at` into the past. Backdating
    would make the roster claim we had not seen an agent that had just called us — falsifying
    the one field the server actually knows to be true.
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        return {"quarantined": False}

    released = []
    cleared: list[tuple[Item, str]] = []
    for it in db.scalars(select(Item).where(Item.claimed_by == agent.id)).all():
        holder = it.claimed_by
        it.claimed_by = None
        it.claimed_at = None
        it.assignee = ""
        if it.status == "in_progress":
            _release_to_open(db, it)
        released.append(it.id)
        cleared.append((it, holder))
    reservations = db.scalars(
        select(AreaReservation).where(AreaReservation.agent_id == agent.id)).all()
    for row in reservations:
        db.delete(row)

    agent.state = "quarantined"
    db.commit()
    _record_claim_release_events(db, cleared, "quarantine")
    # Derived, not written (GRPH-396). A quarantined agent that declared a branch left it
    # behind — and so does a dead one, which is what writing it here could never say.
    return {"quarantined": True, "released_items": released,
            "released_reservations": len(reservations),
            "branch_orphaned": has_orphaned_branch(agent, "quarantined")}


# ---- D3: review, sign-off, and the self-review ban -----------------------------------------

class SelfReview(Exception):
    """An agent tried to pass its own work. Raised rather than returned, because every call
    site must handle it — a caller that ignores a `False` return would sign the item off."""


# What an agent may declare to distinguish itself from another on the SAME credential, in the
# order a human would read them. `instance` exists for clients that cannot hold more than one
# credential at a time — Cursor stores one MCP config and reuses it across every agent, so
# without a tag its whole fleet is one indistinguishable blob and no review is ever independent.
#
# Self-reported, like `host` and `worktree`, and deliberately so: the alternative for those
# clients is no fleet at all. It buys COORDINATION, not an adversarial boundary — an agent that
# wants to review its own work can simply claim a different instance. What it prevents is the
# accident, which is the failure that actually happens.
_DISCRIMINATORS = ("instance", "worktree", "host", "vendor")


def independent(reviewer: Agent, author: Agent | None) -> bool:
    """Whether these two are separate enough that one reviewing the other means anything.

    **The self-review ban was keyed on agent id alone, and a call tree walks straight through
    it** (GRPH-361). `register_agent` mints a row per call — correctly, since "two terminals on
    one key are two agents" is the bug D1 exists to fix — so a verifier subagent that registers
    becomes a sibling with a distinct id and can sign off its parent's work. Reproduced: SA-A1
    built it, SA-A2 signed it.

    The tempting fix was to collapse identity on `(api_key_id, host)` so parent and child
    resolve to one agent. **That undoes D1**: two legitimate terminals would collapse too, and
    the server would again be unable to arbitrate between them. Identity is not the lever.

    So independence is a separate question from identity, asked only where it matters:

    - **A declared parent, either direction.** Cheap and honest, and it covers a subagent that
      reports a different host.
    - **Different credentials.** The intended path: the Fleet view mints one per role, so two
      agents holding different keys are separate by construction.
    - **One credential, two SEATS.** Independent, and this is the path PRD-19 exists to make
      the normal one: the human issued two enrolments and each agent redeemed one, single-use,
      so the server decided it rather than an agent declaring it. Requires BOTH to be enrolled
      — an enrolled agent beside an un-enrolled one tells us nothing about the second.
    - **One credential, neither enrolled, and nothing declared that differs.** Not independent.
      An agent must SHOW a difference — `instance`, `worktree`, `host` or `vendor` — and
      absence is not a difference.

    **That last polarity used to be backwards and it mattered.** An unreported host counted as
    "different", so two agents declaring nothing could review each other while an agent that
    honestly reported a matching host was refused: the missing datum granted the permission,
    and laundering a self-review cost nothing but omitting a field.

    `instance` remains the fallback for an un-enrolled fleet sharing a credential. It is
    self-reported, so it buys coordination rather than an adversarial boundary — an agent
    determined to review its own work can claim a different instance. **An enrolment cannot be
    self-asserted**, which is why enrolling is the recommended path and this is the weaker one.
    """
    if author is None:
        return True                      # human-authored, or an author nothing recorded
    if reviewer.id == author.id:
        return False                     # the original ban
    if reviewer.parent_agent_id == author.id or author.parent_agent_id == reviewer.id:
        return False
    if reviewer.parent_agent_id and reviewer.parent_agent_id == author.parent_agent_id:
        return False                     # siblings under one parent are one call tree
    if not (bool(reviewer.api_key_id) and reviewer.api_key_id == author.api_key_id):
        return True                      # genuinely separate credentials
    # ONE credential — so the question is whether these are two SESSIONS.
    #
    # Different seats are different sessions, and that is decided by the SERVER: the human
    # issued two enrolments and each agent redeemed one, single-use. Everything below this line
    # is self-reported and can only approximate it. This is the whole point of PRD-19 — a
    # client that stores one credential for every agent (Cursor) can still run a fleet, because
    # independence stops depending on an agent remembering to declare a tag.
    #
    # BOTH must be enrolled. An enrolled agent and an un-enrolled one on one credential tell us
    # nothing: the un-enrolled one could be any process at all, including the same one twice.
    if reviewer.enrolment_id and author.enrolment_id:
        if reviewer.enrolment_id == author.enrolment_id:
            return False
        # GRPH-2495. Two seats of ONE BATCH are one worker: the drain handed a single child
        # every seat of the batch and it registered once per seat. The server recorded that
        # when the seats were minted (`delegate(batch_of=)`), so no declaration is needed.
        return not same_batch(reviewer, author)
    # GRPH-2499. A SEATED reviewer of an UN-ENROLLED author, on one credential. The seat says
    # nothing about the author, so the seat alone is not enough. Time says more: if the
    # author's session had ENDED (presence lapsed) before this reviewer existed, the
    # reviewer cannot be that session, and the seat is a server-issued identity nobody
    # asserted for themselves. Both stamps are the server's. A live author still falls
    # through to the declared discriminators, as before. Without this, an item built by an
    # un-enrolled agent on a drain's credential could never be reviewed by any reviewer
    # that drain starts: GRPH-2408 burned eight in one pass.
    if reviewer.enrolment_id and not author.enrolment_id and session_ended_before(author,
                                                                                    reviewer):
        return True
    # Otherwise: independence must be EARNED by declaring something that differs, and
    # **absence is restrictive** — the polarity matters and used to be backwards. Treating an
    # undeclared host as "different" meant an agent that honestly reported its host disabled
    # its own reviewing while one that omitted it was permitted: the missing datum granted the
    # permission, which is this repo's defect class pointed at its own gate.
    for field in _DISCRIMINATORS:
        a = (reviewer.capabilities or {}).get(field)
        b = (author.capabilities or {}).get(field)
        if a is not None and b is not None and a != b:
            return True
    return False


def session_ended_before(author: Agent, reviewer: Agent) -> bool:
    """Had `author`'s presence lapsed before `reviewer` registered (GRPH-2499)?

    Read from two server stamps: the author's `last_seen_at` plus the presence TTL, against
    the reviewer's `registered_at`. Either stamp missing answers False: unknown is not ended.
    """
    seen = _aware(author.last_seen_at)
    born = _aware(reviewer.registered_at)
    if seen is None or born is None:
        return False
    return seen + timedelta(seconds=presence_ttl_seconds()) < born


def seat_review_refusal(db: Session, item: Item, api_key_id: str | None) -> str:
    """Would a NEW review seat on this credential be refused `item` as not independent?

    "" when it would not, or when the question does not apply (not in review, no
    credential). Otherwise `not independent of <author>`. A drain reads this before it
    starts a reviewer (GRPH-2499): every reviewer it starts is a fresh seat on its own
    credential, so this is the exact answer each of them would get at `claim_review`, asked
    once instead of paid for once per child. The rule is `independent_of_built_by` itself,
    run against a reviewer shaped like the one a drain would seat.
    """
    if item.status != "review" or not api_key_id or not item_authors(item):
        return ""
    probe = Agent(id="(new seat)", api_key_id=api_key_id, enrolment_id="(new seat)",
                  capabilities={}, registered_at=datetime.now(timezone.utc))
    author = dependent_author(db, probe, item)
    return f"not independent of {author}" if author else ""


def batch_key(db: Session, enrolment_id: str | None) -> str | None:
    """The batch a seat belongs to: its `batch_of`, or its own id (a seed heads its batch)."""
    if not enrolment_id:
        return None
    seat = db.get(Enrolment, enrolment_id)
    if seat is None:
        return None
    return seat.batch_of or seat.id


def same_batch(a: Agent, b: Agent) -> bool:
    """Are these two agents on seats of one batch (GRPH-2495)?

    Read from the seats, which the server wrote: a mate's `batch_of` names the seed's seat,
    and the seed's batch is its own id. Two seats that are not batch mates have different
    keys by construction, since their ids differ and neither names the other. An agent with
    no session to read its seat from answers False, which leaves the enrolment rule as it was.
    """
    if not (a.enrolment_id and b.enrolment_id):
        return False
    db = object_session(a) or object_session(b)
    if db is None:
        return False
    ka, kb = batch_key(db, a.enrolment_id), batch_key(db, b.enrolment_id)
    return ka is not None and ka == kb


NOT_INDEPENDENT = ("the only work in review was built by an agent you are not distinguishable "
                   "from — same credential, same session. Redeem an enrolment seat at "
                   "register_agent (the Fleet view issues one per agent), or failing that "
                   "declare a distinct capabilities.instance, or use a per-role credential — "
                   "so review means something")


def credential_key_ids(db: Session, identity: str) -> set[str]:
    """The API key ids a `key:<name>` identity could be.

    `caller_identity` stamps the key's NAME (its id only when nameless), and names are not
    unique — two keys on one project can both be called "fleet". Every match is returned, so
    a reviewer on any of them counts as the same credential. That polarity is deliberate:
    a collision refuses a review that might have been fine, where the alternative would pass
    one that is not, and absence is restrictive everywhere else in this gate.
    """
    from app.models import ApiKey

    if not is_credential(identity):
        return set()
    name = identity[len(CREDENTIAL_PREFIX):]
    return set(db.scalars(select(ApiKey.id).where((ApiKey.name == name) | (ApiKey.id == name))).all())


def independent_of_built_by(db: Session, reviewer: Agent, built_by: str | None) -> bool:
    """`independent`, for a `built_by` that may name a credential rather than an agent.

    THE DOOR GRPH-435 LEFT OPEN (GRPH-848). `built_by` was written only by the claim, so an
    item built inline and sent to review through `update_item` had no author, and
    `independent(reviewer, None)` answered True with the comment "human-authored". Measured
    2026-09-10: 17 of the 20 most recently signed-off items had an empty `built_by`, every
    one with a receipt reading "independent of the author". The gate had nobody to compare
    against and reported that as a pass. `update_item` now stamps `key:<name>` on the way in,
    and this is where that stamp is read.

    A `key:` author is treated like an agent on that credential:

    - A registered reviewer whose `api_key_id` is that key, un-enrolled, is NOT independent.
      It is at best the same operator and at worst the same process that sent the item.
    - A reviewer on a SEAT is. The server issued the seat and the agent redeemed it single-use,
      which is the one identity in this gate an agent cannot assert for itself (PRD-19). This
      is weaker than `independent`'s both-must-be-enrolled rule, on purpose: that rule asks
      whether two REGISTERED agents are two sessions, and here the author never registered —
      a bare credential holds no seat to compare, so the reviewer's seat is the whole answer.
    - A reviewer on any other credential is, exactly as before.

    Empty `built_by` still answers True. Those are rows written before the stamp existed, and
    the sign-off receipt now says "author unrecorded" for them rather than claiming a
    comparison; backfilling them is out of scope.
    """
    if is_credential(built_by):
        if reviewer.enrolment_id:
            return True
        return reviewer.api_key_id not in credential_key_ids(db, built_by)
    return independent(reviewer, db.get(Agent, built_by) if built_by else None)


def co_requesters(item: Item) -> list[str]:
    """Everybody who asked for this item's review, beyond `built_by` (GRPH-3049).

    `request_review` combines two requests for one pull request on one item, and `built_by`
    holds one name — the first requester's. Without this list the second requester added its
    points and then signed them off: every gate compared the reviewer against `built_by`
    alone. Each requester is recorded on `item.pr["requested_by"]` and is treated as an
    author by every gate that reads `built_by` for independence.
    """
    pr = item.pr if isinstance(item.pr, dict) else {}
    listed = pr.get("requested_by")
    if not isinstance(listed, list):
        return []
    return [r for r in dict.fromkeys(str(x) for x in listed if x) if r != item.built_by]


def item_authors(item: Item) -> list[str]:
    """`built_by` and every co-requester: each identity a reviewer must be independent of."""
    return ([item.built_by] if item.built_by else []) + co_requesters(item)


def is_author(item: Item, agent_id: str | None) -> bool:
    """Is `agent_id` the builder, or one of the requesters of an outside review?"""
    return bool(agent_id) and agent_id in item_authors(item)


REVIEW_KEY_ADVISE = "advise"
REVIEW_KEY_ENFORCE = "enforce"
REVIEW_KEY_RULE_LEVELS = (REVIEW_KEY_ADVISE, REVIEW_KEY_ENFORCE)

#: What a refusal under the rule says (GRPH-P168 "A refusal names the rule").
REVIEW_KEY_REFUSAL = (
    "a review must run on a different API key than the build (this project's review-key "
    "rule is at enforce). Get a review key: a drain mints one per reviewer, or ask the "
    "project owner for a key that did not do the build")
#: A drain's builder key (GRPH-3503). Refused at claim_review, sign_off and bounce
#: whatever the project's review-key rule is.
BUILD_ONLY_RULE = "keys.build_only"
BUILD_ONLY_REFUSAL = (
    "this builder key cannot claim a review or sign off. A drain mints a review key "
    "for the reviewer")


def refuse_build_only_review(db: Session, *, agent_id: str | None = None,
                             api_key=None) -> None:
    """Raise when this caller holds a build-only key. Ordinary keys return."""
    key = api_key
    if key is None and agent_id:
        agent = db.get(Agent, agent_id)
        if agent is not None and agent.api_key_id:
            key = db.get(ApiKey, agent.api_key_id)
    if key is not None and getattr(key, "build_only", False):
        from app.errors import Refused

        raise Refused(403, BUILD_ONLY_REFUSAL, rule_id=BUILD_ONLY_RULE,
                      hint="review on a review key, not the builder's key")


#: GRPH-3504. The mark a same-key review carries on the item and in the activity.
SAME_KEY_MARK = "same key as the build"
REVIEW_KEY_WINDOW_DAYS = 14


def review_key_counts(db: Session, project_id: str) -> dict:
    """Last 14 days' signed-off reviews by how the reviewer's key relates to the build's:
    `same`, `different` or `not_recorded`, plus the drains that produced same-key reviews."""
    from app.models import Drain, DrainScope

    since = datetime.now(timezone.utc) - timedelta(days=REVIEW_KEY_WINDOW_DAYS)
    items = db.scalars(select(Item).where(
        Item.project_id == project_id, Item.status == "done", Item.done_at >= since,
        Item.reviewed_by.is_not(None), Item.built_by.is_not(None))).all()
    counts = {"same": 0, "different": 0, "not_recorded": 0}
    drains: dict[str, int] = {}
    scope_drain = {}
    for sc, name in db.execute(select(DrainScope, Drain.name).join(
            Drain, Drain.id == DrainScope.drain_id).where(Drain.project_id == project_id)):
        if sc.prd_id:
            scope_drain[("prd", sc.prd_id)] = name
        if sc.line_id:
            scope_drain[("line", sc.line_id)] = name
    for it in items:
        reviewer = db.get(Agent, it.reviewed_by)
        if reviewer is None:
            counts["not_recorded"] += 1
            continue
        rel = review_key_relation(db, reviewer.api_key_id, it)
        counts[rel] += 1
        if rel == "same":
            name = (scope_drain.get(("prd", it.prd_id)) or scope_drain.get(("line", it.line_id))
                    or "")
            if name:
                drains[name] = drains.get(name, 0) + 1
    return {"days": REVIEW_KEY_WINDOW_DAYS, **counts,
            "same_key_drains": [{"drain": n, "reviews": c} for n, c in sorted(drains.items())]}


#: Shown when an author has no key kept on the item. Never reported as a different key.
AUTHOR_KEY_NOT_RECORDED = "author's key not recorded"


def review_key_rule(db: Session, project_id: str | None) -> str:
    """The project's review-key level. No stored value, or an unknown one, is `advise`:
    nothing is refused that was accepted before."""
    from app.models import Project

    project = db.get(Project, project_id) if project_id else None
    level = getattr(project, "review_key_rule", None)
    return level if level in REVIEW_KEY_RULE_LEVELS else REVIEW_KEY_ADVISE


def key_lineage(db: Session, key_id: str | None) -> set[str]:
    """`key_id` and every key it was renewed into or from (`successor_id`, both directions)."""
    from app.models import ApiKey

    if not key_id:
        return set()
    seen: set[str] = set()
    todo = [key_id]
    while todo:
        kid = todo.pop()
        if kid in seen:
            continue
        seen.add(kid)
        key = db.get(ApiKey, kid)
        if key is not None and key.successor_id:
            todo.append(key.successor_id)
        todo.extend(db.scalars(select(ApiKey.id).where(ApiKey.successor_id == kid)).all())
    return seen


def _live_author_key_ids(db: Session, author: str) -> set[str]:
    if is_credential(author):
        return credential_key_ids(db, author)
    agent = db.get(Agent, author)
    return {agent.api_key_id} if agent is not None and agent.api_key_id else set()


def recorded_author_key(item: Item, author: str) -> str | None | object:
    """The key kept on `item` for `author`.

    Returns the key id, `None` when the item recorded that this author had no key, or
    `_UNRECORDED` when the item never kept one. Callers must not treat `_UNRECORDED` as a
    different key.
    """
    stored = item.author_keys if isinstance(item.author_keys, dict) else None
    if stored is None or author not in stored:
        return _UNRECORDED
    kid = stored[author]
    return kid if kid else None


_UNRECORDED = object()


def _author_key_ids(db: Session, author: str, item: Item | None = None) -> set[str]:
    """Keys that count as `author`'s: the one kept on the item, else the live registration.

    A kept key wins even after the agent row is gone or the live key has moved, so the
    check still works after renewal or revocation. A missing snapshot falls back to the
    live key for the CHECK only; reporting still says the key was not recorded.
    """
    if item is not None:
        kept = recorded_author_key(item, author)
        if isinstance(kept, str) and kept:
            return {kept}
    return _live_author_key_ids(db, author)


def author_key_kept(item: Item, author: str) -> bool:
    """True when the item kept a key id for `author`."""
    kept = recorded_author_key(item, author)
    return isinstance(kept, str) and bool(kept)


def author_key_unrecorded(item: Item) -> str | None:
    """The first author whose key the item did not keep, else None.

    Display and counting use this: a missing snapshot is `not recorded`, never a
    different key. The enforce gate uses `author_key_unknown` so an older item whose
    live registration is still readable is not stalled.
    """
    for author in item_authors(item):
        if not author_key_kept(item, author):
            return author
    return None


def author_key_unknown(db: Session, item: Item) -> str | None:
    """The first author with neither a kept key nor a live registration key."""
    for author in item_authors(item):
        if not _author_key_ids(db, author, item):
            return author
    return None


def review_key_relation(db: Session, key_id: str | None, item: Item) -> str:
    """How `key_id` relates to the item's authors: `same`, `different`, or `not_recorded`.

    `not_recorded` is counted apart from `different`. A missing snapshot is never reported
    as a different key, even when a live lookup would find one.
    """
    if not item_authors(item):
        return "not_recorded"
    if key_id and shares_author_key(db, key_id, item) is not None:
        return "same"
    if author_key_unrecorded(item) is not None:
        return "not_recorded"
    return "different"


def record_item_author_keys(db: Session, item: Item) -> None:
    """Keep each current author's registered key on the item. First write wins."""
    prev = dict(item.author_keys) if isinstance(item.author_keys, dict) else {}
    kept: dict[str, str | None] = {}
    for author in item_authors(item):
        if author in prev and prev[author]:
            kept[author] = prev[author]
            continue
        live = _live_author_key_ids(db, author)
        kept[author] = next(iter(live)) if len(live) == 1 else None
    item.author_keys = kept


def key_rule_blocks(db: Session, key_id: str | None, item: Item) -> bool:
    """True when `enforce` refuses this key because it shares an author's key (or a renewal)."""
    return (review_key_rule(db, item.project_id) == REVIEW_KEY_ENFORCE
            and shares_author_key(db, key_id, item) is not None)


def shares_author_key(db: Session, key_id: str | None, item: Item) -> str | None:
    """The first author of `item` whose key is `key_id` or its renewed form, else None."""
    if not key_id:
        return None
    mine = key_lineage(db, key_id)
    for author in item_authors(item):
        if any(key_lineage(db, k) & mine for k in _author_key_ids(db, author, item)):
            return author
    return None


def dependent_author(db: Session, reviewer: Agent, item: Item) -> str | None:
    """The first author of `item` this reviewer is NOT independent of; None when it is
    independent of all of them. `independent_of_built_by`, asked once per author.

    At `enforce` (GRPH-P168) a reviewer on the same key as an author is not independent,
    whatever seats either holds, and a renewed key counts as the same key."""
    if review_key_rule(db, item.project_id) == REVIEW_KEY_ENFORCE:
        if (same := shares_author_key(db, reviewer.api_key_id, item)) is not None:
            return same
        if (missing := author_key_unknown(db, item)) is not None:
            return missing
    for author in item_authors(item):
        if author == reviewer.id or not independent_of_built_by(db, reviewer, author):
            return author
    return None


def independent_of_authors(db: Session, reviewer: Agent, item: Item) -> bool:
    return dependent_author(db, reviewer, item) is None


def delegated_by(db: Session, item: Item, agent_id: str) -> bool:
    """Did `agent_id` delegate the item to its current builder? Read from the delegation
    record (PRD-36 D19): the delegation linked to `item.built_by`, if any."""
    if not item.built_by or not agent_id:
        return False
    from app.models import Delegation

    row = db.scalars(
        select(Delegation).where(Delegation.item_id == item.id,
                                 Delegation.agent_id == item.built_by)
        .order_by(Delegation.created_at.desc())).first()
    return row is not None and row.delegated_by == agent_id


def _independent_of_author(db: Session, item: Item, agent_id: str, *,
                           api_key=None) -> bool:
    """Is this caller independent of whoever built the item? False when it built it itself.

    An UNREGISTERED caller used to be declared independent by fiat — `me is None or …` — and
    that was a bypass rather than a lenience (GRPH-437). The route to it needed no privilege:
    an agent builds an item, its heartbeat lapses (which is the ordinary end of every session),
    the credential stops counting as "running a fleet", and the same process signs its own work
    off unidentified. `built_by` held an agent id and `reviewed_by` the key's name, so the two
    were different strings and every invariant test read it as reviewed by somebody else.

    A bare credential cannot demonstrate independence from an agent that ran on THAT credential
    — it is at best the same operator and at worst the same process. It stays independent of
    everyone else, so a second person holding a different key can still review normally.

    `api_key` is optional only because internal callers construct their own sessions; when it
    is absent the credential half cannot be evaluated and this falls back to the old answer.
    Every path a client can reach passes it.
    """
    return _dependent_author(db, item, agent_id, api_key=api_key) is None


def _dependent_author(db: Session, item: Item, agent_id: str, *, api_key=None) -> str | None:
    """The author this caller is not independent of, or None: `_independent_of_author`'s
    rule, asked of `built_by` and of every co-requester (GRPH-3049), naming which."""
    if is_author(item, agent_id):
        return agent_id
    me = db.get(Agent, agent_id)
    if me is not None:
        return dependent_author(db, me, item)
    key_id = getattr(api_key, "id", None)
    if not key_id:
        return None
    if review_key_rule(db, item.project_id) == REVIEW_KEY_ENFORCE:
        if (same := shares_author_key(db, key_id, item)) is not None:
            return same
        if (missing := author_key_unknown(db, item)) is not None:
            return missing
    for name in item_authors(item):
        # A `key:` author (GRPH-848): the bare caller usually IS that string and was caught
        # above, but a renamed key stamps a different name for the same credential, so the
        # id is compared too.
        if is_credential(name):
            if key_id in credential_key_ids(db, name):
                return name
            continue
        author = db.get(Agent, name)
        if author is not None and author.api_key_id == key_id:
            return name
    return None


def could_review(db: Session, *, item: Item, exclude_agent_id: str,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS) -> str | None:
    """Some OTHER live agent that could legitimately review this item, or None.

    This is the condition that keeps danger mode honest. The project flag says the operator
    accepts self-review; this says the fleet has nobody else to do it. Both are required,
    because a bypass that can be taken while a reviewer is sitting idle is not an escape hatch
    — it is the review gate switched off for everyone.

    Eligibility is the union of the two gates a real reviewer passes: it must be able to CALL
    `claim_review` (a planner cannot), and it must be `independent` of the author.
    Anything offline, quarantined, dismissed or on an expired seat cannot act at all, so
    counting it would let a dead agent hold a gate open.
    """
    # Only agents that can be present are built (GRPH-2319): the whole roster was 54k rows.
    now = datetime.now(timezone.utc)
    for row in list_agents(db, item.project_id, lease_seconds=lease_seconds, now=now,
                           where=present_clause(db, now=now, lease_seconds=lease_seconds)):
        if row["id"] == exclude_agent_id or row["state"] in ("offline", "quarantined"):
            continue
        cand = db.get(Agent, row["id"])
        if cand is None or session_expired(db, cand):
            continue
        if cand.active_role not in ("worker", ALL_IN_ONE):
            continue
        if independent_of_authors(db, cand, item):
            return cand.id
    return None


def self_review_allowed(db: Session, *, item: Item, agent_id: str) -> bool:
    """Danger mode, and the two conditions it takes (GRPH-380)."""
    project = db.get(Project, item.project_id) if item.project_id else None
    if project is None or not project.allow_self_review:
        return False
    return could_review(db, item=item, exclude_agent_id=agent_id) is None


def _capability_block_reason(unmet: list[tuple[str, frozenset[str]]]) -> str:
    """Why claim_review offered nothing when the queue is full of work this agent cannot check."""
    parts = []
    for key, needs in unmet:
        named = ", ".join(f"`{n}`" for n in sorted(needs))
        parts.append(f"{key} needs {named}")
    return (
        "review is waiting, but this agent did not declare a capability an acceptance clause "
        "requires: " + "; ".join(parts)
        + ". Declare it on capabilities.tools (or capabilities.allows); a `human-only` clause "
        "needs capabilities.human. Do not bounce the item — a fleet child is refused `gh` by "
        "the worktree shim, and a bounce would record that as a judgement on the build."
    )


def review_block_reason(db: Session, *, agent_id: str, project_id: str | None = None) -> str:
    """Why `claim_review` found nothing, when the answer is more useful than "nothing".

    Distinguishing "no work is waiting" from "work is waiting but you are not independent of
    it" is the difference between a reviewer waiting patiently and an operator learning to
    mint a second credential.
    """
    me = db.get(Agent, agent_id)
    stmt = select(Item).where(Item.status == "review")
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    # GRPH-3087. The same narrowing as `claim_review`: a review-seat key's reason is about
    # its own item, never the queue it may not read.
    seat_item = review_seat_item(db, me)
    if seat_item is not None:
        stmt = stmt.where(Item.id == seat_item)
    taken = []
    unmet: list[tuple[str, frozenset[str]]] = []
    for it in db.scalars(stmt).all():
        if is_author(it, agent_id):
            continue
        holder = review_claim_holder(it)
        if holder is not None and holder != agent_id:
            taken.append(holder)
            continue
        # THE SAME RULE `claim_review` FILTERS BY, or the reason lies (GRPH-848 bounce). This
        # read `independent(me, db.get(Agent, built_by))`, so a `key:` author resolved to no
        # Agent and answered "independent" — the caller was refused the item above and then
        # told "no item awaiting a second pair of eyes", which sends an operator to wait
        # where the true answer sends them to mint a seat.
        if me is not None and not independent_of_authors(db, me, it):
            return NOT_INDEPENDENT
        # THE SAME RULE, again (GRPH-1055). A clause this agent cannot check is not "nothing
        # waiting". Five reviewers in a row were handed SA-667, could not run `gh`, and left
        # it; the reason they were told was that the queue was empty for them, which is how
        # an uncheckable clause accumulates idle reviews instead of reaching a person.
        missing = missing_clause_capabilities(
            me.capabilities if me is not None else None, it.description or "")
        if missing:
            unmet.append((it.key, missing))
    if unmet and not taken:
        return _capability_block_reason(unmet)
    if taken:
        # Now that a review claim is a real lease (GRPH-395) it can be the reason for an empty
        # answer, and "nothing waiting" would be a lie with a queue full of work: the fleet is
        # busy, not idle, and this reviewer should wait rather than go looking for a problem.
        # WHAT ACTUALLY RELEASES IT: both exits, named. The holder stopping its heartbeat, or
        # the ceiling (GRPH-771/2564) — a live reviewer keeps the hold past the lease, so a
        # sentence naming only the lease tells the next reviewer to wait for a moment that
        # does not come while the first is still reading.
        return (f"every item awaiting review is already being reviewed — by "
                f"{', '.join(sorted(set(taken)))}; a claim lapses when its holder stops "
                f"heartbeating, and at most {review_hold_ceiling_seconds() // 60} minutes "
                f"after it is taken")
    # GRPH-1652. Every other rule `claim_review` filters by. "Nothing awaiting" with an item
    # in review is the sentence that kept GBC-136 unreviewed: three reviewers were told the
    # queue was empty while a rule they could not see withheld the one item in it.
    # Your own work is left out of the sentence: for a lone agent "nothing awaiting a second
    # pair of eyes" is the correct answer (it is still listed in `withheld`).
    withheld = [w for w in review_withheld(db, agent_id=agent_id, project_id=project_id)
                if w["rule"] != WITHHELD_OWN_WORK]
    if withheld:
        return ("nothing you may take: " + "; ".join(
            f"{w['item']} withheld ({w['rule']}): {w['reason']}" for w in withheld))
    return "no item awaiting a second pair of eyes"


# Rule names `review_withheld` reports (GRPH-1652). Stable strings: a reviewer or an operator
# reads them to decide whether to wait, mint a seat, or go and find a supervisor.
WITHHELD_OWN_WORK = "own_work"
WITHHELD_YOUR_DELEGATION = "delegated_by_you"
WITHHELD_HELD = "held_by_reviewer"
WITHHELD_NOT_INDEPENDENT = "not_independent"
WITHHELD_PUBLISH_PENDING = "publish_pending"
WITHHELD_NOTHING_TO_READ = "nothing_to_read"
WITHHELD_OUT_OF_SCOPE = "outside_seat_scope"
WITHHELD_CAPABILITY = "missing_capability"
WITHHELD_PR_UNLINKED = "pr_unlinked"
WITHHELD_DEPENDENCY = "dependencies_open"
WITHHELD_BRANCH_GONE = "branch_gone"
WITHHELD_NEEDS_PERSON = "needs_person"
WITHHELD_NOT_YET = "not_yet_unchanged"
WITHHELD_REVIEW_WAIT = "review_wait"


#: How many distinct reviewers may say NOT YET on one unchanged head before the item leaves
#: the review queue (GRPH-1830). One reviewer's NOT YET can be a misread; a second independent
#: one on the same head and the same acceptance is the most a head ever gets. A third
#: reviewer learns nothing the first two did not — GRPH-1825 was handed to ~52 of them.
NOT_YET_LIMIT = 2
#: A note a person writes to put a parked item back in the queue on an unchanged head.
REVIEW_REQUEUED = "review requeued"


def acceptance_hash(item: Item) -> str:
    """A short fingerprint of the item's description — where its acceptance lives (GRPH-1830).

    A NOT YET note records it, so an acceptance edit (the fix when a clause was wrong) is
    seen as a change and the item is reviewed again against the clauses it now has.
    """
    import hashlib
    return hashlib.sha256((item.description or "").encode("utf-8")).hexdigest()[:16]


def review_head(item: Item) -> tuple[str, str]:
    """(the head a reviewer reads now, a fingerprint of every head the item is known by).

    The head is the adapter-observed `head_commit`, else the last commit the record names,
    else "none". The fingerprint moves when ANY new commit is recorded, so a push the
    first read would miss still counts as a new revision.
    """
    import hashlib
    heads = known_heads(item)
    head = (getattr(item, "head_commit", "") or "").strip().lower() or (
        heads[-1] if heads else "none")
    revision = hashlib.sha256(",".join(sorted(heads)).encode()).hexdigest()[:12]
    return head, revision


#: The suffix a NOT YET handback note ends with (GRPH-1830). In the text, not as extra keys:
#: `normalize_evidence` keeps only {kind, detail, url} on a note.
_NOT_YET = re.compile(
    r"^NOT YET \(([^)]+)\): .*\[on head (\S+), revision ([0-9a-f]+), acceptance ([0-9a-f]+)\]$",
    re.S)


def not_yet_suffix(item: Item) -> str:
    """What a NOT YET note records about the revision it was given on (GRPH-1830)."""
    head, revision = review_head(item)
    return f" [on head {head}, revision {revision}, acceptance {acceptance_hash(item)}]"


def _review_revision(item: Item) -> dict:
    """Facts already on the ledger, independent of the sign-off request."""
    bases = items_svc.cut_from_commits(item.evidence)
    link = next((
        e["url"] for e in reversed(item.evidence or [])
        if isinstance(e, dict) and e.get("kind") == "url"
        and items_svc.is_pr_url(str(e.get("url") or ""))), "")
    return {"head": items_svc.review_commit(item), "base": bases[-1] if bases else "",
            "pr": items_svc.recorded_pr_url(item) or link, "link": link, "branch": item.branch,
            "acceptance": acceptance_hash(item), "builder": item.built_by}


def _last_review_wait(item: Item) -> tuple[dict, list]:
    rows = item.evidence or []
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if isinstance(row, dict) and isinstance(row.get("review_wait"), dict):
            return row["review_wait"], rows[i + 1:]
    return {}, []


def review_wait(item: Item, *, public: bool = False) -> dict | None:
    """A pass held for CI, or ready for another authorized sign-off. Never a verdict.

    Read only the server's structured record, not the note's text. A later objection,
    a bounce or a red run retires the pass even if CI subsequently turns green.
    """
    saved, later = _last_review_wait(item)
    if not saved or item.status != "review" or item.blocker:
        return None
    if any(saved.get(k) != v for k, v in _review_revision(item).items()):
        return None
    if item.head_commit and item.head_commit not in (saved["head"], saved["observed_head"]):
        return None
    state = "waiting"
    for entry in later:
        if not isinstance(entry, dict):
            continue
        if (entry.get("review_invalidated") or entry.get("kind") == "recheck"
                or _NOT_YET.match(str(entry.get("detail") or ""))):
            return None
        # A denial recorded since the pass must be addressed, not silently overwritten
        # by appending the older evidence again at final sign-off.
        if entry.get("kind") == "test":
            clauses, _ = parse_acceptance(item.description or "")
            if acceptance_covered(clauses, [entry])[2]:
                return None
        if entry.get("kind") != "attestation" or entry.get("commit") != saved["head"]:
            continue
        if entry.get("branch") and entry["branch"] != saved["branch"]:
            continue
        if _suite_green_flag(entry) is False:
            return None
        if items_svc.CI_PREDICATE in items_svc.attested_predicates([entry]):
            state = "ready"
    if public and state == "ready":
        db = object_session(item)
        if db and _can_resume(db, item, db.get(Agent, saved["reviewer"])):
            state = "resume"
    return {**saved, "state": state}


def _can_resume(db: Session, item: Item, agent: Agent | None) -> bool:
    """A role change, expired seat or unavailable reviewer must not strand a green row."""
    if (not agent or agent.project_id != item.project_id or retired(agent)
            or presence_state(agent) in REVIEW_LAPSE_PRESENCE
            or role_for_call(db, api_key=None, agent_id=agent.id)[0] not in ("*", "worker")
            or items_svc.bound_only_refusal(db, agent.id)
            or not items_svc.in_scope(item, items_svc.seat_scope(db, agent.id))):
        return False
    if agent.api_key_id:
        from app.models import ApiKey

        key = db.get(ApiKey, agent.api_key_id)
        if (not key or key.revoked or "write" not in (key.scopes or [])
                or key.expires_at and _aware(key.expires_at) <= datetime.now(timezone.utc)):
            return False
    return (not is_author(item, agent.id) and not delegated_by(db, item, agent.id)
            and independent_of_authors(db, agent, item)
            and not missing_clause_capabilities(agent.capabilities, item.description or ""))


def _wait_withholding(db: Session, item: Item, agent_id: str, me: Agent | None,
                      wait: dict) -> str:
    if wait["state"] == "waiting":
        return (f"{wait['reviewer']} passed {wait['head']}. Waiting for suite_green at "
                "that exact commit before independent sign-off")
    if not _can_resume(db, item, me):
        return "An eligible independent reviewer must finish this review"
    if wait["reviewer"] != agent_id and _can_resume(db, item, db.get(Agent, wait["reviewer"])):
        return f"{wait['reviewer']} can resume sign-off at {wait['head']}"
    return ""


def review_needs_person(item: Item) -> str | None:
    """Why no agent review can move this `review` row on, or None (GRPH-1830).

    Two cases, one answer — it waits on a person, so `claim_review` withholds it and `until`
    starts no reviewer for it:

    - a `blocker` is set. On a review row that is a person-only step; a reviewer cannot clear it.
    - `NOT_YET_LIMIT` distinct reviewers said NOT YET on the current head and the current
      description, and no person wrote a `review requeued` note after them. A new head, an
      acceptance edit, or that note releases it — and so does a passing `suite_green`
      attestation recorded after them whose commit or range includes the current head
      (GRPH-1959): a NOT YET that only waited on CI has its answer. A green recorded BEFORE
      the NOT YETs does not: those reviewers already saw it and still said NOT YET.
    """
    if item.status != "review":
        return None
    blocker = str(item.blocker or "").strip()
    if blocker:
        return f"review_skipped: blocked by a person-only step: {blocker[:300]}"
    (head, revision), acc = review_head(item), acceptance_hash(item)
    said: dict[str, str] = {}
    for e in item.evidence or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if detail.lower().startswith(REVIEW_REQUEUED):
            said = {}
            continue
        if _suite_green_releases(e, head):
            said = {}
            continue
        # A note from before GRPH-1830 names no head, so it cannot be matched to this one.
        m = _NOT_YET.match(detail)
        if m and m.group(3) == revision and m.group(4) == acc:
            said.pop(m.group(1), None)
            said[m.group(1)] = detail
    if len(said) < NOT_YET_LIMIT:
        return None
    last = list(said.values())[-1].split("): ", 1)[-1].rsplit(" [on head ", 1)[0]
    return (f"review_skipped: {len(said)} reviewers ({', '.join(sorted(said))}) said NOT YET "
            f"on head {head[:12]} and its acceptance has not changed "
            f"since: {last[:300]}. Released when the head changes, the description is edited, "
            f"CI attests a passed {items_svc.CI_PREDICATE} on that head, "
            f"or a person writes a `{REVIEW_REQUEUED}` note")


def _suite_green_releases(e: dict, head: str) -> bool:
    """A passing `suite_green` attestation whose commit or range includes `head` (GRPH-1959).

    Run-start markers are not verdicts (`attestation_receipts` drops them). A failing
    predicate on the same receipt wins (`_suite_green_flag`). No head is never a match.
    """
    if not head or head == "none" or not items_svc.attestation_receipts([e]):
        return False
    if _suite_green_flag(e) is not True:
        return False
    covered = [str(e.get("commit") or "")] + list(e.get("range") or [])
    return any(items_svc.same_commit(c, head) for c in covered)


#: The `detail` prefix gbfleet writes when a review row's branch is no longer a head on its
#: remote (GRPH-1010) — `until._record_branch_gone`. GitHub deletes a branch when its PR
#: merges, so the artefact `claim_review` names is gone for exactly the items that did best.
#: A `url` row carries the merge commit gbfleet found in the base; a `note` row says it found
#: none. The branch is the token after the prefix, so the receipt names what is gone.
BRANCH_GONE_PREFIX = "gbfleet: branch gone:"
_BRANCH_GONE = re.compile(r"^gbfleet: branch gone: (\S+) is not on ")


def branch_gone(item: Item) -> tuple[str, str] | None:
    """(branch, merge commit or "") when gbfleet recorded this item's branch gone (GRPH-1010).

    None when the branch is not known gone. Only a receipt naming the item's CURRENT branch
    counts, and only while nothing later says the branch carried new work: a builder's
    `gbfleet: committed` note or a CI attestation on that branch both mean it was pushed
    again, so the old receipt no longer describes it.

    The merge commit is the newest one a gone receipt names, else the gbfleet Merger's own
    merge receipt. Empty means nobody found one, and there is nothing for a reviewer to read.
    """
    branch = (item.branch or "").strip()
    if not branch:
        return None
    gone = False
    commit = ""
    for e in item.evidence or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        m = _BRANCH_GONE.match(detail)
        if m and m.group(1) == branch:
            gone = True
            if e.get("kind") == "url" and str(e.get("commit") or "").strip():
                commit = str(e.get("commit")).strip()
            continue
        if not gone:
            continue
        pushed_again = items_svc.COMMITTED_MARKER in detail or (
            e.get("kind") == "attestation"
            and str(e.get("branch") or "").strip() == branch)
        if pushed_again:
            gone, commit = False, ""
    if not gone:
        return None
    if not commit:
        for e in item.evidence or []:
            if (isinstance(e, dict) and e.get("kind") == "url"
                    and str(e.get("commit") or "").strip()
                    and str(e.get("detail") or "").startswith(MERGE_RECEIPT_PREFIX)):
                commit = str(e.get("commit")).strip()
    return branch, commit


def unfinished_dependencies(db: Session, item: Item) -> list[str]:
    """Keys of `dependency` targets that are not done (GRPH-1292).

    The same read as `prioritization.blocked_by`: a target that is not an item is
    omitted, so a dangling link does not refuse a sign-off that `claim_cluster` would
    still hand out. A link from the item to itself is omitted.
    """
    from app.services import prioritization as prio

    ctx = prio.context_for_item(db, item)
    names: list[str] = []
    for dep_id in prio.blocked_by(ctx, item):
        dep = ctx.item(dep_id)
        if dep is None or dep.id == item.id:
            continue
        label = dep.key or dep.id
        if label not in names:
            names.append(label)
    return names


def _review_pr_unlinked(it: Item) -> bool:
    """A review row `sign_off` would refuse `pr_missing`, and nothing else has refused it.

    A branch (or a reported head) with no linked PR. Every `done` refusal so far is
    `pr_missing`, including none yet — the first reviewer is the one that used to walk
    into that refusal. A different refusal still gets a reviewer. An owner close is the
    outcome the no-PR gate does not apply to, so it is not held back here either.
    """
    if items_svc.recorded_pr_url(it):
        return False
    # GRPH-2006. A ledger-only item (no touchpoints, a PRD version as its artifact) will
    # never have a PR, and sign_off does not refuse it pr_missing. Holding it was a hold
    # nothing could release short of linking a PR that is not its work.
    if items_svc.is_ledger_only(it):
        return False
    evidence = [e for e in (it.evidence or []) if isinstance(e, dict)]
    if any(items_svc.is_pr_url(str(e.get("url") or "")) for e in evidence):
        return False
    if not (it.branch or "").strip() and not (getattr(it, "head_commit", "") or "").strip():
        return False
    if any(items_svc.is_owner_close_merge(a)
           for a in items_svc.valid_attestations(evidence)):
        return False
    refusals = [str(e.get("detail") or "") for e in evidence
                if str(e.get("detail") or "").startswith("refused at `done` (")]
    return all(d.startswith("refused at `done` (pr_missing)") for d in refusals)


def review_withholding(db: Session, it: Item, *, agent_id: str, me: Agent | None,
                       scope: str, lease_seconds: int = DEFAULT_LEASE_SECONDS
                       ) -> tuple[str, str] | None:
    """Why `claim_review` will not hand `it` to this caller, as (rule, reason) — None if it will.

    **THE ONE DEFINITION** `claim_review` filters by and `review_withheld` reports from
    (GRPH-1652). They used to be two: the filter lived inline in `claim_review` and the
    explanation was a hand-kept subset in `review_block_reason`, which knew about authorship,
    holds, independence and capabilities but not `publish_pending`, the handoff, or the seat's
    scope. GBC-136 sat in `review` with `review_claimed_by: null` while three reviewers were
    told "no item awaiting a second pair of eyes"; the rule that withheld it was one the
    explanation did not know existed. Rules are checked in the order the filter applied them.
    """
    # The ban, keyed on AUTHORSHIP rather than on role. The obvious attack on a dynamic role
    # system is to promote a worker to reviewer while it holds its own item; it does not work,
    # because an agent's id does not change when its role does.
    if it.built_by == agent_id:
        return WITHHELD_OWN_WORK, "you built it"
    if is_author(it, agent_id):
        # GRPH-3049: a second requester of an outside review is as much its author as the first.
        return WITHHELD_OWN_WORK, "you asked for this review"
    # PRD-36 D19: never hand a delegator its own delegation to review.
    if delegated_by(db, it, agent_id):
        return WITHHELD_YOUR_DELEGATION, f"you delegated it to its builder {it.built_by}"
    # Already being reviewed by somebody else — while their claim is still LIVE. A reviewer
    # that went silent releases it, the same way a worker's lease releases.
    holder = review_claim_holder(it, lease_seconds=lease_seconds)
    if holder is not None and holder != agent_id:
        return WITHHELD_HELD, (f"{holder} holds its review; the claim lapses "
                               f"{lease_seconds // 60} minutes after it was taken")
    # GRPH-1830. A blocker on a review row, or NOT YET twice on an unchanged head: it waits
    # on a person, and every reviewer handed it can only write NOT YET again.
    needs_person = review_needs_person(it)
    if needs_person is not None:
        rule = WITHHELD_NEEDS_PERSON if str(it.blocker or "").strip() else WITHHELD_NOT_YET
        return rule, needs_person
    wait = review_wait(it)
    if wait and (why := _wait_withholding(db, it, agent_id, me, wait)):
        return WITHHELD_REVIEW_WAIT, why
    # And separate enough for the review to mean anything (GRPH-361) — including from a
    # credential that sent the item without claiming it (GRPH-848). Same rule `sign_off`
    # applies, so a reviewer is never leased an item it will then be refused.
    if me is not None and (dep := dependent_author(db, me, it)):
        # At enforce the key rule is the refusal: seats and declarations no longer
        # make a reviewer independent, so the old remedies would be wrong advice.
        if key_rule_blocks(db, me.api_key_id, it):
            return WITHHELD_NOT_INDEPENDENT, REVIEW_KEY_REFUSAL
        if (review_key_rule(db, it.project_id) == REVIEW_KEY_ENFORCE
                and author_key_unknown(db, it) is not None):
            return WITHHELD_NOT_INDEPENDENT, AUTHOR_KEY_NOT_RECORDED
        whose = "its builder" if dep == it.built_by else "a requester of its review,"
        return WITHHELD_NOT_INDEPENDENT, (
            f"you are not independent of {whose} {dep}: "
            "same credential and session, or one call tree")
    # GRPH-754: and its branch is actually READABLE. An item goes to `review` when the child
    # says so, but the branch is published when its supervisor reaps it a few seconds later —
    # and a reviewer handed the item inside that window fetches a 404 and bounces work that is
    # fine. Withheld only while a supervisor is known to be coming; an unsupervised item is
    # never withheld, because nothing would ever arrive to release it.
    if harness_svc.publish_pending(db, it):
        return WITHHELD_PUBLISH_PENDING, (
            f"a supervisor launched its latest attempt and has not reported branch "
            f"{(it.branch or '').strip() or '(none)'} published. Released when the supervisor "
            "reports the push, when CI attests a passed suite_green on that branch, or when "
            "the item leaves review")
    # GRPH-946: and there is something to read at all. An item with no branch and no PR url
    # cannot be reviewed, only bounced for being unreadable — which is how SA-575's real
    # defects went unreviewed. Rows that predate the `update_item` gate land here.
    if not items_svc.reviewable_handoff(it):
        return WITHHELD_NOTHING_TO_READ, "it has no branch and no PR url to read"
    # GRPH-1010: and the branch it names still exists, or its merge is known. A merged PR's
    # branch is deleted, and a reviewer handed it can only report it unreadable — a loop that
    # spawned nine such children in three cycles is how this was found. With a merge commit
    # recorded the item IS offered: the reviewer reads that commit, and `claim_review` says so.
    gone = branch_gone(it)
    # A ledger-only item's artifact is not on the branch (GRPH-2006), so a stale one gone
    # from the remote leaves the PRD version it names just as readable.
    if gone is not None and not gone[1] and not items_svc.is_ledger_only(it):
        return WITHHELD_BRANCH_GONE, (
            f"its branch {gone[0]} is gone from the remote and no merge commit is recorded, "
            "so there is nothing to read. Released when a merge commit is recorded on the item "
            "(a `url` receipt with `commit`); work merged by hand is closed by its owner")
    # GRPH-1730. A pushed branch with no linked PR is readable and still not reviewable:
    # sign_off refuses `pr_missing`, and a reviewer who takes the row holds it for the
    # lease. `review_held` then hides it from the supervisor, so the PR open is never
    # retried. Withheld until a PR url is recorded. A second ready row is what gets
    # handed out instead — sort order used to hand this one out first.
    if _review_pr_unlinked(it):
        return WITHHELD_PR_UNLINKED, (
            "its branch has no linked PR, so sign_off would be refused pr_missing. "
            "Released when a PR url is recorded on the item")
    # GRPH-827: and inside the scope this seat was minted for. Review is scoped for the same
    # reason building is — and the reviewer is the half that can also SIGN OFF.
    if not items_svc.in_scope(it, scope):
        return WITHHELD_OUT_OF_SCOPE, (
            f"your seat is scoped to {scope}; it belongs to {it.prd_id or 'no PRD'}")
    # GRPH-1055: and this reviewer declared every capability a clause asked for. A fleet child
    # is refused `gh` (`shim.py` DEFAULT_DENY) and used to be handed the clause anyway; five of
    # them left SA-667 without resolving it.
    missing = missing_clause_capabilities(me.capabilities if me is not None else None,
                                          it.description or "")
    if missing:
        return WITHHELD_CAPABILITY, (
            "an acceptance clause needs " + ", ".join(f"`{n}`" for n in sorted(missing))
            + ", which you did not declare")
    # GRPH-1292. claim_cluster already withholds an item whose dependency is not done.
    # claim_review did not, so a reviewer was handed a walk whose brief still listed the
    # blocker, and sign_off then marked it done. Withheld here — the one filter
    # claim_review uses. An unclaimed row can still be signed off, which is how a
    # planner records waive={"dependencies_done": "<why>"}.
    open_deps = unfinished_dependencies(db, it)
    if open_deps:
        return WITHHELD_DEPENDENCY, (
            "still depends on work that is not done: " + ", ".join(open_deps)
            + ". sign_off refuses until those are done, or a planner waives it on the "
            'record with waive={"dependencies_done": "<why>"}')
    return None


def review_withheld(db: Session, *, agent_id: str, project_id: str | None = None,
                    lease_seconds: int = DEFAULT_LEASE_SECONDS,
                    skip: list[str] | None = None) -> list[dict]:
    """Every in-review item `claim_review` would not hand this caller, each with the rule.

    `[{item, title, rule, reason}]`, in queue order. Items the caller passed in `skip` are left
    out: it declined them itself. An empty list beside an empty claim means the queue really is
    empty for everybody, which is the only case "nothing awaiting review" may be said.
    """
    me = db.get(Agent, agent_id)
    scope = items_svc.seat_scope(db, agent_id)
    stmt = select(Item).where(Item.status == "review")
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    # GRPH-3087. A review-seat key is told about its own item only: naming the rest of the
    # queue would read items it may not read.
    seat_item = review_seat_item(db, me)
    if seat_item is not None:
        stmt = stmt.where(Item.id == seat_item)
    declined = set(skip or [])
    out: list[dict] = []
    for it in db.scalars(stmt.order_by(Item.sort_order, Item.number)).all():
        if it.id in declined or it.key in declined:
            continue
        why = review_withholding(db, it, agent_id=agent_id, me=me, scope=scope,
                                 lease_seconds=lease_seconds)
        if why is not None:
            out.append({"item": it.key or it.id, "title": it.title or "",
                        "rule": why[0], "reason": why[1]})
    return out


def review_seat_item(db: Session, agent: Agent | None) -> str | None:
    """The one item `agent`'s credential may review, when it is a review-seat key (GRPH-3087).

    None for every other agent: an ordinary key, or no agent at all.
    """
    if agent is None or not agent.api_key_id:
        return None
    key = db.get(ApiKey, agent.api_key_id)
    if key is None or not key.review_seat_id:
        return None
    # A bound key with no item reviews nothing; a sentinel no item id equals.
    return key.review_item_id or ""


def review_item_in_review(db: Session, item_id: str | None) -> bool:
    """Whether the item a review-seat key is bound to is still in `review` (GRPH-3503).

    The key's lifetime is derived from this on every call. A missing item, or one that
    has left review, ends the key.
    """
    if not item_id:
        return False
    item = db.get(Item, item_id)
    return item is not None and item.status == "review"


def claim_review(db: Session, *, agent_id: str, project_id: str | None = None,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS,
                 skip: list[str] | None = None) -> Item | None:
    """Lease an item awaiting review that this agent did NOT build.

    **`WHERE built_by != caller` is the entire invariant** — authorship, not the lease. It was
    `claimed_by` and that is how End wave defeated it: releasing a lease erased the author, and
    `independent(reviewer, None)` reads "nothing to be independent of" (GRPH-377). With one agent in the fleet this
    correctly returns nothing: self-review stops being a procedural discipline somebody
    remembers and becomes a clause the database enforces.

    Prefers a reviewer of a DIFFERENT VENDOR where the fleet has one. A Claude reviewer
    approving Claude work is a different agent but not a different error distribution — same
    training, same blind spots, same things it does not think to check. That upgrades the
    invariant from preventing self-review to preventing monoculture review, and it is the
    concrete payoff for running four heterogeneous windows rather than four identical ones.
    Preference, not requirement: a same-vendor review is far better than none.
    """
    # GRPH-1089. Raised, not filtered to None. None is "nothing awaiting review", and a
    # bound-only child that has finished its item would read that as an empty queue and
    # exit believing the board was clear. The refusal names the binding. A seat without
    # the flag is unaffected — a wave's finished workers still review each other.
    if reason := items_svc.bound_only_refusal(db, agent_id):
        raise items_svc.BoundOnlySeat(reason)
    refuse_build_only_review(db, agent_id=agent_id)
    me = db.get(Agent, agent_id)
    scope = items_svc.seat_scope(db, agent_id)
    stmt = select(Item).where(Item.status == "review")
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    declined = {s for s in (skip or [])}
    from app.services import bench as bench_svc
    bench_only = bench_svc.review_restriction(db, agent_id)
    if bench_only is not None:
        stmt = stmt.where(Item.id.in_(bench_only)) if bench_only else stmt.where(False)
    # GRPH-3087. An agent on a review-seat key is handed its own item or nothing, never the
    # head of the queue.
    seat_item = review_seat_item(db, me)
    if seat_item is not None:
        stmt = stmt.where(Item.id == seat_item)
    candidates = [
        it for it in db.scalars(stmt.order_by(Item.sort_order, Item.number)).all()
        # Declined this round — see `claim_next`. A reviewer that must refuse the top item
        # (its own work) otherwise gets it back on every call and never sees the rest.
        if it.id not in declined and it.key not in declined
        and review_withholding(db, it, agent_id=agent_id, me=me, scope=scope,
                               lease_seconds=lease_seconds) is None
    ]
    if not candidates:
        return None

    my_vendor = ((me.capabilities or {}).get("vendor") if me else None)
    # One candidate or none has nothing to prefer between, so no author is read.
    if len(candidates) > 1 and isinstance(my_vendor, str) and my_vendor.strip():
        # Same folding as the receipt (GRPH-1120). Preferring a `grok` reviewer
        # for an `xai` author would hand same-model review out as the cross-vendor
        # case this sort exists to find.
        mine = canonical_vendor(my_vendor)
        authors = {}
        # GRPH-3574: only these candidates' authors. The table grows with every child a
        # drain starts, and reading all of it cost seconds on every claim.
        built_by = {it.built_by for it in candidates if it.built_by}
        for author in (a for ids in _batches(sorted(built_by))
                       for a in db.scalars(select(Agent).where(Agent.id.in_(ids)))):
            declared = (author.capabilities or {}).get("vendor")
            authors[author.id] = (canonical_vendor(declared)
                                  if isinstance(declared, str) and declared.strip()
                                  else declared)
        cross = [it for it in candidates if authors.get(it.built_by) != mine]
        candidates = cross or candidates

    # An existing reviewer picks up their own completed pass before opening another review.
    item = next((it for it in candidates if (review_wait(it) or {}).get("reviewer") == agent_id),
                candidates[0])
    items_svc.lock_review_row(db, item)
    if item.status != "review" or review_withholding(
            db, item, agent_id=agent_id, me=me, scope=scope, lease_seconds=lease_seconds):
        return None
    # The HOLD, not the verdict. `reviewed_by` is written once, at sign-off, by whoever
    # actually decided — so an abandoned review can never look like a completed one.
    already_mine = review_claim_holder(item, lease_seconds=lease_seconds) == agent_id
    item.review_claimed_by = agent_id
    if not already_mine:
        # **RE-CLAIMING WHAT YOU ALREADY HOLD DOES NOT RESTART THE CLOCK** (GRPH-771).
        #
        # It used to, and that quietly disabled the age expiry the hold depends on: a loop
        # calling `claim_review` on a poll gets its own item back — it is still the holder, so
        # it is still eligible — and every call reset `review_claimed_at`. Measured on the
        # deployed instance: GRPH-A142 called `claim_review` every 50 seconds and nothing
        # else, so a 600-second lease never came within 550 seconds of lapsing and the item
        # sat in `review` indefinitely while no other reviewer was ever offered it.
        #
        # It also made `held_for_seconds` lie in the most damaging direction: the field added
        # to make a stall visible measured time-since-last-poll, so an item stuck for an hour
        # rendered as "held 5s" — fresher-looking the harder the loop spun.
        #
        # The hold is measured from when it was FIRST taken, however often the holder asks
        # again. It lapses when the holder stops heartbeating, and in any case at the ceiling
        # (`review_hold_ceiling_seconds`, GRPH-2564): a live reviewer reading a large diff
        # keeps it past the 600s lease, and a loop that never decides still releases it.
        item.review_claimed_at = datetime.now(timezone.utc)
        # And COUNT the take. Releasing the item is not the same as noticing: a loop that
        # re-takes what it just let lapse looks, on any single read, exactly like a reviewer
        # who started a moment ago. "Taken 7 times, no verdict" is the sentence that
        # separates them, and it is the one nobody could say on the deployed instance.
        if (review_wait(item) or {}).get("reviewer") != agent_id:
            item.review_takes = (item.review_takes or 0) + 1
    db.commit()
    db.refresh(item)
    return item


# Below this effort, agent-distinct review is sufficient on its own (PRD-17 D9). An
# adversarial pass on a one-line fix is pure tax, and a gate that fires on trivia is a gate
# people route around — which is the AL-96 trust failure that kept GRPH-321 parked for months.
# The threshold is what answers that objection directly: the cheapest way to satisfy this gate
# is never to avoid it.
ADVERSARIAL_EFFORT_THRESHOLD = 3


class MissingAdversarialEvidence(Exception):
    """Above-threshold work signed off with nothing that tried to break it."""


class SabotageRequired(Exception):
    """The `review.sabotage_required` library rule is on and this sign-off carries no reviewer
    sabotage whose tests failed (GRPH-1260)."""


class GapUnlinked(Exception):
    """The `review.gap_blocks_sign_off` library rule is on and a not-done note has no follow-up
    item linked (GRPH-1270)."""


class HumanClauseBlocked(Exception):
    """The `accept.human_clause_blocks` library rule is on and an agent tried to sign off an
    item with a clause flagged `human-only` (GRPH-1274)."""


class ReviewerPropertyRequired(Exception):
    """The `review.distinct_vendor` library rule is on and this reviewer does not show the
    property it asks for (GRPH-1269)."""


class UncomparedPredicate(Exception):
    """A sign-off whose receipt carries a check that could not run, and no waiver (GRPH-1007).

    Raised rather than minted, because `sign_off` writes `item.status = "done"` itself and
    never passes through the completion gate in `items.py`. Without this the honest flag was
    cosmetic: the item reached `done` carrying a receipt that `valid_attestations` rejects,
    which is worse than the lie it replaced — a completed item whose own attestation does not
    validate, and nothing anywhere said so.
    """


class ExternalCIRefused(ValueError):
    """`external_ci` on a sign_off that cannot stand as this item's CI evidence (GRPH-1619).

    The item declares no other repo, the declared repo is this project's own, or the cited
    run does not name that repo, the attested commit, or a successful conclusion. A
    ValueError because the caller fixes it by changing the call (or by bouncing on a red run).
    """


class WaiverShape(ValueError):
    """`waive` arrived in a shape the server cannot read as {predicate: reason} (GRPH-1007).

    Distinct from an EMPTY waiver, which is not an error: `{}` names no predicate, so the gate
    simply refuses with its own message. This is for an argument that is not a mapping at all.
    Reading that as "waived nothing" would answer a caller who meant to waive something with
    the gate's message about a missing base — a different problem from the one they have.
    """


def _waiver(waive) -> dict[str, str]:
    """`waive` as {predicate: reason}, with blank reasons dropped.

    Tolerates a JSON *string*. An MCP client that serialises an object-typed argument as text
    is not sending bad input: the manifest it was handed declares `waive` as `object`, nothing
    between the JSON-RPC envelope and here coerces it, and the comprehension below used to run
    `.items()` straight on whatever arrived — `AttributeError` for a string, surfacing as
    `internal error executing 'sign_off'`. That teaches a reviewer the documented escape hatch
    is broken rather than that it sent the wrong shape, and it is how GRPH-1003 sat unsignable
    through two retries after the gate it was waiting on had already been fixed and deployed.

    Why this is a separate function with its own tests: every GRPH-1007 test reached the waiver
    by calling `_predicate(..., waived={...})` or by hand-building an attestation row. Sixteen
    tests, none of which called `sign_off(waive=...)`, so the one path production takes was the
    one path unproven.
    """
    if waive is None or waive == "":
        return {}
    if isinstance(waive, str):
        try:
            waive = json.loads(waive)
        except ValueError:
            raise WaiverShape(
                "waive must be an object of {predicate: reason}; this was a string that is "
                'not JSON. Example: waive={"commit_is_not_the_base": "<why>"}') from None
    if not isinstance(waive, dict):
        raise WaiverShape(
            f"waive must be an object of {{predicate: reason}}, not "
            f"{type(waive).__name__}. "
            'Example: waive={"commit_is_not_the_base": "<why>"}')
    return {str(k): str(v).strip() for k, v in waive.items() if str(v or "").strip()}


class AttestedTheBase(Exception):
    """The reviewer attested the commit its branch was cut FROM (GRPH-970)."""


class AttestedAnUnknownCommit(Exception):
    """The reviewer attested a commit that is not a known head of the item (GRPH-1282)."""


def _carries_pr_url(item: Item, evidence) -> bool:
    """Whether the item has a pull/merge request URL, on the row or in evidence."""
    if items_svc.recorded_pr_url(item):
        return True
    return any(isinstance(e, dict) and items_svc.is_pr_url(str(e.get("url") or ""))
               for e in evidence or [])


def hand_pushed_heads(item: Item, evidence) -> list[str]:
    """Commits a hand-opened PR's passing ``suite_green`` covers on this item's branch.

    GRPH-2739. A person, or a user's own agent, merges the trunk into the item's
    branch and opens the PR. No ``gbfleet: head is`` note names the new head, and
    the URL receipt carries no commit. CI still greened that head: the run's
    ``commit`` is often a merge ref, and the branch head the reviewer checked out
    is a commit in the run's ``range``. ``_suite_green_releases`` already reads
    both; ``known_heads`` used to read only ``commit``, so sign-off at the branch
    head was refused.

    The head counts only when all three hold: the item carries a PR URL, the
    attestation's ``branch`` is the item's branch, and ``suite_green`` passed.
    A green run on some other branch does not name a head of this one, and a PR
    with no passing ``suite_green`` does not either. ``known_heads`` already
    keeps an attestation's own ``commit``; the range is what this function adds.
    """
    branch = (getattr(item, "branch", None) or "").strip()
    if not branch or not _carries_pr_url(item, evidence):
        return []
    out: list[str] = []
    for e in items_svc.attestation_receipts(evidence):
        if str(e.get("branch") or "").strip() != branch:
            continue
        if _suite_green_flag(e) is not True:
            continue
        covered = [str(e.get("commit") or "")] + [str(c) for c in (e.get("range") or [])]
        for sha in covered:
            c = sha.strip().lower()
            if items_svc._SHA.fullmatch(c) and c not in out:
                out.append(c)
    return out


def known_heads(item: Item, extra=None) -> list[str]:
    """Every commit the ledger already knows this item's work by, newest-known first.

    The adapter-observed head (`head_commit`), any commit an attestation other than a
    sign-off names (CI, `fleet.worktree`'s is a base and is excluded by `cut_from_commits`
    being checked first), a PR receipt's commit, the builder's `gbfleet: committed`
    notes, the head a supervisor note names (`items.HEAD_MARKER`: a trunk merge or a
    reaped build, GRPH-2429), and a hand-opened PR's branch head that a passing
    `suite_green` on this item's branch covers in its commit or range (GRPH-2739).
    `extra` is evidence arriving with the call (a CI receipt posted with the
    sign-off). Empty means nobody reported one, and the head check cannot run.
    """
    out: list[str] = []

    def add(sha) -> None:
        c = str(sha or "").strip().lower()
        if items_svc._SHA.fullmatch(c) and c not in out:
            out.append(c)

    evidence = list(item.evidence or []) + [e for e in (extra or []) if isinstance(e, dict)]
    add(getattr(item, "head_commit", ""))
    for e in items_svc.attestation_receipts(evidence):
        if e.get("adapter") not in ("fleet.sign_off", items_svc.WORKTREE_ADAPTER):
            add(e.get("commit"))
    for e in evidence:
        if not isinstance(e, dict):
            continue
        if e.get("kind") == "url" and e.get("commit"):
            add(e.get("commit"))
    for sha in items_svc.committed_commits(evidence):
        add(sha)
    # GRPH-2429: the head a supervisor merge or reap left the branch at. A child that merges
    # main into a conflicting branch and hands off inside one lease beat leaves no
    # `committed` note for that commit; the reap's build outcome and the supervisor's own
    # trunk merge are the records that name it.
    for sha in items_svc.recorded_heads(evidence):
        add(sha)
    # GRPH-2739: the branch head a hand-opened PR's green CI covered. Dropping this
    # call leaves `hand_pushed_heads` correct and unused — sign-off at that head is
    # refused again, which is the sabotage the test names.
    for sha in hand_pushed_heads(item, evidence):
        add(sha)
    return out


class ClauseCapability(Exception):
    """The reviewer did not declare a capability an acceptance clause requires (GRPH-1055).

    Raised rather than recorded, because quoting the clause in a `{kind: test}` line is not
    running `gh`. A child the shim refuses can still type the clause's words; the gate has to
    refuse that, or the routing skip in `claim_review` is a suggestion a direct `sign_off`
    walks past.
    """


class DependenciesOpen(Exception):
    """sign_off refused: a dependency link still points at work that is not done (GRPH-1292)."""


class MissingAcceptanceCoverage(Exception):
    """Work signed off while an acceptance clause has no named test (GRPH-884)."""


class FiledFixShape(MissingAcceptanceCoverage):
    """A line item or blocking fix lost its acceptance clauses or touchpoints (GRPH-1683)."""


class UnreadableAcceptance(MissingAcceptanceCoverage):
    """The description states acceptance in a shape the gate cannot read (GRPH-893).

    A subclass because it IS a coverage refusal — nothing was shown to cover those clauses —
    but the fix is different: restate the clauses as a list, not add a test.
    """


# The headings a clause list may sit under. `tests` is the GRPH-884 convention; the other two
# are what planners actually write when nobody told them it (GRPH-893: SA-498).
_ACCEPTANCE_HEADINGS = {"tests", "acceptance", "acceptance criteria"}
_HEADING = re.compile(r"^(#{2,3})\s+(.*?)\s*#*$")
# A parenthetical qualifier on the label: `Acceptance (D3)`, `Acceptance criteria (draft)`.
# It is not a different word. Without it, `**Acceptance (D3):**` matches none of the
# patterns below and the gate records "no clauses written" (GRPH-1289).
_ACCEPTANCE_QUALIFIER = r"(?:\s*\([^)\n]{1,60}\))?"
# An `Acceptance:` / `Acceptance.` label — `Acceptance: the gate names…`,
# `**Acceptance:**`, `**Acceptance (D3):**`, `**Acceptance.**`, `Acceptance (D3):`.
# The trailing `.` is the same terminator as `:`. Prose after it stays inline
# (group 1), which the walker reports as unreadable rather than as clauses.
_ACCEPTANCE_LABEL = re.compile(
    rf"^[\W_]*acceptance(?:\s+criteria)?{_ACCEPTANCE_QUALIFIER}[*_]*\s*[:.][*_]*\s*(.*)$",
    re.IGNORECASE)
# A bold or underscore label with nothing after it — `**Acceptance**`,
# `**Acceptance criteria**`, `__Acceptance__`, `**Acceptance (D3)**`,
# `__Acceptance.__`. The colon and period forms are already `_ACCEPTANCE_LABEL`.
# Without this branch a planner's `**Acceptance**` plus a checklist parses to
# nothing, and the gate records a pass (GRPH-1062, GRPH-1289).
_ACCEPTANCE_BOLD = re.compile(
    rf"^[*_]+acceptance(?:\s+criteria)?{_ACCEPTANCE_QUALIFIER}[*_]*\s*[:.]?\s*[*_]*\s*$",
    re.IGNORECASE)
# A plain label whose only decoration is the parenthetical — `Acceptance (D3)` —
# with nothing after it. Bold and punctuated forms are the patterns above. A
# bare `Acceptance` does not match: that stays unopened (GRPH-1062).
_ACCEPTANCE_QUALIFIED = re.compile(
    rf"^[\W_]*acceptance(?:\s+criteria)?\s*\([^)\n]{{1,60}}\)[*_]*\s*[:.]?[*_]*\s*$",
    re.IGNORECASE)
# A label-shaped line neither pattern opened. `Acceptance` alone, `# Acceptance`,
# `Acceptance criteria` — the word first, a few words, optional colon and wrapping
# marks. A sentence that merely contains the word does not match: "The acceptance
# of this is obvious." is the control that must stay "no clauses written".
_UNOPENED_ACCEPTANCE = re.compile(
    r"^(?:[#>*_~\s`]+)?acceptance\b(?:\s+criteria)?"
    r"(?:\s*\([^)\n]{1,60}\))?(?:\s+[A-Za-z][A-Za-z-]*){0,4}\s*:?\s*[*_`]*\s*$",
    re.IGNORECASE)
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*)$")
#: Task-list prefix on a list item (`- [x] the gate names the clause`). Stripped so the
#: stored clause is the words a reviewer will quote, not the checkbox markup.
_CHECKBOX = re.compile(r"^\[(?:[xX]| )\]\s+")
#: A capability a clause declares it needs, so review can be routed to someone who has it
#: (GRPH-1055). `gh` and `human-only` are the two that showed up in the field. The token is
#: deliberately narrow: a clause that merely MENTIONS `gh` ("children are refused `gh`") is
#: not declaring a need, and inferring one from the word would route that clause away from
#: every child — the same stranding, pointed the other way.
_NEEDS_TOKEN = r"[a-z0-9][a-z0-9_-]*"  # nosec B105 — a regex for a needs-token
_NEEDS_LIST = rf"{_NEEDS_TOKEN}(?:\s*,\s*{_NEEDS_TOKEN})*"
_NEEDS_PREFIX = re.compile(rf"^\[needs:\s*({_NEEDS_LIST})\]\s*", re.IGNORECASE)
_NEEDS_SUFFIX = re.compile(rf"\s*\{{needs:\s*({_NEEDS_LIST})\}}\s*$", re.IGNORECASE)


def _need_tokens(raw: str) -> set[str]:
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def split_clause_needs(text: str) -> tuple[str, frozenset[str]]:
    """Split a declared `{needs: …}` / `[needs: …]` marker off a clause.

    The marker is routing metadata, not part of the words a reviewer quotes. Coverage matches
    the words; leaving the marker in the clause would make every honest receipt miss, and
    stripping it at the refusal would make the two disagree.
    """
    needs: set[str] = set()
    rest = (text or "").strip()
    prefix = _NEEDS_PREFIX.match(rest)
    if prefix:
        needs.update(_need_tokens(prefix.group(1)))
        rest = rest[prefix.end():].strip()
    suffix = _NEEDS_SUFFIX.search(rest)
    if suffix:
        needs.update(_need_tokens(suffix.group(1)))
        rest = rest[:suffix.start()].strip()
    return rest, frozenset(needs)


def _acceptance_heading_key(raw: str) -> str:
    """Map a heading's text onto `_ACCEPTANCE_HEADINGS`.

    A parenthetical qualifier and a trailing `.` or `:` are not a different
    heading: `## Acceptance (D3):` and `## Acceptance.` are `## Acceptance`
    (GRPH-1289). The same decorations on a label are the label patterns above.
    """
    name = re.sub(r"\s*\([^)]*\)", "", (raw or "").strip().lower())
    return name.strip("*_ ").rstrip(":.").strip("*_ ")


def _checklist_follows(lines: list[str], index: int) -> bool:
    """True when a checklist is the next thing after `lines[index]`.

    Blank lines do not count — a label and its list are often separated by one.
    A heading or a line of prose in between means the list belongs to something else.
    """
    for nxt in lines[index + 1:]:
        stripped = nxt.strip()
        if not stripped:
            continue
        if _HEADING.match(stripped):
            return False
        return _LIST_ITEM.match(stripped) is not None
    return False


def _walk_acceptance(description: str) -> tuple[list[tuple[str, frozenset[str]]], list[str]]:
    """The clauses under an acceptance heading, each with the capabilities it declared."""
    rows: list[tuple[str, frozenset[str]]] = []
    unreadable: list[str] = []
    in_section = False
    section_label = ""
    section_count = 0
    lines = (description or "").splitlines()

    def close() -> None:
        nonlocal section_count
        if in_section and section_count == 0:
            unreadable.append(f"{section_label} has no list items under it")

    for index, line in enumerate(lines):
        stripped = line.strip()
        heading = _HEADING.match(stripped)
        if heading:
            level, raw_name = heading.group(1), heading.group(2).strip()
            if _acceptance_heading_key(raw_name) in _ACCEPTANCE_HEADINGS:
                close()
                in_section, section_label, section_count = True, f"`{level} {raw_name}`", 0
            elif level == "##":
                # A `###` that is not an acceptance heading is a sub-heading of whatever
                # section it sits in; a `##` ends it.
                close()
                in_section = False
            continue
        label = _ACCEPTANCE_LABEL.match(stripped)
        if label and not _LIST_ITEM.match(stripped):
            close()
            rest = label.group(1).strip()
            if rest:
                unreadable.append(f'inline "{stripped[:80]}"')
                in_section = False
            else:
                in_section, section_label, section_count = True, "`Acceptance:`", 0
            continue
        # GRPH-1062 / GRPH-1289. A bold label, or a plain label whose parenthetical
        # is the whole decoration, is not a heading. Checked before the unopened
        # scan: these shapes ARE readable. A following list is the clauses; no
        # list is `unreadable`, which sign_off raises as UnreadableAcceptance.
        if ((_ACCEPTANCE_BOLD.match(stripped) or _ACCEPTANCE_QUALIFIED.match(stripped))
                and not _LIST_ITEM.match(stripped)):
            close()
            in_section, section_label, section_count = True, f"`{stripped}`", 0
            continue
        # Acceptance text that opened nothing, with a checklist under it. Leaving it
        # out is how "no clauses found" becomes "no clauses written" again.
        if (not in_section and stripped and not _LIST_ITEM.match(stripped)
                and _UNOPENED_ACCEPTANCE.match(stripped)
                and _checklist_follows(lines, index)):
            unreadable.append(f'unopened "{stripped[:80]}"')
            continue
        if not in_section or not stripped:
            continue
        item = _LIST_ITEM.match(stripped)
        if item and item.group(1).strip():
            text, needs = split_clause_needs(_CHECKBOX.sub("", item.group(1).strip()))
            if text:
                rows.append((text, needs))
                section_count += 1
    close()
    return rows, unreadable


def parse_acceptance(description: str) -> tuple[list[str], list[str]]:
    """Read the acceptance clauses in an item description, and what could not be read.

    Returns `(clauses, unreadable)`. A clause is a markdown list item under a `## Tests`,
    `## Acceptance` or `## Acceptance criteria` heading (`###` too; a parenthetical
    qualifier and a trailing `.` or `:` still count, as in `## Acceptance (D3):`),
    under a bare `Acceptance:` / `Acceptance.` label (including `Acceptance (D3):` and
    `**Acceptance.**`), or under a bold/underscore label (`**Acceptance**`,
    `**Acceptance:**`, `**Acceptance criteria**`, `__Acceptance__`,
    `**Acceptance (D3)**`). `unreadable` names acceptance text that is there but is
    not in that shape: an `Acceptance:` label with prose after it, an acceptance
    heading or opened label with no list under it, or a label-shaped line
    (`Acceptance`, `# Acceptance`) that a checklist follows and that opened no section.

    `unreadable` is the half GRPH-893 added, and it is why this returns two things rather than
    one. The first parser read only `## Tests`, so SA-476 (`Acceptance: …` inline) and SA-498
    (`## Acceptance` + five numbered clauses) both parsed to NOTHING, and the gate recorded
    that as a pass. "No clauses found" and "no clauses written" were the same answer; this is
    what tells them apart.

    A `{needs: gh}` suffix or a `[needs: gh]` prefix is stripped before the clause is stored.
    It is how a clause declares a capability (GRPH-1055); coverage matches the words that
    remain. See `acceptance_needs`.
    """
    rows, unreadable = _walk_acceptance(description)
    return [text for text, _needs in rows], unreadable


def extract_acceptance_clauses(description: str) -> list[str]:
    """The clauses half of `parse_acceptance` — see there for the shapes it reads."""
    return parse_acceptance(description)[0]


def acceptance_needs(description: str) -> frozenset[str]:
    """Every capability an acceptance clause in `description` declared (GRPH-1055).

    The union, not a per-clause map: a reviewer who cannot do one of them cannot finish the
    item, so routing and the sign-off refusal both ask the same question. Empty means no
    clause declared anything — mentioning `gh` in the prose is not a declaration.
    """
    rows, _unreadable = _walk_acceptance(description)
    out: set[str] = set()
    for _text, needs in rows:
        out.update(needs)
    return frozenset(out)


#: What an evidence line says when the clause it names was NOT done (GRPH-945). SA-556's
#: receipt read "... NOT DELIVERED" and coverage passed, because the gate only asked whether
#: the clause text appeared. `\b0 failed` is stripped first: "12 passed, 0 failed" is the
#: commonest honest test summary there is.
_NEGATIVE_EVIDENCE = re.compile(r"\b(not delivered|skipped|cannot|failed)\b")
_ZERO_FAILED = re.compile(r"\b0 (?:tests? )?failed\b")
#: A pytest summary's own skip COUNT, stripped for the same reason as `0 failed` above:
#: "4656 passed, 34 skipped, 0 red" is the literal summary line of a fully green run, and
#: those skips are collection-level (optional deps, engine-specific paths) rather than
#: anything the builder chose to leave out. Reading it as a denial refused a receipt that was
#: MORE complete than the one the gate accepts, and the remedy it prescribed was to delete the
#: number — so the gate rewarded the thinner receipt, in a repo whose recurring defect is
#: absence reading as clean (GRPH-1008).
#:
#: A digit immediately before the word is what separates a count from a claim. "34 skipped" is
#: data; "skipped the Postgres run" and "I skipped that test" carry no count and still deny,
#: which is the abuse GRPH-945 exists for.
_SKIP_COUNT = re.compile(r"\b\d+ (?:tests? )?skipped\b")
#: A clause whose delivery IS a red test — sabotage, revert-and-watch. `failed` in the
#: receipt is then the expected outcome, the same shape a `{kind: sabotage}` row already
#: skips. A normal clause still treats `3 failed` as a denial (GRPH-1008). REPU-588.
_EXPECTED_FAILURE_CLAUSE = re.compile(r"\b(red|fail(?:ed|s|ure)?|sabotage)\b")
#: A sentence boundary: terminal punctuation followed by whitespace or the end. NOT a bare
#: dot, because clause text and receipts are full of `prd-index.json` and `v0.1`.
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)")


def expected_failure_clause(clause: str) -> bool:
    """True when the clause's own text is about a test going red (GRPH-1029)."""
    return bool(_EXPECTED_FAILURE_CLAUSE.search((clause or "").lower()))


def _clause_scope(low: str, clause: str) -> str:
    """The part of an evidence line that is ABOUT the clause: its own sentence, plus a terse
    sentence right after it.

    The denial scan used to read the whole line, and an honest receipt is a paragraph. One
    said "…(PlannerError copy present, the empty-state title absent). Deleting the isError
    branch so a failed read drops through…" and the clause was denied by the word *failed*,
    three clauses of explanation away from the clause it named. Another was denied by
    "…the four literals it cannot resolve from a checkout are allowlisted…", four sentences
    on. Evidence is append-only, so each of those blocked its item for good. A denial is a
    claim made in the same breath as the clause — "the pin lapses — NOT DELIVERED, no clock"
    — and that is the breath this reads.

    The one sentence AFTER is kept when it is terse: "Clause X. Not delivered." is a verdict,
    and six words is where a verdict stops and an explanation starts. Measured against the
    receipts that were wrongly denied, the shortest explanatory follow-on was seventeen words.
    The same rule runs backwards — "Not delivered. Clause X is deferred." — and it runs for
    every mention of the clause on the line, not the first.
    """
    # EVERY mention, not the first. The first version used a single `find`, and a receipt
    # that names the clause twice — "Clause C: implemented … Re-checked on Postgres: C — NOT
    # DELIVERED" — had its denial on the second mention and sailed through, where the
    # whole-line scan it replaced had caught it (review bounce on PR #923).
    scopes: list[str] = []
    i = low.find(clause)
    while i >= 0:
        j = i + len(clause)
        before = [m.end() for m in _SENTENCE_END.finditer(low, 0, i)]
        start = before[-1] if before else 0
        # A terse sentence BEFORE is a verdict too — "Not delivered. C is left for a
        # follow-up." — and the rule is the same one, pointed the other way.
        if before:
            prev_start = before[-2] if len(before) >= 2 else 0
            prev = low[prev_start:start].strip()
            if prev and len(prev.split()) <= 6:
                start = prev_start
        m = _SENTENCE_END.search(low, j)
        end = m.end() if m else len(low)
        m2 = _SENTENCE_END.search(low, end)
        nxt_end = m2.end() if m2 else len(low)
        if len(low[end:nxt_end].split()) <= 6:
            end = nxt_end
        scopes.append(low[start:end])
        i = low.find(clause, j)
    return " ".join(scopes) if scopes else low


def denial_in(clause: str, line: str) -> str:
    """The word in `line` that reads as a verdict against `clause`, or "" for none.

    THE ONE PLACE the denial scan is applied (GRPH-1008 clause 3). The refusal has to name
    the word it matched — a builder who hits this gate never sees a source comment, and the
    rule is now two rules (a skip count or `0 failed` is a count; a denial outside the
    clause's own sentence is explanation), so "the evidence says this was not done" sends
    them guessing. Measured by a reviewer on this very gate: two refusals and a wrong first
    diagnosis, removing the word "failed" when the trigger was different negation entirely.

    Returning the word rather than a bool is what lets `acceptance_contradicted` and the
    refusal share one implementation. Recomputing it at the refusal site would be a second
    copy of the pipeline, and a second copy is how the message and the rule drift apart —
    which is this repo's own recurring defect, not a hypothetical.
    """
    low = line.lower()
    scope = _clause_scope(low, clause.lower())
    # Clause text is cut out before the scan so a clause that itself says "cannot" or
    # "and not the key" is not contradicted by every receipt that quotes it (GRPH-1029 /
    # REPU-579). Residue is what the reviewer wrote around the quote.
    residue = _SKIP_COUNT.sub(" ", _ZERO_FAILED.sub(" ", scope.replace(clause.lower(), " ")))
    # GRPH-1019: a receipt that says the clause IS delivered and discloses an UNCOMMITTED
    # verification artefact is not denying the deliverable when its denial word is about
    # that artefact. Computed once for the line, not the scope: the disclosure is the
    # receipt's, whichever sentence it sits in.
    tool_caveat = _discloses_uncommitted_tool(low, clause.lower())
    for m in _NEGATIVE_EVIDENCE.finditer(residue):
        word = m.group(1)
        if word == "failed" and expected_failure_clause(clause):
            continue
        # Only `cannot` — the GRPH-1005 shape, a limit of the tool. `failed` and `skipped`
        # with the tool as subject report the verification's own outcome on the
        # deliverable: negative evidence about the clause, not a caveat (review bounce on
        # 77a6b5cc).
        if word == "cannot" and tool_caveat and _about_the_tool(residue, m.start(), m.end()):
            continue
        return word
    return ""


#: A receipt saying its clause was delivered: `delivered`, `is implemented`, `ships` —
#: never `not delivered`, which `_NEGATIVE_EVIDENCE` reads as the denial it is (GRPH-1019).
_AFFIRMS_DELIVERY = re.compile(
    r"(?<!not )(?<!n't )\b(?:delivered|implemented|shipped|merged)\b")
#: A receipt disclosing that something it used is not part of the change.
_UNCOMMITTED = re.compile(
    r"\b(?:uncommitted|not committed|isn't committed|not checked in|not in the diff|"
    r"outside (?:this item's |the item's |the )?touchpoints)\b")
#: What a verification artefact is called: the tool, not the deliverable.
_TOOL_NOUN = re.compile(
    r"\b(?:checker|check script|script|verifier|tool|harness|helper|test file|"
    r"artefact|artifact|probe|scratch test)s?\b")
#: Where the phrase holding a denial word stops: a sentence end, `;`, `,`, a bracket, a dash.
_PHRASE_BREAK = re.compile(r"[.!?;,()—–]|\s-\s")
#: Between a subject and the denial word, a sign that the denial has a subject of its own
#: (GRPH-1019 bounce on 872a95b9): a determiner opening another noun phrase ("the checker
#: passed but THE TABLE cannot …"), a clause-opening conjunction or complementiser not
#: directly followed by the denial word ("the checker passed BUT tables cannot …" — while
#: "is not committed and cannot resolve" keeps one subject), or a reporting verb whose
#: object is a new clause ("the checker SHOWS tables cannot …").
_OTHER_SUBJECT = (
    r"\b(?:a|an|the|this|these|those|our|my|their)\s+\S"
    r"|\b(?:and|but|or|so|yet|though|although|while|whereas|because|that|which|who|"
    r"where|when|if)\b(?!\s+(?:also\s+|still\s+|so\s+)?{denial})"
    r"|\b(?:shows?|showed|says?|said|reports?|reported|finds?|found|confirms?|confirmed|"
    r"proves?|proved|means?|meant|tells?|told|indicates?|indicated)\b")

#: A word that may sit directly after the tool noun without becoming a subject of its own:
#: an auxiliary or adverb continuing the tool's own predicate ("the checker IS not
#: committed and cannot …", "the script STILL cannot …").
_SUBJECT_CONTINUES = re.compile(
    r"is|isn't|was|wasn't|are|aren't|were|weren't|has|hasn't|have|haven't|had|hadn't|"
    r"does|doesn't|did|didn't|do|don't|will|won't|would|can|could|should|may|might|must|"
    r"still|also|itself|themselves|alone|just|simply|currently|therefore|then|here|not")

#: A pronoun standing for the tool: `it`/`its`, directly before the denial word.
_PRONOUN = re.compile(r"\bits?\b")


def _nearest_subject_is(between: str, denial: str) -> bool:
    """Whether nothing in `between` — the text from a subject to the denial word — gives
    the denial a subject of its own. A relative `that`/`which` directly after the subject
    ("the checker that verified it …") is the subject's own clause, not a new one."""
    head = re.match(r"\s*(?:that|which)\b", between)
    body = between[head.end():] if head else between
    # A bare word directly after the tool noun that is not an auxiliary or adverb makes the
    # tool noun a modifier: in "the checker TABLES cannot …" the head noun is the subject
    # (review bounce on 77a6b5cc).
    first = re.match(r"\s*([a-z'’]+)", between)
    if not head and first and not _SUBJECT_CONTINUES.fullmatch(first.group(1)):
        return False
    # The denial word is appended so a conjunction directly before it ("… and cannot")
    # can be told from one that opens a clause with a subject of its own.
    return not re.search(_OTHER_SUBJECT.replace("{denial}", re.escape(denial)), body + denial)


def _discloses_uncommitted_tool(low: str, clause: str) -> bool:
    """Whether a receipt asserts its clause is delivered AND discloses that a verification
    artefact behind it is not committed (GRPH-1019).

    GRPH-1005's builder wrote "delivered, verified by a doc-driven claim checker … It is not
    committed (a new test file is outside this item's touchpoints); the four literals it
    cannot resolve from a checkout are allowlisted". Two reviewers could not sign the merged,
    green item: `cannot` read as the clause being undelivered. A builder who omitted the
    sentence would have passed — the gate rewarded silence.
    """
    residue = low.replace(clause, " ")
    return bool(_AFFIRMS_DELIVERY.search(residue) and _UNCOMMITTED.search(residue)
                and _TOOL_NOUN.search(residue))


def _about_the_tool(residue: str, start: int, end: int) -> bool:
    """Whether the denial word at `[start, end)` is about a verification artefact rather
    than the deliverable (GRPH-1019). Who the denial is about decides, not how far away it
    sits — and who it is about is its NEAREST SUBJECT.

    The denial is the tool's when, inside its phrase, the last tool noun before it is its
    nearest subject: no other noun phrase, clause-opening conjunction or reporting verb in
    between (`the checker cannot resolve X`, `the checker that verified it is not committed
    and cannot resolve X`). A tool noun elsewhere in the phrase is not enough: in "the
    uncommitted checker passed but the table cannot be published" the denial is the
    table's (review bounce on 872a95b9).

    A bare `it` is the weakest attribution, so it counts only directly before the denial
    word and only in a sentence wholly about the tool: one that names the tool or discloses
    it is not committed, and makes no delivery claim of its own (the GRPH-1005 shape, "It is
    not committed …; the literals it cannot resolve are allowlisted"). In the sentence that
    claims delivery `it` could be the deliverable, and an ambiguous denial still refuses
    (review bounce on 502bdf96).
    """
    breaks_before = [m.end() for m in _PHRASE_BREAK.finditer(residue, 0, start)]
    lo = breaks_before[-1] if breaks_before else 0
    denial = residue[start:end]
    tools = list(_TOOL_NOUN.finditer(residue, lo, start))
    if tools and _nearest_subject_is(residue[tools[-1].end():start], denial):
        return True
    pronouns = list(_PRONOUN.finditer(residue, lo, start))
    if not pronouns or residue[pronouns[-1].end():start].strip():
        return False
    ends_before = [m.end() for m in _SENTENCE_END.finditer(residue, 0, start)]
    s_lo = ends_before[-1] if ends_before else 0
    s_after = _SENTENCE_END.search(residue, end)
    sentence = residue[s_lo:s_after.end() if s_after else len(residue)]
    return bool((_TOOL_NOUN.search(sentence) or _UNCOMMITTED.search(sentence))
                and not _AFFIRMS_DELIVERY.search(sentence))


#: Why a receipt was read as denying its clause, stated at the point of refusal rather than
#: in a source comment. One string, so the gate and its explanation cannot disagree.
DENIAL_RULE = (
    "A denial counts only inside the clause's OWN sentence: a skip count (`34 skipped`) and "
    "a zero failure count (`0 failed`) are read as counts, though `3 failed` still denies "
    "unless the clause itself is about an expected red test (then `1 failed` / `FAIL` are "
    "the receipt, not a verdict), "
    "and a denial word in a neighbouring sentence is explanation. Text quoted from the "
    "clause is the claim, not a denial. Coverage is `{kind: test}` whose detail names the "
    "clause — a `{kind: note}` that cites it does not. The verdict is the latest evidence "
    "block that speaks to the clause: a later `{kind: test}` that names it and does not "
    "deny it supersedes an earlier denial, and the old line stays on the record because "
    "evidence only appends (GRPH-1054). A note, screenshot, or other kind that merely "
    "mentions the clause does not clear a denial, and a denial and a pass in the same "
    "receipt are still a denial — including a denial on the next line that does not "
    "repeat the clause and names no other one (`the pin lapses after timeout` / "
    "`NOT DELIVERED, no clock`, or `clause — 12 passed` / `NOT DELIVERED`). If the "
    "clause IS delivered, say so in a new `{kind: test}` receipt, in the sentence that "
    "names it, and keep the caveat in a sentence of its own. If the caveat is about a "
    "verification tool rather than the deliverable — a checker or script that is not "
    "committed — write that the clause is delivered and that the tool is not committed, "
    "naming the tool (`the checker cannot resolve X`), and the denial word is read as "
    "the tool's (GRPH-1019); better still, put the tool's caveat in a `{kind: note}` and "
    "keep the clause receipt to what is committed"
)


def acceptance_contradicted(clauses: list[str], evidence: list[dict]) -> dict[str, str]:
    """Each clause whose latest evidence block denies it, mapped to that denying line.

    Read block by block, in list order (append order — evidence only grows). Within a block,
    the clause's own text is cut out before scanning, so a clause that itself says "cannot"
    is not contradicted by a receipt that quotes it. Sabotage receipts are skipped: "2 test(s)
    failed" is what a sabotage that WORKED says.

    The latest block that speaks to the clause is the verdict (GRPH-1054). An earlier
    "NOT DELIVERED" used to convict forever, because this function locked the first denial
    and nothing appended afterwards could unsay it — SA-601 and SA-629 sat in review until
    an admin deleted the line. A later `{kind: test}` that names the clause and does not
    deny it supersedes that denial. The old line stays; it stops outranking the correction.

    A later note that merely mentions the clause does not. Absence of a denial word is not
    delivery, and the denied test line would still satisfy coverage the moment the
    contradiction disappeared. A denial and a pass inside ONE receipt stay a denial: the
    correction is a new receipt, and a block that contradicts itself does not get the
    reassuring sentence picked out of it. A denial that arrives after a pass still convicts.

    A newline is not a new claim (GRPH-1054 bounce). `the pin lapses after timeout` and
    `NOT DELIVERED, no clock` on the next line are one verdict, and so are `clause — 12
    passed` and `NOT DELIVERED`. Skipping a line that did not repeat the clause let that
    block read as a pass and clear a stored denial. A line that names a different clause
    is that clause's verdict. A long explanatory follow-on is still explanation: the
    sentence scope in `denial_in` is what decides, applied to the lines folded together.
    """
    verdict: dict[str, str] = {}
    for e in evidence or []:
        if not isinstance(e, dict) or e.get("kind") == "sabotage":
            continue
        lines = [ln for ln in str(e.get("detail") or "").splitlines() if ln.strip()]
        for c in clauses:
            about = _lines_about(c, lines, clauses)
            if not about:
                continue
            # Folded, so a denial sentence that did not repeat the clause is still inside
            # the clause's own sentence — the same scope `denial_in` already applies to
            # one line. The first line that carries the verdict is the one the refusal
            # quotes; a later clean line in the SAME block does not unsay it.
            word = denial_in(c, " ".join(about))
            if word:
                verdict[c] = _quoting_line(c, about, word)
            elif e.get("kind") == "test":
                verdict.pop(c, None)
    return verdict


def _lines_about(clause: str, lines: list[str], clauses: list[str]) -> list[str]:
    """The lines of one receipt that speak about `clause`.

    A line that names no clause belongs to the clause named on the line before it, and
    a run of such lines before any clause belongs to the first clause this receipt names.
    A line that names a different clause is not about this one. Empty when the receipt
    never names `clause`.
    """
    cl = clause.lower()
    out: list[str] = []
    owners: list[str] = []
    lead: list[str] = []
    seen = False
    for line in lines:
        low = line.lower()
        named = [c.lower() for c in clauses if c.lower() in low]
        if named:
            if cl in named:
                if not seen:
                    out.extend(lead)
                seen = True
                out.append(line)
            lead = []
            owners = named
        elif not owners:
            lead.append(line)
        elif cl in owners:
            out.append(line)
    return out if seen else []


def _quoting_line(clause: str, lines: list[str], word: str) -> str:
    """The line the refusal should quote: the first one that actually carries `word`.

    A line that names the clause and denies it wins, which is the single-line receipt.
    Otherwise it is the continuation that did not repeat the clause — `NOT DELIVERED,
    no clock` under `the pin lapses after timeout`.
    """
    cl = clause.lower()
    for line in lines:
        if cl in line.lower() and denial_in(clause, line):
            return line.strip()
    for line in lines:
        if re.search(rf"\b{re.escape(word)}\b", line.lower().replace(cl, " ")):
            return line.strip()
    return lines[0].strip()


def acceptance_covered(clauses: list[str], evidence: list[dict]
                       ) -> tuple[bool, list[str], dict[str, str]]:
    """Whether every acceptance clause has a named test in the evidence, and none is denied.

    A clause is covered when at least one `{kind: test}` evidence entry's `detail` contains
    the clause text (case-insensitive). Sabotage receipts do NOT substitute — that is the
    defect this gate closes: a sabotage pass can only mutate code some test already reaches,
    so a function with no test is invisible to it.

    A clause whose latest evidence block says it was NOT done fails the gate whatever
    earlier line names it (GRPH-945). A later `{kind: test}` that names the clause and
    does not deny it supersedes that denial (GRPH-1054) — see `acceptance_contradicted`.

    Returns `(passed, uncovered, contradicted)`: `uncovered` names the clauses with no test,
    `contradicted` maps each denied clause to the line that denies it, so the refusal can
    quote it.
    """
    if not clauses:
        return True, [], {}
    test_details = [
        e.get("detail", "").lower()
        for e in (evidence or [])
        if isinstance(e, dict) and e.get("kind") == "test" and e.get("detail")
    ]
    contradicted = acceptance_contradicted(clauses, evidence)
    uncovered = [
        c for c in clauses
        if c not in contradicted and not any(c.lower() in d for d in test_details)
    ]
    return not uncovered and not contradicted, uncovered, contradicted


#: What `near_match` means, said in the refusal so it is not a mystery threshold (GRPH-1020).
NEAR_MATCH_RULE = (
    "a receipt that carries the clause's words in the same order once case, quotes, "
    "backticks, dashes and other punctuation are ignored — or carries every word of the "
    "clause up to its first dash")

#: Where a clause's tail starts: an em/en dash, or a spaced ASCII dash.
_CLAUSE_TAIL = re.compile(r"\s*(?:[—–]|\s-{1,2}\s)")


def _words(text: str) -> tuple[str, list[int]]:
    """`text` as lowercase alphanumeric words joined by single spaces, and for each
    character of that string the index in `text` it came from (a joining space maps to
    the start of the next word)."""
    out: list[str] = []
    where: list[int] = []
    gap = False
    for i, ch in enumerate(text):
        if ch.isalnum():
            if gap and out:
                out.append(" ")
                where.append(i)
            out.append(ch.lower())
            where.append(i)
            gap = False
        else:
            gap = True
    return "".join(out), where


def near_match(clause: str, details: list[str]) -> str | None:
    """The span of a receipt that names `clause` approximately, or None (GRPH-1020).

    Coverage is an exact case-insensitive substring, and the usual reason a clause reads
    as unnamed is that the receipt paraphrased it: `'no override'` for `"no override"`,
    backticks dropped from `` `PYTHONPATH=src` ``, an em-dash tail left off. Those are
    two different states — "no test names this" and "a test names it, not verbatim" —
    and reporting both as the first sends a reviewer to write a test that already exists.

    The span is cut from the receipt as written, so the refusal can show the difference.
    Only a whole-word match counts: `scope` does not near-match inside `telescope`.
    """
    full, _ = _words(clause)
    candidates = [full] if full else []
    head = _CLAUSE_TAIL.split(clause, maxsplit=1)[0]
    head_words, _ = _words(head)
    if head != clause and len(head_words.split()) >= 3 and head_words not in candidates:
        candidates.append(head_words)
    for detail in details:
        words, where = _words(detail or "")
        padded = f" {words} "
        for cand in candidates:
            at = padded.find(f" {cand} ")
            if at < 0:
                continue
            start, end = where[at], where[at + len(cand) - 1] + 1
            return detail[start:end]
    return None


def clause_differences(clause: str, span: str) -> str:
    """What separates a receipt's `span` from the clause, in a few words (GRPH-1020)."""
    import difflib

    diffs: list[str] = []
    sm = difflib.SequenceMatcher(None, clause.lower(), span.lower(), autojunk=False)
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        want, got = clause[i1:i2], span[j1:j2]
        if op == "delete":
            diffs.append(f"missing {want!r}")
        elif op == "insert":
            diffs.append(f"extra {got!r}")
        else:
            diffs.append(f"{got!r} where the clause has {want!r}")
    if len(diffs) > 6:
        diffs = diffs[:6] + [f"and {len(diffs) - 6} more"]
    return ", ".join(diffs) or "differs only in case"


def describe_near_misses(clauses: list[str], evidence: list[dict]) -> dict[str, str]:
    """For each clause a `{kind: test}` receipt names approximately, the sentence saying
    how it differs. A clause no receipt mentions at all is absent here (GRPH-1020)."""
    details = [str(e.get("detail") or "") for e in (evidence or [])
               if isinstance(e, dict) and e.get("kind") == "test" and e.get("detail")]
    out: dict[str, str] = {}
    for c in clauses:
        span = near_match(c, details)
        if span is not None:
            out[c] = f'"{c}" — the receipt reads "{span}" ({clause_differences(c, span)})'
    return out


def needs_reviewer_visual(clause: str) -> bool:
    """A clause about a screenshot is about something a reviewer has to LOOK at (GRPH-945)."""
    return "screenshot" in clause.lower()


def declared_tools(caps: dict | None) -> frozenset[str]:
    """The tools and postures an agent declared, beyond tier/vendor/model (GRPH-1055).

    `declared_capabilities` answers who reviewed whom. This answers whether they can RUN the
    thing a clause named. A fleet child does not have `gh`: the supervisor's PATH shim
    (`fleet/src/gbfleet/shim.py`, `DEFAULT_DENY`) refuses it, because `gh` is the operator's
    forge login. The ledger never saw that refusal — capabilities carried only tier, vendor
    and model — so review kept handing the clause to children who could not complete it.

    Declared, never inferred. A child the operator started with `--allow gh` says so by
    listing `gh` in `capabilities.tools` or `capabilities.allows` (a list, or one string), or
    by setting `capabilities.gh` true. `capabilities.human: true` is a person, and it is the
    only thing that satisfies a `human-only` clause. Having `gh` does not make someone a
    human, and being a human does not grant `gh`.
    """
    caps = caps or {}
    tools: set[str] = set()
    for key in ("tools", "allows"):
        value = caps.get(key)
        if isinstance(value, str) and value.strip():
            tools.add(value.strip().lower())
        elif isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    tools.add(entry.strip().lower())
    for key, value in caps.items():
        if value is True and isinstance(key, str) and key not in ("readonly", "human"):
            tools.add(key.strip().lower())
    if caps.get("human") is True:
        tools.add("human-only")
        tools.add("human")
    return frozenset(tools)


def missing_clause_capabilities(caps: dict | None, description: str) -> frozenset[str]:
    """Capabilities an acceptance clause declared that `caps` does not."""
    return frozenset(acceptance_needs(description) - declared_tools(caps))


def reviewer_can_check(agent: Agent | None, item: Item) -> bool:
    """Whether this reviewer declared every capability the item's clauses require.

    No declaration means yes: an ordinary item stays reviewable by any independent agent.
    An unregistered caller has declared nothing, so a clause that needs a tool is not theirs.
    """
    caps = agent.capabilities if agent is not None else None
    return not missing_clause_capabilities(caps, item.description or "")


def declared_capabilities(db: Session, agent_id: str | None) -> dict:
    """One agent's declared tier, vendor and model, for the receipt and the item (GRPH-945).

    A cheap-on-cheap sign-off has to be visibly different from a frontier or human one, so
    each missing value reads `undeclared` rather than dropping out — an absent tier would
    read as no different from any other.

    Named for the agent rather than the role since GRPH-971, which asks it about the BUILDER
    as well. `reviewer_capabilities(db, item.built_by)` would have read as a mistake at every
    call site that used it honestly.
    """
    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    out = {}
    for field in ("tier", "vendor", "model"):
        v = caps.get(field)
        out[field] = v if isinstance(v, str) and v else "undeclared"
    return out


#: The declared value that means "nothing was said". `declared_capabilities` substitutes it
#: for every missing field, so it is what a comparison has to treat as an unknown.
UNDECLARED = "undeclared"


def review_diversity(reviewer: dict, builder: dict, *, built_by: str | None) -> tuple[bool, str]:
    """Whether reviewer and builder are different vendors, and a sentence saying so.

    A separate question from `independent`, and the distinction is the point. Independence
    asks "are these two separate sessions", and on the p47-ui wave the answer was correctly
    yes: two children, two bound seats, arbitrated by the server exactly as PRD-19 intends.
    They were also the same cheap model reviewing itself, which independence neither asks nor
    should. Conflating the two — as the finding that produced this first did — sends a reader
    looking for a hole in the self-review ban, where there is none.

    **Vendor, not model.** One vendor's two models share a family, a tokenizer and most of
    their failure modes, so vendor is the weaker and therefore the safer boundary to report.
    The sentence still names both models, because "same vendor, different model" and "the same
    model twice" are not the same observation.

    **Two `undeclared` vendors are not the same vendor.** They are two unknowns, and calling
    them one would manufacture a finding out of an absence — the polarity this repo has had
    wrong in both directions. The sentence names which side was missing, so a reader is never
    told a comparison happened that did not.

    Returns `(differs, detail)`. `differs` is True only when both vendors are declared and
    differ; every other case is False with a sentence saying why. The caller RECORDS this and
    does not gate on it: a default refusal of same-vendor review would leave a single-vendor
    shop unable to review anything, which is how a gate earns being routed around (GRPH-321).

    Compared through `canonical_vendor` (GRPH-1090). The sentence still quotes the spellings
    that were stored, so an old `grok` row beside a new `xai` row — or `claude` beside
    `anthropic` — stays legible and says they are one vendor, which a raw string compare
    reported as two.
    """
    who = f"{reviewer['vendor']}:{reviewer['model']} (tier {reviewer['tier']})"
    if not built_by:
        return False, (f"reviewer {who}; author unrecorded, so nothing was compared — the item "
                       "reached review with no built_by")
    by = f"{builder['vendor']}:{builder['model']} (tier {builder['tier']})"
    missing = [side for side, caps in (("reviewer", reviewer), ("builder", builder))
               if caps["vendor"] == UNDECLARED]
    if missing:
        return False, (f"reviewer {who} against builder {by}; not comparable — "
                       f"{' and '.join(missing)} declared no vendor, and two undeclared "
                       "vendors are two unknowns rather than one vendor")
    if canonical_vendor(reviewer["vendor"]) != canonical_vendor(builder["vendor"]):
        return True, f"reviewer {who} reviewed builder {by} — different vendors"
    alias = ""
    if reviewer["vendor"] != builder["vendor"]:
        alias = f" ({reviewer['vendor']} and {builder['vendor']} are one vendor)"
    return False, (f"reviewer {who} reviewed builder {by} — the SAME vendor{alias}"
                   + (" and the same model"
                      if reviewer["model"] == builder["model"]
                      else " on a different model"))



class NotInReview(Exception):
    """A review verdict on work that was never submitted for review (GRPH-383).

    Both verdicts checked WHO was calling and never WHETHER the work had been handed over.
    Found by using the fleet: an item `in_progress` and leased to one agent was taken straight
    to `done` by another. Every gate that existed passed — the two were genuinely independent —
    which is why it survived a suite that tests all of them.

    A verdict on unsubmitted work is not review. It ends somebody else's lease mid-change and
    records a decision about a diff nobody was shown.
    """


def _require_in_review(item: Item, verb: str) -> None:
    if item.status != "review":
        raise NotInReview(
            f"{item.key} is {item.status}, not awaiting review, so there is nothing to {verb} — "
            + ("it is still being worked on by "
               f"{item.claimed_by}; wait for it to reach review" if item.claimed_by
               else "the agent working it has to move it to review first"))


def needs_adversarial_evidence(item: Item) -> bool:
    return (item.effort or 0) >= ADVERSARIAL_EFFORT_THRESHOLD


SABOTAGE_REQUIRED_RULE = "review.sabotage_required"


def require_reviewer_sabotage(db: Session, item: Item, fresh: list) -> None:
    """The `sabotage_receipt` primitive, bound to `review.sabotage_required` (GRPH-1260).

    Reads its on/off and params through the layered resolution (`rule_toggles.resolve`), never
    a constant. Counts only THIS call's evidence: the rule asks for a sabotage the REVIEWER ran,
    so the author's recorded receipts do not satisfy it — which is also what closes the
    effort-0 exemption `needs_adversarial_evidence` leaves open. `min_effort` (default 0: any
    effort) is the only thing that narrows it. A rule absent from the loaded library, or off,
    is no gate: the platform default is the library's own declaration.
    """
    from app.services import rule_toggles

    if SABOTAGE_REQUIRED_RULE not in rule_toggles.LIBRARY:
        return
    state = rule_toggles.resolve(db, SABOTAGE_REQUIRED_RULE, item.project_id)
    if not state["on"]["value"]:
        return
    params = state["params"]["value"] or {}
    if (item.effort or 0) < int(params.get("min_effort", 0)):
        return
    need = max(1, int(params.get("min_tests_failed", 1)))
    best = max((e.get("tests_failed") or 0 for e in items_svc.sabotage_receipts(fresh)),
               default=0)
    if best < need and state.get("state") == "observing":
        # GRPH-1777: observing records what it would have refused, and lets the sign-off through.
        from app.services import rule_observations
        rule_observations.record(db, item.project_id, SABOTAGE_REQUIRED_RULE, "would_refuse",
                                 item_id=item.id, commit=item.head_commit,
                                 detail={"need": need, "best": best})
        return
    if best < need:
        raise SabotageRequired(
            f"{item.key} cannot be signed off while {SABOTAGE_REQUIRED_RULE} is on without a "
            f"sabotage you ran in this sign-off that failed at least {need} test(s) — "
            + (f"the best one failed {best}" if best else "none was recorded"))


GAP_BLOCKS_RULE = "review.gap_blocks_sign_off"


def require_gap_followups(db: Session, item: Item, merged: list) -> None:
    """The `gap_followup_link` primitive, bound to `review.gap_blocks_sign_off` (GRPH-1270).

    Every note the builder marked `done: false` (the structured flag, never its prose) must
    name a follow-up item in its `url` — a key that resolves to a different item. Reads on/off
    through the layered resolution; a rule absent from the loaded library, or off, is no gate.
    `merged` is the item's evidence with this call's appended, so a reviewer may link a gap
    in the sign-off itself by re-sending the note with the follow-up's key.

    Evidence is append-only, so the unlinked original stays beside the re-sent note; the gap
    is judged, not the row (GRPH-3180). A link on any note with the same detail covers them
    all, and a later `done: true` note with that detail records the gap as closed.
    """
    from app.services import keys, rule_toggles

    if GAP_BLOCKS_RULE not in rule_toggles.LIBRARY:
        return
    if not rule_toggles.resolve(db, GAP_BLOCKS_RULE, item.project_id)["on"]["value"]:
        return
    gaps = items_svc.open_gap_notes(merged)
    linked = {items_svc.gap_key(e) for e in gaps
              if keys.resolve_item(db, e.get("url") or "") not in (None, item.id)}
    unlinked = [k for k in map(items_svc.gap_key, gaps) if k not in linked]
    if unlinked:
        raise GapUnlinked(
            f"{item.key} cannot be signed off while {GAP_BLOCKS_RULE} is on and "
            f"{len(unlinked)} not-done note(s) have no follow-up item linked: "
            + "; ".join(repr(d[:80]) for d in unlinked))



HUMAN_CLAUSE_RULE = "accept.human_clause_blocks"


def require_no_human_clause(db: Session, item: Item, agent_id: str) -> None:
    """The `human_only_clause` primitive, bound to `accept.human_clause_blocks` (GRPH-1274).

    The flag is the clause's declared `{needs: human-only}` marker (the same one routing reads),
    so prose that merely mentions a human never counts. When the rule is on, an agent that did
    not declare `capabilities.human` is refused and the item goes to `blocked` with a blocker
    naming each clause; a person's sign-off passes. Reads on/off through the layered
    resolution; a rule absent from the loaded library, or off, is no gate.
    """
    from app.services import rule_toggles

    if HUMAN_CLAUSE_RULE not in rule_toggles.LIBRARY:
        return
    if not rule_toggles.resolve(db, HUMAN_CLAUSE_RULE, item.project_id)["on"]["value"]:
        return
    rows, _unreadable = _walk_acceptance(item.description or "")
    flagged = [text for text, needs in rows if "human-only" in needs]
    if not flagged:
        return
    agent = db.get(Agent, agent_id)
    if "human-only" in declared_tools(agent.capabilities if agent is not None else None):
        return
    blocker = ("human-only acceptance clause(s) need a person to sign off: "
               + "; ".join(repr(t[:120]) for t in flagged))
    item.status = "blocked"
    item.blocker = blocker
    db.commit()
    raise HumanClauseBlocked(
        f"{item.key} cannot be signed off by an agent while {HUMAN_CLAUSE_RULE} is on: "
        + blocker + ". It is now blocked; nothing was signed off")


DISTINCT_VENDOR_RULE = "review.distinct_vendor"


def _distinct_vendor(reviewer: dict, builder: dict, built_by: str | None) -> str:
    """Why the reviewer is NOT of a different vendor than the builder, or "" when it is.

    The same attribution `reviewer_diversity` reports — `declared_capabilities` compared
    through `canonical_vendor` — so the gate and the receipt can never disagree about who is
    which vendor. An unknown on either side is a failure, never a pass: two unknowns are not
    a known difference.
    """
    if not built_by:
        return "the item has no recorded builder, so its vendor is unknown"
    missing = [side for side, caps in (("reviewer", reviewer), ("builder", builder))
               if caps["vendor"] == UNDECLARED]
    if missing:
        return (f"the {' and '.join(missing)} declared no vendor, and an unknown vendor is "
                "never a different one")
    if canonical_vendor(reviewer["vendor"]) == canonical_vendor(builder["vendor"]):
        return (f"reviewer vendor {reviewer['vendor']!r} is the builder's "
                f"({builder['vendor']!r})")
    return ""


#: The properties the `reviewer_property` primitive can require, by name. A rule naming one
#: not here cannot be checked, so it refuses rather than passing.
REVIEWER_PROPERTIES = {"distinct_vendor": _distinct_vendor}


def require_reviewer_property(db: Session, item: Item, agent_id: str) -> None:
    """The `reviewer_property` primitive, bound to `review.distinct_vendor` (GRPH-1269).

    Reads its on/off and params through the layered resolution (`rule_toggles.resolve`), never
    a constant. `property` (default `distinct_vendor`) names what the reviewer must show. A rule
    absent from the loaded library, or off, is no gate; when it is on, absence never reads as
    clean — an undeclared vendor, an unrecorded builder or an unknown property all refuse.
    """
    from app.services import rule_toggles

    if DISTINCT_VENDOR_RULE not in rule_toggles.LIBRARY:
        return
    state = rule_toggles.resolve(db, DISTINCT_VENDOR_RULE, item.project_id)
    if not state["on"]["value"]:
        return
    params = state["params"]["value"] or {}
    prop = params.get("property") or "distinct_vendor"
    check = REVIEWER_PROPERTIES.get(prop)
    why = (check(declared_capabilities(db, agent_id),
                 declared_capabilities(db, item.built_by), item.built_by)
           if check else f"the rule asks for reviewer property {prop!r}, which this server "
                         "cannot check")
    if why:
        raise ReviewerPropertyRequired(
            f"{item.key} cannot be signed off by {agent_id} while {DISTINCT_VENDOR_RULE} is "
            f"on: {why}")


REOPEN_ON_RED_RULE = "merge.reopen_on_red"


def _red_at_signed_head(item: Item, arrived: list) -> tuple[dict, dict] | None:
    """The first arrived attestation that FAILS `suite_green` at a commit a reviewer signed
    off, with its failing predicate, or None.

    Only receipts that arrived on this write: a red run already on the record was handled (or
    not) when it landed, and re-reading it would reopen the item again on every later note.
    Bound to the signed-off commit — a failure at any other head says nothing about the work
    a reviewer passed.
    """
    signed = [a.get("commit") for a in items_svc.attestation_receipts(item.evidence)
              if a.get("adapter") == "fleet.sign_off" and a.get("commit")]
    if not signed:
        return None
    for a in items_svc.attestation_receipts(arrived):
        if a.get("adapter") == "fleet.sign_off":
            continue
        if not any(items_svc.same_commit(a.get("commit"), s) for s in signed):
            continue
        for q in a.get("predicates") or []:
            if q.get("name") == items_svc.CI_PREDICATE and q.get("passed") is False:
                return a, q
    return None


def reopen_on_red(db: Session, item: Item, arrived: list,
                  lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
    """The `reopen_on_red` primitive, bound to `merge.reopen_on_red` (GRPH-1272).

    A server-side transition on attestation intake, not a fleet loop: when a `suite_green`
    attestation FAILS at the head an item was signed off on, the item goes back to its builder
    — `next`, claim cleared, pinned to the author for one lease the way `bounce` pins it — with
    the failure quoted in a note (run url, failing check, commit). Before this the drain logged
    MERGE HELD every cycle and nothing sent the item back (GRPH-P62).

    On/off through the layered resolution. Absent from the library or off: the item stays
    signed off. Mutates `item` without committing; the caller's write commits it. Returns
    whether it reopened.
    """
    from app.services import rule_toggles

    if item.status != "done" or REOPEN_ON_RED_RULE not in rule_toggles.LIBRARY:
        return False
    red = _red_at_signed_head(item, arrived)
    if red is None:
        return False
    if not rule_toggles.resolve(db, REOPEN_ON_RED_RULE, item.project_id)["on"]["value"]:
        return False
    att, pred = red
    commit = str(att.get("commit") or "")
    run = att.get("run_ref") or "no run url recorded"
    check = pred.get("detail") or pred.get("name")
    reason = (f"{REOPEN_ON_RED_RULE}: CI failed {items_svc.CI_PREDICATE} at the signed-off head "
              f"{commit[:12]} — failing check: {check}; run: {run}")
    release_reservations(db, item_id=item.id)
    author = item.built_by
    _release_to_open(db, item)
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    item.reviewed_by = None
    item.reviewed_by_capabilities = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.review_takes = 0
    item.bounce_pinned_to = author
    item.bounce_pinned_until = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
                                if author else None)
    item.bounce_reason = reason
    item.bounce_kind = None  # not a reviewer's bounce; see `bounce` (GRPH-2369)
    item.bounced_by = _by_program()
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "note", "detail": reason,
        "url": run if str(run).startswith("http") else ""}])
    return True


#: The prefix `gbfleet until` writes on `bounce_reason` when a red suite sends a review row
#: back (`fleet/src/gbfleet/until.py`, `CI_RED_BOUNCE`). The return keys off this string.
#: A human sentence that mentions CI does not start with it and stays where it was put.
CI_RED_BOUNCE_PREFIX = "gbfleet CI red:"

#: Note prefix for the return, parallel to the fleet's `gbfleet.review_ci_red`.
REVIEW_CI_GREEN_NOTE = "gbfleet.review_ci_green"


def _suite_green_flag(receipt: dict) -> bool | None:
    """True when this attestation passes `suite_green`, False when it fails it, else None.

    A failing predicate wins over a passing one on the same receipt. `passed` must be a
    real bool: a truthy string is not a verdict.
    """
    flag: bool | None = None
    for q in receipt.get("predicates") or []:
        if not isinstance(q, dict) or q.get("name") != items_svc.CI_PREDICATE:
            continue
        if q.get("passed") is False:
            return False
        if q.get("passed") is True:
            flag = True
    return flag


def _passing_suite(arrived: list) -> dict | None:
    """The first arrived attestation that passes `suite_green` at a real commit, or None.

    Run-start markers are not attestations (`attestation_receipts` drops them). A commit
    shorter than 7 characters is below `same_commit`'s floor and is not an identity.
    """
    for receipt in items_svc.attestation_receipts(arrived):
        if len(str(receipt.get("commit") or "").strip()) < 7:
            continue
        if _suite_green_flag(receipt) is True:
            return receipt
    return None


def _suite_failed_at(arrived: list, commit: str) -> bool:
    """Whether this write also fails `suite_green` at `commit`."""
    for receipt in items_svc.attestation_receipts(arrived):
        if not items_svc.same_commit(receipt.get("commit"), commit):
            continue
        if _suite_green_flag(receipt) is False:
            return True
    return False


def _ci_red_returnable(item: Item) -> bool:
    """A row the fleet sent back for a red suite and has not since blocked by hand.

    `bounce` and the fleet's later red-head write both clear `blocker`. A blocker set
    after that is a person's hold, and a green suite does not lift it.
    """
    return (item.status == "next"
            and str(item.bounce_reason or "").startswith(CI_RED_BOUNCE_PREFIX)
            and not str(item.blocker or "").strip())


def _has_passing_suite_at(evidence, commit: str) -> bool:
    for receipt in items_svc.attestation_receipts(evidence):
        if not items_svc.same_commit(receipt.get("commit"), commit):
            continue
        if _suite_green_flag(receipt) is True:
            return True
    return False


def _apply_ci_green_return(item: Item, passing: dict, *, copy_receipt: bool) -> None:
    """Move one CI-red row back to review. Does not commit.

    Clears the bounce pin so the author reservation ends with the red run. Clears the
    review lease too: `bounce` already dropped it, and a stale holder must not keep the
    row out of `claim_review`. Does not touch `built_by`.
    """
    commit = str(passing.get("commit") or "").strip()
    run = str(passing.get("run_ref") or "")
    if copy_receipt and not _has_passing_suite_at(item.evidence, commit):
        item.evidence = items_svc.append_evidence(item.evidence, [passing])
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "note",
        "detail": (f"{REVIEW_CI_GREEN_NOTE}: {items_svc.CI_PREDICATE} passed at "
                   f"{commit[:12]}; returned to review"),
        "url": run if run.startswith("http") else "",
    }])
    item.status = "review"
    item.bounce_reason = ""
    item.bounce_kind = None  # not a reviewer's bounce; see `bounce` (GRPH-2369)
    item.bounced_by = None
    item.bounce_pinned_to = None
    item.bounce_pinned_until = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.review_takes = 0


def return_on_green(db: Session, item: Item, arrived: list) -> list[Item]:
    """Return rows a red suite bounced, once `suite_green` passes (the CI-red stall).

    The other half of the fleet's CI bounce. `reopen_on_red` only runs for `done`. A red
    PR while a row is in `review` calls `bounce` with a reason starting `gbfleet CI red:`
    and a later green head never moves it back, so `claim_review` cannot see it. This
    runs on the same attestation write, from the receipts that arrived on it.

    Not a library rule. The fleet already accepted these rows for review and sent them
    back only because the suite was red. A toggle would let that decision strand them.

    A passing `suite_green` at a commit of at least 7 characters is the event, whether
    it is a rerun of the red commit or a newer one on the branch. A failing
    `suite_green` at that same commit in this write is not a pass. `done`, `review`,
    and `in_progress` are left alone. A human bounce — any reason that does not start
    with the prefix — stays `next`.

    The current item returns when the attestation names no branch, or names this item's
    branch. An item with no branch of its own still returns: the receipt was posted on
    it. When the attestation names a branch, every other `next` item in the project on
    that branch with the same prefix and an empty blocker returns in this session, and
    the passing receipt is copied onto a sibling that does not already have one at that
    commit. CI's `Attests:` line posts the receipt onto one item; the siblings still
    need it for a later sign-off. An empty attestation branch does not sweep.

    Mutates without committing. Returns every row it moved to `review`.
    """
    passing = _passing_suite(arrived)
    if passing is None:
        return []
    commit = str(passing.get("commit") or "").strip()
    if _suite_failed_at(arrived, commit):
        return []
    att_branch = str(passing.get("branch") or "").strip()
    item_branch = str(item.branch or "").strip()
    moved: list[Item] = []
    if ((not att_branch or not item_branch or item_branch == att_branch)
            and _ci_red_returnable(item)):
        _apply_ci_green_return(item, passing, copy_receipt=False)
        moved.append(item)
    if not att_branch:
        return moved
    siblings = db.scalars(select(Item).where(
        Item.project_id == item.project_id,
        Item.branch == att_branch,
        Item.status == "next",
        Item.id != item.id,
    )).all()
    for sibling in siblings:
        if not _ci_red_returnable(sibling):
            continue
        _apply_ci_green_return(sibling, passing, copy_receipt=True)
        moved.append(sibling)
    return moved


def held_for_ci(item: Item) -> str | None:
    """The head a waiting pass or NOT YET hold parks this row on, or None (GRPH-2025).

    Only the `not_yet_unchanged` hold: a `blocker` is a person's, and CI does not answer it.
    Read BEFORE a write's receipts are appended — a receipt naming a commit the ledger had not
    seen is a new revision, and would read as "not held" after it lands.
    """
    if wait := review_wait(item):
        return wait["head"]
    if str(item.blocker or "").strip() or review_needs_person(item) is None:
        return None
    return review_head(item)[0]


def _red_at(arrived: list, head: str) -> tuple[dict, list[str]] | None:
    """The first arrived attestation that FAILS `suite_green` at `head` (its commit or range),
    with the failure details CI wrote on the failing predicate."""
    for a in items_svc.attestation_receipts(arrived):
        if _suite_green_flag(a) is not False:
            continue
        covered = [str(a.get("commit") or "")] + list(a.get("range") or [])
        if not any(items_svc.same_commit(c, head) for c in covered):
            continue
        why = [str(q.get("detail")) for q in a.get("predicates") or []
               if isinstance(q, dict) and q.get("name") == items_svc.CI_PREDICATE
               and q.get("passed") is False and q.get("detail")]
        return a, why
    return None


#: What `scripts/attest_ci.py` writes in a failed receipt when it names the failing tests, says
#: why it could not, or says a job was killed and so has none (GRPH-3088).
CI_RED_CAUSE_MARKS = ("first failing tests: ", "no failing test named: ", "timed out: ")


def _red_cause(why: list[str]) -> str:
    """The failure details CI wrote, plus a plain statement when they name no failing test and
    give no reason. A job name alone reads as complete and is not (GRPH-3088)."""
    if not why:
        return "CI named no failing job and no failing test, and did not say why"
    text = "; ".join(why)
    if any(mark in text for mark in CI_RED_CAUSE_MARKS):
        return text
    return f"{text}; CI's receipt names no failing test and does not say why"


def _only_killed(why: list[str]) -> bool:
    """True when the failed receipt names killed jobs and no failing test (GRPH-3211).

    A job killed by its timeout has no test to fix; the drain reruns it once (GRPH-3209), so
    the server leaves the held head for that rerun, and the drain bounces it if it is red again.
    The fleet reads the same words (`watcher._killed_only`): change both. A receipt that also names a failing test,
    or says a red job had none named, is a real failure."""
    text = "; ".join(why)
    return "timed out: " in text and not any(
        mark in text for mark in ("first failing tests: ", "no failing test named: "))


def bounce_on_red_hold(db: Session, item: Item, arrived: list, *, held_head: str | None,
                       lease_seconds: int = DEFAULT_LEASE_SECONDS) -> bool:
    """Bounce a row parked `not_yet_unchanged` when CI answers red on the held head (GRPH-2025).

    `review_needs_person` releases the hold on a PASSED `suite_green` (GRPH-1959). A failed
    one is just as decided: the reviewers waited on CI and CI said no. Leaving the row in
    `review` read as "still waiting on a person", so the drain exited `review-needs-person`
    and nothing sent the work back (GRPH-2016 on P105, until a planner read the CI log).

    The reason starts with `CI_RED_BOUNCE_PREFIX`, the same as the fleet's own red-CI bounce,
    so a later green rerun of that head returns the row through `return_on_green`. No review
    verdict is recorded — CI is not a reviewer — but the attempt's outcome is `bounced`.
    Mutates without committing. Returns whether it bounced.
    """
    if not held_head or held_head == "none" or item.status != "review":
        return False
    if str(item.blocker or "").strip():
        return False
    # GRPH-2827. Only the newest push the supervisor recorded can be the head reviewers wait
    # on. A late red run on a superseded push is not CI's answer to that hold.
    pushed = items_svc.newest_pushed_head(item)
    if pushed and not items_svc.same_commit(held_head, pushed):
        return False
    saved, _ = _last_review_wait(item)
    if saved.get("head") == held_head:
        arrived = [a for a in items_svc.attestation_receipts(arrived)
                   if a.get("commit") == held_head and (
                       not a.get("branch") or a["branch"] == saved["branch"])]
    red = _red_at(arrived, held_head)
    if red is None:
        return False
    att, why = red
    if _only_killed(why):
        return False
    run = str(att.get("run_ref") or "") or "no run url recorded"
    jobs = _red_cause(why)
    hold = WITHHELD_REVIEW_WAIT if saved.get("head") == held_head else WITHHELD_NOT_YET
    reason = (f"{CI_RED_BOUNCE_PREFIX} {items_svc.CI_PREDICATE} failed at {held_head[:12]}, "
              f"the head reviewers held for CI ({hold}) — failing: {jobs}; "
              f"run: {run}")
    from app.services import delegation as delegation_svc
    release_reservations(db, item_id=item.id)
    author = item.built_by
    item.status = "next"
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    item.reviewed_by = None
    item.reviewed_by_capabilities = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.review_takes = 0
    item.bounce_pinned_to = author
    item.bounce_pinned_until = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
                                if author else None)
    item.bounce_reason = reason
    item.bounce_kind = None  # not a reviewer's bounce; see `bounce` (GRPH-2369)
    item.bounced_by = _by_program()
    item.evidence = items_svc.append_evidence(item.evidence, [{
        "kind": "note", "detail": reason, "url": run if run.startswith("http") else ""}])
    from app.services.delegation import FAILURE_DELIVERY
    delegation_svc.on_outcome(db, item, "bounced", failure_class=FAILURE_DELIVERY,
                              bounce_reason=reason)
    return True


#: The library rules that guard a sign-off. A sign-off that lands got past every one of them,
#: so any hold they had on the item ends there (GRPH-1283).
SIGN_OFF_RULES = (SABOTAGE_REQUIRED_RULE, GAP_BLOCKS_RULE, DISTINCT_VENDOR_RULE,
                  HUMAN_CLAUSE_RULE)
#: What each of those rules raises when it refuses a sign-off, in the same order. `sign_off`
#: hangs the work mark its rules read on the one raised (GRPH-2370).
SIGN_OFF_RULE_REFUSALS = (SabotageRequired, GapUnlinked, ReviewerPropertyRequired,
                          HumanClauseBlocked)


def refused_work(exc: BaseException) -> dict:
    """`{"work": mark}` for a refusal's `meta` when the gate that raised `exc` marked the work
    it turned away, else `{}` (GRPH-2370). `observations.on_refusal` stores it on the refusal
    so the gate rows judge it against a pass marked on the same basis."""
    work = getattr(exc, "work", None)
    return {"work": dict(work)} if isinstance(work, dict) and work else {}


def _predicate(name: str, *, compared: bool, detail: str, waived: dict) -> dict:
    """One sign-off predicate, honest about whether its check actually ran (GRPH-1007).

    These five used to hardcode `passed: True` and put the truth in the prose. Two of them
    have a branch where the comparison never happens — no base recorded, no `built_by` — and
    the prose said so while the flag said otherwise. Nothing that gates reads prose: the
    completion gate asks `all(q["passed"])` and the receipt summary prints "all passed", so an
    item reached `done` carrying "5 predicate(s), all passed" with two of the five unperformed.

    So an uncompared predicate now reports `passed: False` and carries `compared: False`. That
    blocks completion, which is the point — but a hand-built item legitimately has no recorded
    base, and a first item legitimately has no author, so a reviewer may record a `waived`
    reason to admit it anyway. The waiver does not make the predicate pass; it records who
    accepted its absence and why, and it is honoured ONLY where the check could not run.
    """
    out = {"name": name, "passed": bool(compared), "compared": bool(compared), "detail": detail}
    if not compared and waived.get(name):
        out["waived"] = waived[name]
    return out


_RUN_URL = re.compile(r"^https://", re.IGNORECASE)


def _external_ci_receipt(db, item, agent_id: str, commit: str | None, cited) -> dict:
    """The attestation a reviewer's `external_ci` citation becomes, or ExternalCIRefused.

    `cited` is {repo, commit, run_url, conclusion}. Every field is checked against what the
    server already knows: the repo against the item's `repo:` tag (and NOT this project's
    own repo), the commit against the one this sign_off attests, the run URL against the
    repo, and the conclusion must be `success` — a red run is a bounce, not a citation.
    """
    if isinstance(cited, str):
        try:
            cited = json.loads(cited)
        except ValueError:
            cited = None
    if not isinstance(cited, dict):
        raise ExternalCIRefused(
            "external_ci must be an object {repo, commit, run_url, conclusion}")
    repo = items_svc.external_repo(db, item)
    if repo is None:
        declared = items_svc.declared_repo(item)
        raise ExternalCIRefused(
            f"{item.key} cannot be signed off on external CI: "
            + (f"the repo it declares ({declared}) is this project's own, and its CI reports "
               "suite_green here — wait for that" if declared else
               "it declares no other repo. An item whose work lives in another repository "
               "carries a `repo:<owner/name>` tag; an in-repo item needs this repo's "
               "suite_green"))
    from app.services.projects import normalize_repo_url
    raw_repo = str(cited.get("repo") or "").strip()
    if raw_repo.count("/") == 1 and ":" not in raw_repo:
        raw_repo = f"github.com/{raw_repo}"
    try:
        named = normalize_repo_url(raw_repo)
    except ValueError:
        named = None
    if named != repo:
        raise ExternalCIRefused(
            f"external_ci.repo {cited.get('repo')!r} is not the repo {item.key} declares "
            f"({repo})")
    sha = str(cited.get("commit") or "").strip()
    if not commit or not items_svc._COMMIT.match(sha) or not items_svc.same_commit(sha, commit):
        raise ExternalCIRefused(
            f"external_ci.commit {sha!r} must be the commit this sign_off attests "
            f"({commit or 'none passed — pass commit=<head>'}), at least 7 hex characters")
    run_url = str(cited.get("run_url") or "").strip()
    host, owner_name = repo.split("/", 1)
    if (not _RUN_URL.match(run_url) or any(ch.isspace() for ch in run_url)
            or f"{host}/{owner_name}/".lower() not in run_url.lower() + "/"):
        raise ExternalCIRefused(
            f"external_ci.run_url {run_url!r} must be an https URL of a run in {repo}")
    conclusion = str(cited.get("conclusion") or "").strip().lower()
    if conclusion != "success":
        raise ExternalCIRefused(
            f"external_ci.conclusion is {conclusion or 'missing'!r}, not 'success': the "
            f"external CI did not pass at {sha[:12]}. That is a bounce, not a citation")
    return {
        "kind": "attestation",
        "adapter": items_svc.EXTERNAL_CI_ADAPTER,
        "commit": commit,
        "run_ref": run_url,
        "predicates": [{
            "name": items_svc.EXTERNAL_CI_PREDICATE,
            "passed": True,
            "detail": (f"{repo} CI run {run_url} concluded success at {sha[:12]}; cited by "
                       f"reviewer {agent_id}. Not this repo's suite_green: {repo}'s CI does "
                       "not report to Graphban"),
        }],
    }


#: The sign-off predicate that says what a review of a rebased head covered (GRPH-2843).
RECHECK_PREDICATE = "recheck_scope"


def _signed_off_at(item: Item, commit: str | None) -> bool:
    """Whether a `fleet.sign_off` attestation on this item names `commit`."""
    return bool(commit) and any(
        a.get("adapter") == items_svc.SIGN_OFF_ADAPTER
        and items_svc.same_commit(str(a.get("commit") or ""), commit)
        for a in items_svc.attestation_receipts(item.evidence))


def recheck_brief(item: Item) -> dict | None:
    """What a reviewer is told about the hunks a conflicted rebase changed, or None.

    P143 "Re-review of conflicted hunks". The drain's `recheck` receipt is the contract:
    the head it was computed on and `{path, start_line, end_line}` for each hunk the
    resolution changed. This carries the same list, the receipt's own text (which holds the
    resolution diff) and one sentence on what to do with them.

    `recheck_only` is decided here, from this item's own record: it is true only when a
    sign-off attestation names the head the rebase started from. The receipt cannot grant
    it. With no such sign-off the head was never reviewed, and the hunks are where to look
    first in a full review, not all of it. Nothing here changes what `sign_off` requires.
    """
    if item.status != "review":
        return None
    entry = items_svc.open_recheck(item.evidence)
    if entry is None:
        return None
    commit = str(entry.get("commit") or "")
    was = str(entry.get("from_commit") or "")
    hunks = [dict(h) for h in entry.get("hunks") or []]
    labels = [items_svc.hunk_label(h) for h in hunks]
    recheck_only = _signed_off_at(item, was)
    listed = ", ".join(labels) if labels else "none: the head is exactly what git replays"
    if recheck_only:
        text = (
            f"Recheck, not a full review: a sign-off attests {was[:12]}, and a conflicted "
            f"rebase moved the branch to {commit[:12]}. Recheck the {len(labels)} hunk(s) the "
            f"resolution changed, read against {commit[:12]} and not a later head: {listed}. "
            "Name each hunk you rechecked as `path:start-end` in your sign_off evidence. A "
            f"sign-off that does not name them all is recorded as a full review of "
            f"{commit[:12]}. What sign_off requires is unchanged: your own receipt for each "
            f"acceptance clause, and suite_green on {commit[:12]}.")
    else:
        text = (
            f"Full review: a conflicted rebase moved the branch to {commit[:12]}, and no "
            f"sign-off attests the head it started from"
            + (f" ({was[:12]})" if was else "")
            + f". The resolution changed {len(labels)} hunk(s), read against {commit[:12]}: "
            f"{listed}. Read them first; the rest of the item has not been reviewed either.")
    return {"commit": commit, "from_commit": was, "recheck_only": recheck_only,
            "hunks": hunks, "detail": str(entry.get("detail") or ""), "text": text}


def _recheck_predicate(item: Item, commit: str, review_evidence: list) -> dict | None:
    """The `recheck_scope` predicate of a sign-off at `commit`, or None with no open recheck.

    Reports, never refuses: the review must not stall on the list (owner decision,
    2026-12-23). A sign-off that names every hunk of the entry for this commit, on an item
    whose pre-rebase head was signed off, is a recheck of those hunks. Anything else is a
    full review of the head, and the predicate says which hunks went unnamed. A hunk is
    named when this sign-off's own evidence carries its `path:start-end`.
    """
    entry = items_svc.open_recheck(item.evidence)
    if entry is None:
        return None
    at = str(entry.get("commit") or "")
    was = str(entry.get("from_commit") or "")
    labels = [items_svc.hunk_label(h) for h in entry.get("hunks") or []]
    said = "\n".join(str(e.get("detail") or "") for e in review_evidence
                     if isinstance(e, dict))
    unnamed = [label for label in labels
               if not re.search(r"(?<![\w./-])" + re.escape(label) + r"(?!\d)", said)]
    if not items_svc.same_commit(at, commit):
        detail = (f"full review of {commit[:12]}: the recheck entry is for {at[:12]}, and its "
                  "line ranges are read against that commit only")
    elif not _signed_off_at(item, was):
        detail = (f"full review of {commit[:12]}: no sign-off attests the pre-rebase head"
                  + (f" {was[:12]}" if was else "")
                  + f", so the {len(labels)} recheck hunk(s) are part of it, not all of it")
    elif unnamed:
        detail = (f"full review of {commit[:12]}: this sign-off did not name "
                  f"{len(unnamed)} of {len(labels)} recheck hunk(s) ({', '.join(unnamed)})")
    else:
        detail = (f"recheck of {len(labels)} hunk(s) at {commit[:12]} after a conflicted "
                  f"rebase from {was[:12]}: "
                  + (", ".join(labels) if labels else "none differed from what git replays")
                  + f". The sign-off at {was[:12]} covers the rest")
    return {"name": RECHECK_PREDICATE, "passed": True, "detail": detail}


#: GRPH-3052: the refusals of `_no_ci_gate`, the same values as `rule_toggles.NO_CI_RULE` and
#: `rule_toggles.NOT_CHECKED_RULE` (module-level here so the registry ties each to its raise).
NO_CI_RULE = "review.no_ci_run_recorded"
NOT_CHECKED_RULE = "review.not_checked_settled"


def _no_ci_gate(db: Session, item: Item, agent_id: str, commit: str | None,
                raw_evidence: list | None) -> list[dict]:
    """GRPH-3052: the not-checked and no-CI gates of a sign-off. Returns the receipts to store.

    1. A point the reviewer marks not checked (`{"not_checked": "<point>", "detail": why}` in
       the sign-off's evidence) is stored on the item at once, so the mark outlives this call,
       and the sign-off is refused while any marked point has no person's settlement
       (`outside_review.settle_not_checked`). This holds with or without CI.
    2. On a project whose repository has no CI (`rule_toggles.no_ci_command`), the sign-off
       needs the reviewer's run of that command at the attested commit: a `{kind: test}`
       receipt whose detail holds the command verbatim and whose `failed` is 0. It becomes
       the reviewer's own `fleet.no_ci_run` attestation, which the cooldown accepts in place
       of `suite_green` only while the setting is on. With the setting off this returns
       nothing and `suite_green` is required exactly as before.
    """
    from app.errors import Refused
    from app.services import outside_review, rule_toggles
    marks = outside_review.not_checked_marks(raw_evidence if isinstance(raw_evidence, list)
                                             else [raw_evidence] if raw_evidence else [])
    if marks:
        if not commit or not items_svc._COMMIT.match(commit.strip()):
            raise Refused(
                409, f"{item.key} cannot be signed off: it marks a point not checked and names "
                "no commit. A mark, and the person's settlement of it, is about one head",
                rule_id=NOT_CHECKED_RULE, hint="pass commit=<the head you reviewed>")
        outside_review.mark_not_checked(item, marks, agent_id, commit.strip())
    open_points = outside_review.unsettled(item)
    if open_points:
        if marks:
            db.commit()
        raise Refused(
            409, f"{item.key} cannot be signed off: {len(open_points)} point(s) are marked not "
            "checked and no person has settled them: " + "; ".join(open_points),
            rule_id=NOT_CHECKED_RULE,
            hint=("a person settles each point at POST /api/items/<id>/settle-not-checked "
                  "{point, reason}; then sign off again. The marks are stored on the item"))
    command = rule_toggles.no_ci_command(db, item.project_id)
    if command is None:
        return []
    run = outside_review.no_ci_run(raw_evidence if isinstance(raw_evidence, list) else [],
                                   command)
    if run is None:
        raise Refused(
            409, f"{item.key} cannot be signed off: this project's repository has no CI, so no "
            f"suite_green will arrive, and this sign-off records no run of its test command "
            f"`{command}`",
            rule_id=NO_CI_RULE,
            hint=(f"run `{command}` on the head you reviewed and send it in evidence: "
                  '{"kind": "test", "detail": "' + command + ': <summary>", "passed": <n>, '
                  '"failed": 0}, with commit=<head>'))
    if run["failed"] > 0:
        raise Refused(
            409, f"{item.key} cannot be signed off: the reviewer's run of `{command}` failed "
            f"{run['failed']} test(s). That is a bounce, not a sign-off",
            rule_id=NO_CI_RULE,
            hint="bounce the item with the failing tests as the reason")
    if not commit or not items_svc._COMMIT.match(commit.strip()):
        raise Refused(
            409, f"{item.key} cannot be signed off: a run of `{command}` vouches for one commit, "
            "and this sign-off names none",
            rule_id=NO_CI_RULE, hint="pass commit=<the head you ran it on>")
    return items_svc.normalize_evidence(
        [outside_review.no_ci_receipt(command, run, commit.strip(), agent_id)])


def sign_off(db: Session, *, item_id: str, agent_id: str, evidence: list | None = None,
             api_key=None, commit: str | None = None,
             waive: dict | None = None, external_ci: dict | None = None) -> Item:
    """Take a reviewed item to `done`.

    The second of two independent gates on the invariant. `claim_review` already filters by
    authorship, so this assertion is redundant on the happy path — deliberately. A single gate
    keyed on a QUERY is one refactor away from being keyed on the caller's current role
    instead of on authorship, and the failure would be silent: work signing itself off while
    every test about roles still passed.
    """
    # GRPH-3109. Defense in depth behind the MCP dispatcher: an arbiter key is limited to one
    # question and signs nothing off, whatever route reached this service.
    _agent = db.get(Agent, agent_id)
    _key = db.get(ApiKey, _agent.api_key_id) if _agent is not None and _agent.api_key_id else None
    if _key is not None and _key.arbiter_seat_id:
        from app.errors import Refused

        raise Refused(403, "an arbiter key is limited to one question and cannot sign off",
                      rule_id="keys.arbiter_limited")
    refuse_build_only_review(db, agent_id=agent_id, api_key=_key or api_key)
    item = db.get(Item, item_id)
    if item is None:
        raise ValueError(f"item not found: {item_id}")
    items_svc.lock_review_row(db, item)
    from app.services import observations as observations_svc
    # GRPH-2370. The work as the reviewer found it, before this call writes its own receipts:
    # what the review gate row compares against the work at an earlier bounce. What the
    # reviewer adds here is evidence about the review, not a change to the work.
    work_before = observations_svc.work_mark(item)
    # BEFORE the authorship gates, because "this was never submitted" is the more fundamental
    # refusal: reporting a self-review on an item still in progress would send the caller
    # looking for a second agent when the actual answer is that the work is not finished.
    _require_in_review(item, "sign off")
    # A live claim by SOMEBODY ELSE. Without this the lease is advisory — two reviewers can
    # both work an item and the second one's verdict simply lands, which is the duplicated
    # effort `claim_review` exists to prevent. An unclaimed item stays signable, because
    # nothing requires a reviewer to claim before deciding.
    holder = review_claim_holder(item)
    if holder is not None and holder != agent_id:
        raise NotInReview(
            f"{item.key} is being reviewed by {holder}; wait for their verdict or take other "
            "work with claim_review")
    # Danger mode is checked ONCE, here, and its answer is reused by the second gate below.
    # Asking twice would mean two chances to answer differently — and this is exactly the kind
    # of gate where a later refactor makes one of them read a weaker condition.
    # Asked ONCE and reused by both gates below. Two calls would be two chances to answer
    # differently, and this is exactly the kind of gate where a later refactor makes one of
    # them read the weaker condition.
    # Asked of `built_by` AND of every co-requester of an outside review (GRPH-3049): two
    # agents may ask for one pull request's review, and each of them is its author here.
    indep = _independent_of_author(db, item, agent_id, api_key=api_key)
    own = is_author(item, agent_id)
    # For the refusals' wording only — no second question is asked. One author on an ordinary
    # item, so those read as before.
    authors = item_authors(item)
    whom = (authors[0] if len(authors) == 1 else "one of " + ", ".join(authors)) \
        if authors else str(item.built_by)
    did = "built" if len(authors) < 2 else "built or asked for the review of"
    if delegated_by(db, item, agent_id):
        # PRD-36 D19: the delegator chose the item, wrote the brief and picked the tier. That
        # is co-authorship of the plan, and review exists to be a second opinion. Refused on
        # the delegation record, never on parentage; a bounce is still allowed.
        raise SelfReview(
            f"{agent_id} delegated {item.key} to {item.built_by} and cannot sign it off; "
            "another agent has to review a delegated item")
    danger = (own or not indep) and \
        self_review_allowed(db, item=item, agent_id=agent_id)
    if own and not danger:
        mine = "built" if item.built_by == agent_id else "asked for the review of"
        raise SelfReview(
            f"{agent_id} {mine} {item.key} and cannot sign it off; "
            "another agent has to take it"
            + ("" if could_review(db, item=item, exclude_agent_id=agent_id)
               else " — no other agent here can review it either, so this item needs a second "
                    "agent, or the project owner has to turn on self-review")
        )
    # The SECOND gate checks independence too, not just identity. `claim_review` already
    # filters on it, so this is redundant on the happy path — same reasoning as the identity
    # check above: a single gate keyed on a query is one refactor away from being keyed on
    # something weaker, and the failure would be silent.
    if not indep and not danger:
        me = db.get(Agent, agent_id)
        reviewer_key = (me.api_key_id if me is not None
                        else getattr(api_key, "id", None))
        # Part 4: a key-rule refusal names the rule and how to get a review key.
        # Seats and declarations no longer make a reviewer independent at enforce,
        # so those remedies stay on the advise path only.
        if key_rule_blocks(db, reviewer_key, item):
            raise SelfReview(REVIEW_KEY_REFUSAL)
        if (review_key_rule(db, item.project_id) == REVIEW_KEY_ENFORCE
                and author_key_unknown(db, item) is not None):
            raise SelfReview(AUTHOR_KEY_NOT_RECORDED)
        if is_credential(agent_id):
            # The unidentified caller. Named separately because the fix is different: there is
            # no instance to distinguish and no seat to redeem — the caller has to say who it
            # is, or somebody on another credential has to take it.
            raise SelfReview(
                f"this call is not identified as an agent, and {whom} — which {did} "
                f"{item.key} — runs on this same credential, so signing it off here would be "
                "self-review by an anonymous caller. Pass agent_id (the value register_agent "
                "returned), or let an agent on a different credential review it"
            )
        raise SelfReview(
            f"{agent_id} is not independent of {whom} — same call tree, or one "
            f"credential and one session — so signing off {item.key} would be self-review "
            "with extra steps. Redeem your own enrolment seat at register_agent, or declare "
            "a distinct capabilities.instance, or use a per-role credential"
        )
    # GRPH-3476. At enforce, a stored verdict of `differs` at the reviewed commit holds the
    # sign-off until the owner or an admin accepts the risk. Advise and off refuse nothing.
    from app.services import spec_reviews as _spec_reviews
    _spec_holds = _spec_reviews.signoff_holds(db, project_id=item.project_id, commit=commit)
    if _spec_holds:
        from app.errors import Refused

        raise Refused(409, f"{item.key} is held at enforce: " + "; ".join(_spec_holds),
                      rule_id="spec_review.signoff_held",
                      hint="the project's owner or an admin accepts the risk with a reason "
                           "and an end date, or the code or the spec is corrected")
    # GRPH-3051. An outside review whose pull request moved on during the review: the verdict
    # is saved on the item, nothing is posted, and the item waits for a review of the new head.
    from app.services import pr_verdict
    if pr_verdict.hold_if_stale(db, item, kind=pr_verdict.APPROVE, agent_id=agent_id,
                                commit=commit, evidence=evidence):
        return item
    # The adversarial gate (PRD-17 D9). Reviewer and adversary are different jobs and must not
    # become one habit: a reviewer CONVERGES — the queue is three deep and an agent that blocks
    # everything is a bad reviewer — while an adversary DIVERGES, where finding nothing is
    # failure. Merge them and the convergent incentive wins under queue pressure.
    #
    # So this is a PRECONDITION, not a practice. The reviewer satisfies it however it likes —
    # subagents with opposing lenses, or its own passes — and Graphban checks only that a
    # receipt exists. Convert a hoped-for behaviour into something the server checks.
    #
    # Counted across the item's WHOLE evidence set: the author's own sabotage receipts are
    # adversarial evidence, and making the reviewer re-run what is already recorded would be
    # tax rather than rigour.
    saved, _ = _last_review_wait(item)
    wait = review_wait(item)
    if saved:
        # Even a direct, unclaimed retry must re-check identity and the current revision.
        # A changed head/base/text or a later objection demands a fresh review.
        me = db.get(Agent, agent_id)
        current = _review_revision(item)
        if not commit or commit != current["head"]:
            raise AttestedAnUnknownCommit(f"{item.key} needs the current head {current['head']}")
        if (danger or not _can_resume(db, item, me) or review_needs_person(item)
                or not wait and (holder != agent_id or not evidence)):
            raise NotInReview(f"{item.key} needs a fresh independent review of its current revision")
        if wait:
            if why := _wait_withholding(db, item, agent_id, me, wait):
                raise NotInReview(why)
            if wait["reviewer"] == agent_id:
                evidence = items_svc.append_evidence(wait["evidence"], evidence or [])
            elif holder != agent_id or not evidence:
                raise NotInReview(f"{item.key} needs the replacement reviewer's own evidence")
    fresh = items_svc.normalize_evidence(evidence or [])
    reviewer_receipts = fresh
    # One appender for the whole codebase (GRPH-494). This path already appended; routing it
    # through the shared helper is what makes "the record only grows" a property of the field
    # rather than a habit each writer has to remember.
    merged = items_svc.append_evidence(item.evidence, evidence or [])
    # GRPH-2370. The work as this sign-off's RULES read it: the stored record plus the receipts
    # this call brings (a sabotage the rule asked for is a change to what it refused). The
    # review pass keeps `work_before`: the reviewer's receipts are not a change to the work.
    # ONE mark for both outcomes of this call: a rule that refuses it carries this mark out on
    # its exception (below), and a pass stores it on the holds it closes. Marking the refusal
    # from the stored record instead made every refusal read as a catch, because the passing
    # call's own receipts were then the difference.
    rule_work = observations_svc.work_mark(item, evidence=merged)
    if needs_adversarial_evidence(item) and not items_svc.has_effective_sabotage(merged):
        vacuous = items_svc.vacuous_sabotages(merged)
        raise MissingAdversarialEvidence(
            f"{item.key} is effort {item.effort} and needs adversarial evidence: a `sabotage` "
            "receipt naming the claim, the mutation, and how many tests_failed, "
            "or a probe attestation with `sabotage_observed` passed"
            + (f" — {len(vacuous)} recorded sabotage(s) broke NOTHING, which means the test "
               "cannot fail rather than that the claim is guarded" if vacuous else "")
        )
    try:
        require_reviewer_sabotage(db, item, fresh)
        require_gap_followups(db, item, merged)
        require_reviewer_property(db, item, agent_id)
        require_no_human_clause(db, item, agent_id)
    except SIGN_OFF_RULE_REFUSALS as e:
        e.work = rule_work  # the boundary puts it in the refusal's meta (`refused_work`)
        raise
    # THE ACCEPTANCE COVERAGE GATE (GRPH-884). Each acceptance clause in the item's `## Tests`
    # section must have a named test in the evidence. A sabotage receipt does NOT substitute —
    # that is the defect this closes: sabotage can only mutate code some test already reaches,
    # so a clause with no test is invisible to it. Items without a `## Tests` section are
    # unaffected — the gate does not fire on descriptions that predate the convention.
    #
    # UNREADABLE IS NOT ABSENT (GRPH-893). Acceptance the parser cannot structure refuses
    # rather than passing. Before this, SA-476 and SA-498 — both with acceptance text in the
    # description — signed off with `acceptance_coverage: passed` and "not checked", so the
    # receipt vouched for a check that had read nothing.
    clauses, unreadable = parse_acceptance(item.description or "")
    # A line item or blocking fix is filed WITH clauses and touchpoints (GRPH-1683). A
    # historical fix with neither a line nor a PRD keeps today's pass on no clauses.
    if items_svc.is_filed_fix(db, item) and (not clauses or not item.touchpoints):
        gone = ("acceptance clauses" if not clauses else "touchpoints")
        raise FiledFixShape(
            f"{item.key} is a filed fix and has no {gone} left: a line item or blocking fix "
            "signs off only against `## Acceptance` clauses and declared touchpoints")
    if unreadable:
        raise UnreadableAcceptance(
            f"{item.key} states acceptance the gate cannot read: " + "; ".join(unreadable)
            + " — restate each clause as a list item under `## Acceptance` (or `## Tests`) "
              "so each one can be matched to a named test"
        )
    # BEFORE coverage (GRPH-1055). A child who cannot run `gh` can still quote the clause,
    # and coverage would then pass. The refusal has to land on the capability, which is the
    # thing they do not have, rather than inviting a receipt that pretends they checked it.
    reviewer_agent = db.get(Agent, agent_id)
    missing = missing_clause_capabilities(
        reviewer_agent.capabilities if reviewer_agent is not None else None,
        item.description or "")
    if missing:
        named = ", ".join(f"`{n}`" for n in sorted(missing))
        raise ClauseCapability(
            f"{item.key} needs a reviewer with {named}: an acceptance clause declared it, "
            "and this agent did not. Declare it as capabilities.tools or capabilities.allows; "
            "a `human-only` clause needs capabilities.human. A fleet child is refused `gh` by "
            "the worktree shim, so quoting the clause is not checking it — leave the item for "
            "a reviewer who has the tool, and do not bounce it."
        )
    covered, uncovered, contradicted = acceptance_covered(clauses, merged)
    # THE REVIEWER'S OWN RECEIPTS (GRPH-945). Counted over the merged set alone, the builder's
    # `kind:test` lines stood in for review: a reviewer could sign off without naming a single
    # clause itself, and on SA-P21 cheap-tier cross-review passed five items that failed their
    # acceptance that way. Reviewer-authored means THIS call's evidence — stored receipts carry
    # no author, and one that cannot be attributed must not read as the reviewer's.
    _, reviewer_uncovered, _ = acceptance_covered(clauses, fresh)
    builder_only = [c for c in reviewer_uncovered if c not in uncovered and c not in contradicted]
    has_visual = any(e.get("kind") in ("screenshot", "url") for e in fresh)
    unseen = [c for c in clauses if needs_reviewer_visual(c) and not has_visual]
    if not covered or builder_only or unseen:
        problems = []
        if contradicted:
            problems.append(
                f"{len(contradicted)} acceptance clause(s) the evidence says were not done: "
                + "; ".join(
                    f'"{c}" — evidence reads "{line}", and the word read as its verdict is '
                    f'"{denial_in(c, line)}"'
                    for c, line in contradicted.items())
                + ". " + DENIAL_RULE)
        # GRPH-1020: a clause a receipt named NOT verbatim is a different state from one
        # nothing names, and saying "no named test" for it sends the reviewer to write a
        # test that exists. The near-miss is reported apart, with what differs.
        near = describe_near_misses(uncovered, merged)
        own_near = describe_near_misses(builder_only, fresh)
        absent = [c for c in uncovered if c not in near]
        if absent:
            problems.append(
                f"{len(absent)} acceptance clause(s) with no named test: "
                + "; ".join(f'"{c}"' for c in absent))
        if near or own_near:
            both = {**near, **own_near}
            problems.append(
                f"{len(both)} acceptance clause(s) named only approximately — coverage needs "
                "the clause text verbatim (case-insensitive), and a near-match is "
                f"{NEAR_MATCH_RULE}. Copy each clause exactly: " + "; ".join(both.values()))
        builder_only = [c for c in builder_only if c not in own_near]
        if builder_only:
            problems.append(
                f"{len(builder_only)} acceptance clause(s) named only by evidence the reviewer "
                "did not post — pass your own `{kind: test}` for each in this sign_off: "
                + "; ".join(f'"{c}"' for c in builder_only))
        if unseen:
            problems.append(
                f"{len(unseen)} acceptance clause(s) need a screenshot, and this sign_off "
                "carries no `{kind: screenshot}` or `{kind: url}` receipt of the reviewer's "
                "own: " + "; ".join(f'"{c}"' for c in unseen))
        raise MissingAcceptanceCoverage(
            f"{item.key} is not covered: " + " | ".join(problems)
            + " — add a `{kind: test}` evidence entry whose detail names each clause"
        )
    # THE COMMIT MUST NOT BE THE ONE THE BRANCH WAS CUT FROM (GRPH-970).
    #
    # Every predicate below reports `passed: True`, because the raises above are the gate and
    # the attestation records what they enforced. None of them looked at WHICH revision was
    # being vouched for, so a reviewer could name the base of its own branch and satisfy all
    # three: independence compares two agent ids, adversarial evidence counts receipts, and
    # coverage reads the description. Measured on the p47-ui wave: GRPH-954 went to `done` on
    # a sign_off naming `7ea90ebe`, the base its worktree was cut from, with no commit for the
    # item anywhere on any ref and three sabotage receipts describing runs that never happened.
    #
    # The base is the one fact a child cannot report honestly about itself, so it comes from
    # the supervisor that cut the tree, as a `fleet.worktree` receipt. Absence of that receipt
    # is NOT a pass: it is said so in the predicate, because an unrecorded base looking
    # identical to a checked one is how this class of defect survives.
    cut_from = items_svc.cut_from_commits(item.evidence)
    if commit and any(items_svc.same_commit(commit, base) for base in cut_from):
        raise AttestedTheBase(
            f"{item.key}: {commit[:12]} is the commit this branch was cut from, so it carries "
            "none of this item's work — a sign_off naming it vouches for the base rather than "
            "for what was built. Attest the commit your review actually read; if the branch "
            "has no commits beyond its base, there is nothing to sign off and the item belongs "
            "back with its builder via bounce."
        )

    # THE COMMIT MUST BE ONE THE LEDGER KNOWS THIS ITEM BY (GRPH-1282). GRPH-1255 went to
    # `done` on a sign_off naming `3a99b03348f8…`, which shared eight characters with the PR
    # head `3a99b0330cb6…` and existed nowhere: every predicate passed because none of them
    # asked whether the commit was real. A full SHA is compared whole; an abbreviation matches
    # by prefix, the way `same_commit` reads a supervisor's base. A CI receipt arriving WITH
    # this call counts (it needs the gate scope to post). The refusal itself is raised after
    # the cooldown check below: a head CI has not answered yet is "wait for CI", not "unknown".
    heads = known_heads(item, extra=evidence)
    unknown_head = bool(commit and heads
                        and not any(items_svc.same_commit(commit, h) for h in heads))

    # A waiver is only ever honoured on a predicate whose check COULD NOT RUN — never on one
    # that ran and failed. Waiving a real failure would launder it, which is the opposite of
    # what the override exists for (GRPH-1007).
    #
    # `dependencies_done` is the exception that acceptance names (GRPH-1292). The check DID
    # run, the dependency is still open, and the planner records why that is accepted. The
    # predicate is stored passed, with the reason, so the waiver is on the receipt rather
    # than a bypass of a failed comparison. A blank reason is not a waiver.
    waived = _waiver(waive)
    open_deps = unfinished_dependencies(db, item)
    dep_why = str(waived.get("dependencies_done") or "").strip()
    if open_deps and not dep_why:
        raise DependenciesOpen(
            f"{item.key} still depends on work that is not done: {', '.join(open_deps)}. "
            "Finish those items, or waive the check on the record with "
            'waive={"dependencies_done": "<why>"}.'
        )
    if open_deps:
        # The note is the record when this sign-off names no commit: the attestation
        # below exists only when one was passed, and a waiver that lives only there
        # would vanish on the path most sign-offs take.
        note = items_svc.normalize_evidence([{
            "kind": "note",
            "detail": (
                f"dependencies_done waived ({dep_why}). Still open: {', '.join(open_deps)}"
            ),
        }])
        fresh, merged = fresh + note, merged + note

    reviewer = declared_capabilities(db, agent_id)
    builder = declared_capabilities(db, item.built_by)
    diverse, diversity_detail = review_diversity(
        reviewer, builder, built_by=item.built_by)

    # THE FIRST ATTESTATION ADAPTER (GRPH-544). The gates above already decided this item is
    # finished; this records WHAT WAS CHECKED in a form the completion gate can read, so the
    # verdict stops being a status change somebody made and becomes proof attached to the item.
    #
    # sign_off is the adapter that needs no external service, which is what keeps the offline
    # guarantee true: a default install always has one, so completion can never become
    # unreachable for want of CI.
    #
    # `commit` is REQUIRED to attest and deliberately not defaulted. An attestation names the
    # revision it vouches for; inventing one — a sentinel, or the item's PR string — would
    # produce a receipt that looks binding and vouches for nothing, and the gate reading it
    # later could not tell the difference.
    #
    # No commit means NO RECEIPT AT ALL, and deliberately not a note explaining the absence.
    # The first version wrote one, and it fired on every sign_off in the tree — today none of
    # them pass a commit — which is the always-firing warning this repo already refuses
    # elsewhere ("a warning that always fires is noise, and noise is how the real ones get
    # ignored", test_hosted_hardening). The gap stays countable without it: an un-attested
    # completion is exactly an item where `attestation_receipts(item.evidence)` is empty, and
    # that is a query rather than a receipt on every row.
    if commit:
        attestation = items_svc.normalize_evidence([{
            "kind": "attestation",
            "adapter": items_svc.SIGN_OFF_ADAPTER,
            "commit": commit,
            "predicates": [
                _predicate(
                    "independent_review",
                    compared=bool(danger or item.built_by),
                    detail=f"signed off by {agent_id} (tier {reviewer['tier']}, vendor "
                           f"{reviewer['vendor']}, model {reviewer['model']})"
                           + (" under danger mode — no independent agent was available"
                              if danger
                              else (f"; {AUTHOR_KEY_NOT_RECORDED}"
                                    if item.built_by and author_key_unrecorded(item)
                                    else f", independent of {item.built_by}" if item.built_by
                                    # A receipt must not claim a comparison that was not made
                                    # (GRPH-848): with no author there was nobody to be
                                    # independent of, and "the author" read as if there were.
                                    else "; author unrecorded — the item reached review with no "
                                         "built_by, so independence was not compared")),
                    waived=waived),
                {"name": "adversarial_evidence",
                 "passed": True,
                 "detail": (f"effort {item.effort} needs adversarial evidence and the item "
                            "carries an effective sabotage receipt or probe attestation"
                            if needs_adversarial_evidence(item)
                            else f"effort {item.effort} is below the threshold of "
                                 f"{ADVERSARIAL_EFFORT_THRESHOLD}; not required")},
                {"name": "reviewer_diversity",
                 # Reports, never refuses. `passed` is True in both directions on purpose:
                 # same-vendor review is not worthless — the sharpest review of the p47-ui
                 # wave was a cheap child bouncing an item for tests that did not assert the
                 # copy they claimed to — and a predicate that failed on it would make this a
                 # gate nobody could satisfy without two vendors installed. What was missing
                 # was that a reader could not SEE it: the receipt named the reviewer's vendor
                 # beside the builder's bare agent id (GRPH-971).
                 "passed": True,
                 "detail": diversity_detail},
                _predicate(
                    "commit_is_not_the_base",
                    compared=bool(cut_from),
                    detail=(f"{commit[:12]} is not among the {len(cut_from)} base commit(s) "
                            "this item's branches were cut from"
                            if cut_from
                            else "no supervisor recorded a base for this item, so the attested "
                                 "commit was NOT compared against one"),
                    waived=waived),
                {"name": "commit_is_the_head",
                 # Refused above on a mismatch, so a stored receipt only ever passed. When no
                 # head is known the comparison did not run; `compared: false` would demand a
                 # waiver on every sign-off of work no CI or supervisor reports, so the detail
                 # carries that instead, and `compared` is only stamped when it ran.
                 "passed": True,
                 **({"compared": True} if heads else {}),
                 "detail": (f"{commit[:12]} matches a known head of this item (of "
                            f"{len(heads)}: {', '.join(h[:12] for h in heads[:3])})"
                            if heads
                            else "no head, CI attestation or builder commit is recorded for "
                                 "this item, so the attested commit was NOT compared against "
                                 "one")},
                {"name": "acceptance_coverage",
                 "passed": True,
                 "detail": (f"all {len(clauses)} acceptance clause(s) have a named test "
                            "from the reviewer and none whose latest evidence block denies them"
                            if clauses
                            # Only reachable when the description states NO acceptance —
                            # acceptance it cannot read refused above (GRPH-893).
                            else "description states no acceptance clauses; nothing to check")},
            ],
        }])
        # GRPH-2843. A sign-off on a head a conflicted rebase produced says what it covered:
        # the rechecked hunks, or the whole head when it does not name them. `fresh` still
        # holds only what this call brought, which is what "the reviewer named it" means.
        rechecked = _recheck_predicate(item, commit, items_svc.normalize_evidence(evidence or []))
        if rechecked is not None:
            attestation[0]["predicates"].append(rechecked)
        if open_deps:
            attestation[0]["predicates"].append({
                "name": "dependencies_done",
                "passed": True,
                "waived": dep_why,
                "detail": (
                    f"still open: {', '.join(open_deps)}; accepted on the record "
                    f"because {dep_why}"
                ),
            })
        # GRPH-3178. Stored through `append_evidence`, not concatenated: that is the one
        # door that stamps an attestation with the server's `recorded_at`, which the auditor
        # export orders against the merge. Concatenating stored this receipt, the
        # `external_ci` citation and the no-CI receipt below with no time, so the export
        # could not say whether the review came before the merge. The same door makes a
        # sign-off retried at the same commit one receipt that keeps its first time.
        fresh, merged = fresh + attestation, items_svc.append_evidence(merged, attestation)
    if external_ci:
        # GRPH-1619: the deliverable is in a repo whose CI does not report to Graphban, so the
        # reviewer cites that run. Recorded as the REVIEWER's receipt under its own adapter —
        # never as `suite_green`, which only this repo's CI may attest.
        cited = items_svc.normalize_evidence([_external_ci_receipt(db, item, agent_id, commit,
                                                                   external_ci)])
        fresh, merged = fresh + cited, items_svc.append_evidence(merged, cited)
    else:
        cited = []
    # GRPH-3052. A repository with no CI: the reviewer's recorded run of the project's named
    # test command stands where `suite_green` would, and a point marked not checked holds the
    # sign-off until a person settles it. With the setting off nothing here applies.
    no_ci = _no_ci_gate(db, item, agent_id, commit, evidence)
    if no_ci:
        fresh, merged, cited = (fresh + no_ci, items_svc.append_evidence(merged, no_ci),
                                cited + no_ci)
    # THE CALL (GRPH-567). `update_item` already refuses `done` inside the cooldown;
    # this path used to write the status directly, so a reviewer who linked a PR and
    # signed it off in the same minute — the defect the cooldown tests name — sailed
    # through. Same helper, same message.
    # The cited external run rides in with the caller's evidence: the cooldown re-reads the
    # item's stored evidence plus what this call brings, and the citation is not stored yet.
    # Keep only the reviewer's original receipts. The synthesized sign-off attestation,
    # waivers and CI predicates are never cached or copied into a later decision.
    pending = None
    if (not wait and not unknown_head and not danger and not waived and not open_deps
            and cut_from and item.built_by and commit and len(commit) == 40
            and _can_resume(db, item, reviewer_agent) and not review_needs_person(item)):
        revision = _review_revision(item)
        if revision["pr"] and commit == revision["head"] and len(revision["base"]) == 40:
            pending = {**revision, "reviewer": agent_id, "observed_head": item.head_commit,
                       "evidence": [e for e in reviewer_receipts if e.get("kind") != "attestation"]}
    carried = items_svc.refuse_if_pr_cooling_down(db, item, list(evidence or []) + cited,
                                                  commit=commit, review_wait=pending)
    if unknown_head:
        raise AttestedAnUnknownCommit(
            f"{item.key}: {commit[:12]} is not a commit this item is known by — the known "
            f"head is {heads[0][:12]}"
            + (f" (and {len(heads) - 1} other commit(s) CI or the builder recorded)"
               if len(heads) > 1 else "")
            + ". Attest the head of the branch you reviewed, exactly as `git rev-parse HEAD` "
            "prints it; a commit nobody has recorded vouches for nothing the merge will find."
        )
    if carried:
        # GRPH-1411: the gate let this through on a run attested on another item; the note
        # naming that run is stored with the verdict.
        carried = items_svc.normalize_evidence(carried)
        fresh, merged = fresh + carried, merged + carried
    # THE CALL, again (GRPH-1007). `_predicate` reports honestly and `_predicate_admits` reads
    # it, but the gate those two serve lives in `update_item` — and this function writes the
    # status directly. So the refusal has to be made HERE, next to the cooldown refusal that
    # exists for the same reason: a guarantee enforced only on a path this one does not take
    # is not enforced.
    unwaived = sorted(q["name"] for a in fresh
                      if a.get("kind") == "attestation"
                      for q in (a.get("predicates") or [])
                      if q.get("compared") is False and not str(q.get("waived") or "").strip())
    if unwaived:
        raise UncomparedPredicate(
            f"{item.key}: " + ", ".join(unwaived) + " could not be checked, so this sign-off "
            "would record a pass nobody earned. Record what is missing — a supervisor's "
            "`gbfleet: branch cut from <sha>` note gives `commit_is_not_the_base` something "
            "to compare, and `built_by` gives `independent_review` somebody to compare "
            "against — or accept the absence on the record with "
            "waive={\"" + unwaived[0] + "\": \"<why>\"}."
        )
    # GRPH-1426: a sign-off passes the same required-predicates gate as `update_item`.
    items_svc.refuse_if_predicates_missing(db, item, merged, (commit or item.head_commit or "").strip())
    release_reservations(db, item_id=item.id)
    item.reviewed_by = agent_id
    # Who reviewed it, by tier (GRPH-945). Kept whether or not a commit was attested: the
    # receipt above only exists when one was, and cheap-on-cheap review has to be visible on
    # every signed-off item, not just the attested ones.
    item.reviewed_by_capabilities = reviewer
    # The hold is spent by the verdict. Leaving it set would keep a `done` item looking like
    # something under review, which is the confusion these two columns were split to end.
    item.review_claimed_by = None
    item.review_claimed_at = None
    # A verdict is what the count counts the absence of, so a decided item carries no arrears
    # into whatever happens to it next — a bounce that comes back for review starts at zero.
    item.review_takes = 0
    item.status = "done"
    # The same completion rule as `update_item` (GRPH-1068): done work keeps no `code` links.
    # Committed with the verdict below.
    from app.services.clustering import prune_code_links
    prune_code_links(db, item)
    from app.services import delegation as delegation_svc
    from app.services import harness as harness_svc
    delegation_svc.on_outcome(db, item, "signed_off")
    harness_svc.record_review_verdict(db, item, agent_id, "signed_off")
    if danger:
        # A self-review that leaves no trace is indistinguishable from a reviewed one, and the
        # whole bargain of danger mode is that it is VISIBLE. Recorded as a receipt rather than
        # a column because `reviewed_by == built_by` already carries the fact — a second column
        # saying the same thing is one that can later disagree with it — while the receipt
        # records what a column cannot: that at this moment nobody else could have reviewed it.
        note = items_svc.normalize_evidence([{
            "kind": "note",
            "detail": f"self-reviewed by {agent_id} under danger mode — no independent agent "
                      "was available to review it",
        }])
        fresh, merged = fresh + note, merged + note
    same_key_marked = False
    if not danger and review_key_rule(db, item.project_id) == REVIEW_KEY_ADVISE:
        # GRPH-3504: at advise a review on the build's key is accepted, and marked.
        _me = db.get(Agent, agent_id)
        _rk = _me.api_key_id if _me is not None else getattr(api_key, "id", None)
        if review_key_relation(db, _rk, item) == "same":
            note = items_svc.normalize_evidence([{"kind": "note", "detail": SAME_KEY_MARK}])
            fresh, merged = fresh + note, merged + note
            same_key_marked = True
    if fresh:
        # Normalised on the way in, so a sabotage receipt is validated here exactly as it is
        # on `update_item` — one definition of what a receipt is.
        item.evidence = merged
    item.claimed_by = None
    item.claimed_at = None
    db.commit()
    db.refresh(item)
    if same_key_marked:
        from app.services import events as events_svc
        events_svc.record(db, actor_type="agent", actor_id=agent_id, surface="api",
                          action="review_same_key", target_type="item",
                          target_id=item.id, project_id=item.project_id,
                          meta={"note": SAME_KEY_MARK, "item": item.key})
    # GRPH-3575. A bug reaching `done` confirms its misses, and a later evidence-only save
    # no longer re-reads them.
    harness_svc.on_bug_updated(db, item)
    db.commit()
    # GRPH-1772. This path writes `done` itself, so `update_item`'s release does not run.
    from app.services.waits import release_when_blocking_fix_done
    release_when_blocking_fix_done(db, item)
    # GRPH-1530. Same reason: a named dependency blocker clears on this writer too.
    # GRPH-2574. The helper reads `work_on_base`: an open PR with no merge receipt
    # leaves the dependent blocked. The Merger's later receipt is what clears it.
    items_svc.release_when_named_blockers_done(db, item)
    # GRPH-3268. Same reason: this writer can finish a PRD's last item, which makes the
    # spec versions it produced live.
    from app.services import documents as documents_svc
    documents_svc.on_item_status(db, item, "review")
    # GRPH-1972. Same reason: a stall whose last open build item this was clears here too.
    from app.services.alerts import clear_settled_stall
    clear_settled_stall(db, item.prd_id)
    remember_gate_work(db, item.id, work_before)
    observations_svc.on_sign_off(db, item, fresh)
    observations_svc.on_rules_passed(db, item, SIGN_OFF_RULES, work=rule_work)
    # GRPH-3051. The approving review on the pull request, after the verdict is committed:
    # a post that fails is recorded on the item and retried, and never undoes the sign-off.
    pr_verdict.post_verdict(db, item, kind=pr_verdict.APPROVE, agent_id=agent_id,
                            commit=commit)
    return item


def remember_gate_work(db: Session, item_id: str, work: dict) -> None:
    """Hold an item's work mark for the audit row of this call (GRPH-2370). The MCP dispatcher
    writes the `sign_off` / `bounce` event after the service returns, and `gate_work` hands
    it the mark the service took; the session is the call's, so nothing outlives it."""
    db.info.setdefault("gate_work", {})[item_id] = dict(work)


def gate_work(db: Session, item_id: str) -> dict | None:
    """The work mark `remember_gate_work` held for this item in this call, taken once."""
    return (db.info.get("gate_work") or {}).pop(item_id, None)


#: The `detail` prefix of the receipt the gbfleet Merger writes when a squash lands
#: (supervisor.Merger._record). Its presence means the merge happened.
MERGE_RECEIPT_PREFIX = "merged by gbfleet"

#: The `detail` prefix of the `pr_opened` receipt (`_observation_receipt`). Its presence
#: means gbfleet proposed this item's PR, so the Merger is the one holding its merge.
PR_RECEIPT_PREFIX = "draft PR opened by gbfleet"

#: The canonical `detail` of the `url` row a planner writes when it opens an item's PR by
#: hand — "draft PR opened by planner for <branch>" (GRPH-1929). gbfleet holds a branch back
#: when it changes files outside the touchpoints. A planner then declares them and opens
#: the PR itself. The Merger watches that PR like any other, so the bounce gate must treat
#: it as a pending merge too.
PLANNER_PR_RECEIPT_PREFIX = "draft PR opened by planner"

#: Every receipt that says a merge is pending on an open PR, in the order the refusal names them.
PENDING_PR_RECEIPT_PREFIXES = (PR_RECEIPT_PREFIX, PLANNER_PR_RECEIPT_PREFIX)


def merger_holds(item: Item) -> bool:
    """Is this item's merge pending on a PR the Merger watches? (GRPH-1389, GRPH-1929)

    Yes when a `url` row names the PR and carries a pending-PR receipt: gbfleet's
    `pr_opened` receipt, or the canonical planner one. A `done` item with neither was merged
    by hand, or before the Merger existed, or in a project that does not use it, and
    nothing about it is pending.
    """
    return any(
        isinstance(e, dict) and e.get("kind") == "url"
        and str(e.get("url") or "").strip()
        and str(e.get("detail") or "").startswith(PENDING_PR_RECEIPT_PREFIXES)
        for e in item.evidence or [])


def merge_landed(item: Item) -> bool:
    """Has this item's merge been recorded? (GRPH-1389)

    Two receipts say so: the gbfleet Merger's `url` row carrying the merge commit, and an
    owner's `owner.close` attestation for work they merged by hand. Anything else is a
    `done` item whose PR has not landed. Its merge can still fail on a rebase conflict.
    """
    for e in item.evidence or []:
        if not isinstance(e, dict):
            continue
        if (e.get("kind") == "url" and str(e.get("commit") or "").strip()
                and str(e.get("detail") or "").startswith(MERGE_RECEIPT_PREFIX)):
            return True
    return any(items_svc.is_owner_close_merge(a)
               for a in items_svc.valid_attestations(item.evidence or []))


def pr_recorded(item: Item) -> bool:
    """A pull request is on the record for this item.

    The Merger's pending receipt, a PR url stored on the item, or any evidence url
    that points at a pull/merge request. The merge receipt is one of those urls;
    `work_on_base` asks `merge_landed` first, so a landed merge is not read as open.
    """
    if merger_holds(item):
        return True
    if items_svc.recorded_pr_url(item):
        return True
    return any(
        isinstance(e, dict) and items_svc.is_pr_url(str(e.get("url") or ""))
        for e in (item.evidence or [])
    )


def work_on_base(item: Item) -> bool:
    """Whether a delivered item's work is on the base, for a blocker that names it (GRPH-2574).

    `merge_landed` is the receipt: a gbfleet merge commit, or an owner close with
    `on_base`. A delivered item with no recorded pull request is on the base too —
    closed without a PR, or merged outside the drain with nothing recorded. An open
    PR with neither receipt is done in the ledger and absent from the base, so a
    drain must not cut a dependent from that base.
    """
    if not item.delivered:
        return False
    if merge_landed(item):
        return True
    return not pr_recorded(item)


def _require_bounceable(item: Item) -> None:
    """`review`, or `done` with a pending PR receipt and no merge landed (GRPH-1389, GRPH-1929).

    A signed-off item whose PR hits a rebase conflict at merge time cannot land, and CI
    cannot run on it. The Merger only watches `done` items. If bounce refused `done`, every
    conflict would leave a PR stuck with no way back to its author. A merged item is past
    any verdict, so it stays refused.
    """
    if item.status == "done":
        if merge_landed(item):
            raise NotInReview(
                f"{item.key} is done and its merge has landed, so there is nothing to bounce — "
                "file a new item for follow-up work")
        if not merger_holds(item):
            # Shipped work merged by hand carries no merge receipt either. Without a pending
            # PR receipt (gbfleet's or a planner's) nothing says a merge is pending, so a
            # bounce would reopen it.
            looked_for = " or ".join(f'"{p} for <branch>"' for p in PENDING_PR_RECEIPT_PREFIXES)
            raise NotInReview(
                f"{item.key} is done and gbfleet opened no PR for it, so no merge is pending "
                f"(no `url` row with a PR link and the detail {looked_for}) "
                "and there is nothing to bounce — file a new item for follow-up work")
        return
    _require_in_review(item, "bounce")


#: The structured head of a bounce reason that names the tier the work needs (GRPH-933).
NEEDS_TIER_PREFIX = "needs_tier="


def bounce_needs_tier(item: Item) -> str | None:
    """The tier the LAST bounce said this work needs, or None (GRPH-933).

    Read from the kept reason's head, which `bounce` writes itself and nothing else does, so
    it is a structured field in a string column rather than a guess at prose. Cleared by the
    next bounce, which rewrites the reason.
    """
    reason = item.bounce_reason or ""
    if not reason.startswith(NEEDS_TIER_PREFIX):
        return None
    tier = reason[len(NEEDS_TIER_PREFIX):].split(":", 1)[0].strip()
    return tier or None


def agent_declared_tier(db: Session, agent_id: str | None) -> str | None:
    """The tier this agent declared, or None when it declared none (GRPH-1647).

    None is the mismatch rule's `undeclared` (PRD-35 D8): a missing agent, a missing
    field, a blank, or the literal `undeclared`. It is not a tier, so it is not below
    one. Refusing it would decide an unknown, and an empty claim would do that silently.
    """
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if agent is None:
        return None
    tier = (agent.capabilities or {}).get("tier")
    if not isinstance(tier, str):
        return None
    tier = tier.strip()
    if not tier or tier == UNDECLARED:
        return None
    return tier


def tier_is_below(declared: str | None, needs: str | None) -> bool:
    """Whether `declared` is strictly below the tier a bounce named.

    No named tier, or no declared tier: not below. A spelling outside the tier order is
    not ordered either, so it is not below — the same decision `undeclared` gets.
    """
    if not needs or declared is None:
        return False
    from app.services.delegation import TIERS
    try:
        return TIERS.index(declared) < TIERS.index(needs)
    except ValueError:
        return False


def bounce(db: Session, *, item_id: str, agent_id: str, reason: str,
           lease_seconds: int = DEFAULT_LEASE_SECONDS, needs_tier: str | None = None,
           kind: str | None = None, failure_class: str | None = None) -> Item:
    """Send an item back to `next`, pinned to its AUTHOR for one lease period (D-f).

    `kind` is the reviewer's recorded reason kind (GRPH-2369): `defect` or `record`, read
    back through `rules.bounce_risk_class`. Optional; absent is stored as NULL, which the
    review gate rows leave out rather than guess. Any other value is refused.

    The author still has the worktree, the branch and the context; handing half-finished work
    to a cold agent throws away exactly what cluster assignment exists to preserve.

    **The pin lapses.** A hard author-only pin is the tempting version and it is wrong: it
    strands the item when the author never comes back, which is the common case rather than
    the exotic one — they were re-tasked, or they died.
    """
    item = db.get(Item, item_id)
    if item is None:
        raise ValueError(f"item not found: {item_id}")
    refuse_build_only_review(db, agent_id=agent_id)
    items_svc.lock_review_row(db, item)
    _require_bounceable(item)
    # A `done` item comes back because its merge failed, not because review rejected it.
    # The sign-off stands as a verdict, so no review verdict or attempt outcome is recorded.
    unmerged = item.status == "done"
    if not (reason or "").strip():
        # A bounce without a reason is a rejection the author cannot act on, and it costs
        # them a full cycle to discover that.
        raise ValueError("bounce requires a reason")
    # GRPH-933. A bounce that says the work needs another tier — a cheap builder cannot
    # produce the sabotage receipt the gate asks for — is not one the author can fix. Pinning
    # it back to them for a lease only delays the re-seat, and a plain prose reason left the
    # next cheap child to fail the same gate. The tier is written where the brief and
    # `gbfleet until` read it, so the item is re-seated at that tier rather than looping.
    if needs_tier is not None:
        from app.services.delegation import TIERS
        needs_tier = needs_tier.strip()
        if needs_tier not in TIERS:
            raise ValueError(f"needs_tier must be one of {list(TIERS)}")
    from app.services.delegation import FAILURE_CLASSES, FAILURE_WORK
    if failure_class is not None:
        if not isinstance(failure_class, str) or failure_class.strip() not in FAILURE_CLASSES:
            raise ValueError(f"failure_class must be one of {list(FAILURE_CLASSES)}")
        failure_class = failure_class.strip()
    else:
        # A reviewer bounce is a work verdict unless the caller named delivery.
        failure_class = FAILURE_WORK
    from app.services.rules import BOUNCE_KINDS
    if kind is not None:
        # Checked before anything moves: a refused kind leaves the item where it was. A blank
        # is not a kind the reviewer chose, so it is refused rather than stored as unknown.
        if not isinstance(kind, str) or kind.strip() not in BOUNCE_KINDS:
            raise ValueError(f"kind must be one of {list(BOUNCE_KINDS)}")
        kind = kind.strip()
    if not unmerged and failure_class == FAILURE_WORK:
        # GRPH-2839. Only the named pieces of a block are reworked, so a verdict on the work
        # says which. A delivery bounce (red CI, a conflict) comes from a program that cannot.
        from app.services import blocks as blocks_svc
        refusal = blocks_svc.bounce_refusal(item.description or "", reason)
        if refusal:
            raise ValueError(refusal)
    # GRPH-3051. The head of an outside review's pull request moved during the review: the
    # findings are saved on the item, nothing is posted, and it stays in review for the new head.
    from app.services import pr_verdict
    if not unmerged and pr_verdict.hold_if_stale(
            db, item, kind=pr_verdict.REQUEST_CHANGES, agent_id=agent_id, reason=reason):
        return item
    release_reservations(db, item_id=item.id)
    author = None if needs_tier else item.built_by
    item.status = "next"
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    item.reviewed_by = None
    item.reviewed_by_capabilities = None
    item.review_claimed_by = None
    item.review_claimed_at = None
    # A verdict is what the count counts the absence of, so a decided item carries no arrears
    # into whatever happens to it next — a bounce that comes back for review starts at zero.
    item.review_takes = 0
    item.bounce_pinned_to = author
    item.bounce_pinned_until = (datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
                                if author else None)
    # KEPT, not just demanded (GRPH-378). Requiring a reason and dropping it left the author
    # exactly where a reasonless bounce would — the rejection arrives, the fix does not.
    item.bounce_reason = (f"{NEEDS_TIER_PREFIX}{needs_tier}: " if needs_tier else "") + reason.strip()
    # Rewritten on every bounce, like the reason: a bounce without a kind must not inherit the
    # last one's class. Every other writer of `bounce_reason` (a red CI return, the behind and
    # undeclared holds, the green return) sets it to None for the same reason: CI and the
    # supervisor are not a reviewer, and a kind left over from an earlier review would read
    # back as their return's class.
    item.bounce_kind = kind
    # GRPH-3544. A delivery bounce and a failed merge of a `done` item come from the
    # supervisor, not from somebody who read the work.
    item.bounced_by = (_by_program(agent_id) if unmerged or failure_class != FAILURE_WORK
                       else {"kind": BOUNCED_BY_REVIEWER, "agent": agent_id})
    if items_svc.is_outside(item) and not unmerged:
        # GRPH-3050. Back to the requester, never to a builder (`_is_claimable`). The count
        # and the head that was sent back are what `ci_pull` reads: a push past that head
        # returns the item to review, until the send-backs reach the limit.
        pr = dict(item.pr or {})
        pr["bounces"] = int(pr.get("bounces") or 0) + 1
        pr["bounced_head"] = str(pr.get("head") or "")
        item.pr = pr
    if _last_review_wait(item)[0]:
        item.evidence = items_svc.append_evidence(item.evidence, [{
            "kind": "note", "detail": f"{agent_id} requested changes. A fresh review is required."
        }], review_invalidated=True)
    if not unmerged:
        # GRPH-2370: the work the reviewer turned away, for the gate rows' catch and friction.
        # A bounce writes no receipt and moves no commit, so the item as it stands is that work.
        from app.services import observations as observations_svc
        remember_gate_work(db, item.id, observations_svc.work_mark(item))
    from app.services import delegation as delegation_svc
    from app.services import harness as harness_svc
    if not unmerged:
        delegation_svc.on_outcome(db, item, "bounced", failure_class=failure_class,
                                  bounce_reason=item.bounce_reason)
        harness_svc.record_review_verdict(db, item, agent_id, "bounced")
    item.blocker = ""
    db.commit()
    db.refresh(item)
    from app.services import observations as observations_svc
    observations_svc.on_bounce(db, item)
    if unmerged:
        # GRPH-3575. A bug leaving `done` puts its misses back to unconfirmed.
        from app.services import harness as harness_svc
        harness_svc.on_bug_updated(db, item)
        db.commit()
        # GRPH-3268. A done item leaving `done` flags the live versions its PRD produced.
        from app.services import documents as documents_svc
        documents_svc.on_item_status(db, item, "done")
    if not unmerged:
        # GRPH-3051. The review requesting changes, one thread per finding naming a file and
        # line. Posted after the bounce is committed; a failed post is recorded and retried.
        pr_verdict.post_verdict(db, item, kind=pr_verdict.REQUEST_CHANGES,
                                agent_id=agent_id, reason=reason)
    return item


#: The phases a holding can be in, most specific first. `stale` and `unknown` are not
#: activities — they are the two admissions, and they exist so that "we cannot tell" can
#: never be rendered as "nothing is wrong".
PHASES = ("stale", "blocked", "review", "integrating", "verifying", "building",
          "claimed", "unknown")

#: Evidence kinds that mean the agent has RUN something, as opposed to described it.
#: `note`/`url`/`screenshot` are narration and prove no verification happened.
_VERIFYING_EVIDENCE = ("test", "sabotage")

#: Presence states in which the item's signals are frozen rather than current.
_ABSENT = ("offline", "quarantined")


def holding_phase(item: Item, state: str) -> tuple[str, str]:
    """What is this agent DOING with the item it holds? Returns `(phase, basis)`.

    DERIVED, and derived HERE, for one reason: we own `gbagent`'s loop and none of
    `claude`, `cursor-agent` or `grok`. A phase the child reports would be populated by one
    adapter and blank for the other three, and a blank column reads as an idle agent. Every
    signal below is one that any vendor already writes through the ordinary MCP surface, so
    the fleet is legible without asking a single child for anything new.

    Not computed in the supervisor either. `ALLOWED_TOOLS` is pinned to
    `{fleet_status, propose_allocation}`, so it cannot fetch an item's detail — and widening
    that allowlist to feed a DISPLAY field would hand the supervisor a worker's authority.
    The roster row carries more truth instead; the supervisor's reach does not change.

    `basis` is the point of the pair. An inference nobody can check is one they have to
    trust, so every phase says which signal produced it — including `unknown`, whose basis
    is the admission that none matched.
    """
    # FIRST, and the only rule here that is about the AGENT rather than the item.
    #
    # Phase is displayed on an agent row, so it reads as a claim about that agent. An agent
    # that died mid-item leaves an item that still says `in_progress` forever: derive from
    # the item alone and a dead worker is rendered as busy, indefinitely, which is this
    # repo's recurring defect class — the absence reads as clean. `stale` is the honest
    # answer, and it says the signals below are frozen, not that they are false.
    if state in _ABSENT:
        return "stale", f"agent {state}"
    if item.blocker:
        # The blocker text, not the status: `update_item(blocker=...)` sets the field
        # without requiring the status move, so an agent can be stuck while still
        # `in_progress`. Checking status alone would miss exactly the agent that said so.
        return "blocked", "blocker set"
    if item.status == "blocked":
        return "blocked", "status blocked"
    if item.status == "review":
        return "review", "status review"
    if item.pr:
        # A recorded PR means the push already happened, so what is outstanding is CI and a
        # reviewer — not this agent's typing. Above `verifying` because it is later in the
        # same pass: the tests that produced the receipt ran before the branch went up.
        return "integrating", "pr recorded"
    # `.get` without an isinstance check on purpose: every writer of `item.evidence` goes
    # through `append_evidence`/`normalize_evidence`, which drops non-dicts and coerces an
    # unknown kind to `note`. A defensive guard here could not fire, and this repo has a
    # habit of adding guards that can never fail and then trusting them.
    if any(e.get("kind") in _VERIFYING_EVIDENCE for e in (item.evidence or [])):
        return "verifying", "test receipt"
    if item.status == "in_progress":
        return "building", "status in_progress"
    if item.status in ("next", "backlog"):
        # Claimed — `claimed_by` is what put this item in `held` — but not yet started. A
        # real window: `claim_cluster` reserves work before the agent moves any of it.
        return "claimed", f"claimed, status {item.status}"
    return "unknown", f"no signal matched (status {item.status})"


def _holding_dict(item: Item, state: str, hold: str = "build") -> dict:
    """One roster holding: what it is, and what is being done with it.

    `hold` says WHICH claim this is — a build lease or a review claim. Both stop an item and
    they are cleared by different verbs, so a caller that cannot tell them apart cannot act
    on either (GRPH-1001). It survives `lean` for that reason.

    `id` is the RENDERED key, matching `_item_dict` and every other item the MCP surface
    emits (PRD-13). The stored id is frozen and internal; emitting it as `id` would hand an
    agent a string it cannot quote back, and would leak a retired tag into agent memory
    after a rename. `stored_id` is kept for the web UI, which addresses rows directly.
    """
    phase, basis = holding_phase(item, state)
    return {"id": item.key, "stored_id": item.id, "title": item.title, "status": item.status,
            "hold": hold, "phase": phase, "phase_basis": basis, "bounced": was_bounced(item)}


def was_bounced(item: Item) -> bool:
    """Has this item come back at least once? (GRPH-378 keeps the reason, so we can ask.)

    Deliberately NOT a rung on the ladder above. Rework and current activity are independent
    facts: folding "fix" into the phase would force an arbitrary precedence against
    `verifying`, and the bounce would vanish from the row the moment the agent ran a test.
    `building + bounced` and `verifying + bounced` are both worth telling apart, and the
    caller can cross them freely.
    """
    return bool(item.bounce_reason)


def has_orphaned_branch(agent: Agent, state: str) -> bool:
    """Did this agent leave a branch nobody can merge? (GRPH-396)

    DERIVED, because a written flag had exactly one writer — `quarantine()`, which its own
    docstring says is "only ever reached by an agent that is demonstrably alive". So it fired
    for the drifting agent and never for the dead one, which is the case it exists for: a
    crashed agent is precisely the agent that cannot clean up after itself. Found on the walk,
    where a worker killed mid-lease left `walk/step10b` behind and nothing anywhere said so.

    The definition is simply: it declared a branch, and it is not here any more. The fleet
    releases the ITEM on its own; the branch is the part only a human can resolve, which is
    why it belongs on the roster rather than in a log.
    """
    return bool(agent.branch) and state in ("offline", "quarantined")


#: Why a review hold is no longer live. `None` from `review_claim_lapse` means it IS live, or
#: that nobody ever took it — and those two are told apart by `item.review_claimed_by`, never
#: by this value, which is the whole reason the reasons are named rather than folded into a
#: boolean.
REVIEW_LAPSE_REASONS = ("offline", "quarantined", "age", "untimed")

#: Lapses that name an AGENT'S state rather than the clock. Only these are rendered as a
#: holder the queue has lost: an age lapse is the lease working as designed, not somebody's
#: process being gone.
REVIEW_LAPSE_PRESENCE = ("offline", "quarantined")


def review_claim_lapse(item: Item, *, now: datetime | None = None,
                       lease_seconds: int = DEFAULT_LEASE_SECONDS,
                       holders: dict | None = None) -> str | None:
    """Why this item's review hold is NOT live, or None while it is (GRPH-991).

    One definition, because "is this claim live" is one question: `claim_review` decides
    whether to offer the item to somebody else with it, `held_review` decides what an agent is
    holding with it, and `review_queue` decides what to render with it. Two answers is how a
    board and a queue come to contradict each other in front of an operator.

    The hold lapses on the CLOCK (GRPH-395/771) and on PRESENCE. Presence is the half PRD-48
    S5 asks for — a review claim expires when its holder stops heartbeating. Age alone left
    the gap it was written for: presence says "gone" after `presence_ttl_seconds` (150s by
    default) while the hold stayed unclaimable for the rest of a 600s lease, which on a fleet
    polling every 50s is four and a half minutes of a review queue that looks stocked and is
    not. A BUILD claim is the other way round (GRPH-2675): `requeue_offline_items` keeps it
    until `claimed_at` + the lease, because releasing on presence alone was wiping a live
    builder who had gone quiet between heartbeats. Review stays on presence.

    A holder with NO Agent row — a human, or a bare credential — is left to the clock. There is
    no presence to consult, and "I could not find the holder" is not "the holder is gone"; that
    is `_offline_holders`' rule and releasing on ignorance is how two agents end up on one item.
    """
    if not item.review_claimed_by:
        return None
    if item.review_claimed_at is None:
        # Counts as expired, which is what made the 0071 backfill free every item the old
        # no-expiry behaviour stranded rather than carrying the strand forward.
        return "untimed"
    now = now or datetime.now(timezone.utc)
    age = now - _aware(item.review_claimed_at)
    # The CEILING binds every holder, live or not: a loop that polls and never decides is
    # live by presence (any call stamps it, GRPH-932), and GRPH-771 is that loop owning an
    # item forever. It now owns it for at most the ceiling, then the item goes back.
    if age > timedelta(seconds=review_hold_ceiling_seconds(lease_seconds)):
        return "age"
    holder = _review_holder_agent(item, holders)
    if holder is not None:
        state = presence_state(holder, lease_seconds=lease_seconds, now=now)
        if state in REVIEW_LAPSE_PRESENCE:
            return state
        # GRPH-2564. A holder that is still heartbeating keeps its hold past the lease.
        # The lease alone handed a careful review of a large diff to a second reviewer at
        # 600s while the first was still reading, and the first one's sign_off was then
        # refused after it had done the whole review — three times over on one item.
        return None
    # No presence to consult (a human, a bare credential, a detached row): the lease clock.
    if age > timedelta(seconds=lease_seconds):
        return "age"
    return None


def review_hold_ceiling_seconds(lease_seconds: int = DEFAULT_LEASE_SECONDS) -> int:
    """The longest a review hold lasts, however live its holder (GRPH-2564).

    Six leases: an hour at the default. Long enough for a careful read of a large diff,
    short enough that a loop that never decides releases the item within the hour.
    DERIVED from the lease, so a fleet run on a shorter lease gets a proportionally
    shorter ceiling rather than one that silently dwarfs it.
    """
    return REVIEW_HOLD_CEILING_LEASES * lease_seconds


#: How many leases a live reviewer's hold may run (GRPH-2564). See `review_hold_ceiling_seconds`.
REVIEW_HOLD_CEILING_LEASES = 6


def review_holder_agents(db: Session, items, *, now: datetime | None = None,
                         lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Agent | None]:
    """`{review_claimed_by: its Agent row, or None when it has none}` for `items`, in one
    statement (GRPH-3206). Hand it to `review_hold_read` when reading many holds: without it
    each held review reads its holder's row twice, once for the lapse and once for the limit.

    Only the holders `review_claim_lapse` would consult are read: a hold with no claim time,
    or one past the ceiling, is settled by the clock before any row is asked for, so its
    holder is left out — an agent hours gone is not built to be told its hold has lapsed
    (GRPH-2319). A holder left out is simply absent from the answer, and
    `_review_holder_agent` reads an absent one itself."""
    now = now or datetime.now(timezone.utc)
    ceiling = timedelta(seconds=review_hold_ceiling_seconds(lease_seconds))
    ids = {h for it in items
           if (h := getattr(it, "review_claimed_by", None))
           and it.review_claimed_at is not None
           and now - _aware(it.review_claimed_at) <= ceiling}
    if not ids:
        return {}
    found = {a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(ids)))}
    return {i: found.get(i) for i in ids}


def _review_holder_agent(item: Item, holders: dict | None = None) -> Agent | None:
    """The holder's Agent row, read through the item's own session; None when it has none.
    `holders` is `review_holder_agents`' answer when the caller has read it."""
    if holders is not None and item.review_claimed_by in holders:
        return holders[item.review_claimed_by]
    db = object_session(item)
    return db.get(Agent, item.review_claimed_by) if db is not None else None


def review_hold_limit_seconds(item: Item, *,
                              lease_seconds: int = DEFAULT_LEASE_SECONDS,
                              holders: dict | None = None) -> int:
    """How old this hold may grow before the age clock ends it (GRPH-2564).

    The ceiling for a holder with presence — it keeps the hold while it heartbeats — and
    the lease for one without, which is left to the clock.
    """
    if item.review_claimed_by and _review_holder_agent(item, holders) is not None:
        return review_hold_ceiling_seconds(lease_seconds)
    return lease_seconds


def review_claim_holder(item: Item, *, now: datetime | None = None,
                        lease_seconds: int = DEFAULT_LEASE_SECONDS) -> str | None:
    """Who is reviewing this right now, or None once their claim has gone stale (GRPH-395).

    Deliberately shaped like `bounce_pin_holder` below, because it is the same fact: a hold
    that must lapse. `claim_review` used to write `reviewed_by` with no expiry and nothing ever
    cleared it, so a reviewer that died removed the item from every other reviewer's candidate
    list for good — while it sat in `review` looking like ordinary queued work.

    The REASON lives in `review_claim_lapse`; this is the half of it callers ask for most, and
    it must never grow a second definition of liveness.
    """
    if review_claim_lapse(item, now=now, lease_seconds=lease_seconds) is not None:
        return None
    return item.review_claimed_by


def review_hold_read(item: Item, *, now: datetime | None = None,
                     lease_seconds: int = DEFAULT_LEASE_SECONDS,
                     holders: dict | None = None) -> dict:
    """The review hold a reader is allowed to see (GRPH-1290).

    `holder` is `review_claim_holder`: None once the claim has lapsed, and None when
    nobody took it. `lapse` is why, present only when a claim existed and is not live.
    `lapses_in` is seconds until the age clock, and only while the hold is live — a
    contention line that says "no expiry" about a review row is how a drain waited
    out a claim that had already ended.

    One read. `review_claim_holder` and `review_claim_lapse` stay the definitions;
    this only packages them so item reads and cluster holds cannot disagree.

    A collision stand-in can sit in `review` without the claim columns. The exclusive-prefix
    pool is one (`test_review_hold_keeps_the_prefix_and_frees_the_unrelated`): `_occupy_review_globs`
    asks this read for every review member, and `review_claim_lapse` then touches
    `review_claimed_by` as a row attribute. That raised AttributeError on both engines.
    A member that does not carry the column has no claim — the same answer as a null column,
    not a live holder and not a crash.
    """
    if not hasattr(item, "review_claimed_by"):
        return {"holder": None, "lapse": None, "lapses_in": None}
    lapse = review_claim_lapse(item, now=now, lease_seconds=lease_seconds, holders=holders)
    holder = None if lapse is not None else item.review_claimed_by
    lapses_in = None
    if holder and item.review_claimed_at is not None:
        now = now or datetime.now(timezone.utc)
        elapsed = int((now - _aware(item.review_claimed_at)).total_seconds())
        lapses_in = max(0, review_hold_limit_seconds(item, lease_seconds=lease_seconds,
                                                     holders=holders) - elapsed)
    return {"holder": holder, "lapse": lapse, "lapses_in": lapses_in}


def bounce_pin_holder(item: Item, *, now: datetime | None = None) -> str | None:
    """Who this item is currently reserved for, or None once the pin has lapsed.

    The pin also lapses when its author is OFFLINE (GRPH-946). It reserves the item for the
    agent that still holds the worktree; one that has stopped heartbeating holds nothing, and
    pinning to it kept a bounced item unclaimable for the rest of a 600s lease while presence
    had said "gone" after 150. Read through the item's own session so every caller — there
    are six — gets the rule without threading a `db` through. A pin to an agent id with no
    row (a human, or a key) is left to the clock: there is no presence to consult.
    """
    if not item.bounce_pinned_to or not item.bounce_pinned_until:
        return None
    now = now or datetime.now(timezone.utc)
    until = item.bounce_pinned_until
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if until <= now:
        return None
    db = object_session(item)
    author = db.get(Agent, item.bounce_pinned_to) if db is not None else None
    if author is not None and presence_state(author, now=now) in ("offline", "quarantined"):
        return None
    return item.bounce_pinned_to



def bounce_pin_reserved_until(item: Item) -> datetime | None:
    """When a LIVE bounce pin stops reserving the item: its expiry, or the moment its author
    goes offline (`last_seen_at` + presence TTL), whichever is first (GRPH-1332).

    The same two exits `bounce_pin_holder` reads, as a time, so a caller told "wait" is told
    how long. None when the pin is not live.
    """
    if bounce_pin_holder(item) is None:
        return None
    until = item.bounce_pinned_until
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    db = object_session(item)
    author = db.get(Agent, item.bounce_pinned_to) if db is not None else None
    seen = _aware(author.last_seen_at) if author is not None else None
    if seen is not None:
        until = min(until, seen + timedelta(seconds=presence_ttl_seconds()))
    return until

# ---- D4: the divvy, and reservations over a moving partition -------------------------------

def extend_reservations(db: Session, *, agent_id: str, item_id: str,
                        now: datetime | None = None,
                        lease_seconds: int = DEFAULT_LEASE_SECONDS) -> None:
    """Recompute expiry for still-held rows using the server clock (P30 D5).

    Heartbeat of a holder already stamps `claimed_at`. Reservations used to keep the
    `expires_at` they were born with, so after `lease_seconds` the leftover items in
    that cluster were claimable again while the first worker was still editing those
    files. There is no `extend_reservation` MCP: this is the one write, and it uses
    `utcnow()` (or the caller-supplied server `now`), never a timestamp the worker sent.

    `expires_at = max(current expiry, now + lease_seconds)`. A late beat must not
    shrink a reservation that already outlives the new window. Only rows for this
    agent and this item move — releasing B must not drop A/C.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    floor = now + timedelta(seconds=lease_seconds)
    rows = db.scalars(
        select(AreaReservation).where(
            AreaReservation.agent_id == agent_id,
            AreaReservation.item_id == item_id,
        )
    ).all()
    for row in rows:
        current = row.expires_at
        if current is not None and current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        if current is None or current < floor:
            row.expires_at = floor


def sweep_offline(db: Session, agent: Agent, *, dead_keys: set[str] | None = None,
                 lease_seconds: int = DEFAULT_LEASE_SECONDS,
                 now: datetime | None = None) -> bool:
    """Whether the roster calls this agent offline, the set `requeue_offline_items` looks at.

    The same two facts the roster uses to say `offline`: a revoked credential, or presence
    lapsed. A presence lapse does not by itself clear a live item lease; the sweep keeps
    that claim until `claimed_at` plus the lease (GRPH-2675). A revoked key does release
    inside the lease. Bound seats are not a third fact (GRPH-1057). A child that registered on an
    enrolment is an Agent row, and `enrolment_id` is not read here. Filtering it out would
    leave the item `in_progress` under a process that has exited — the stuck lease this
    sweep exists to clear.

    A revoked key counts even when `last_seen_at` is fresh. End-wave does not backdate the
    stamp; the credential is what changed, and the roster already says offline for that.

    This function is only asked about a row the caller has. An id with no Agent row is not
    offline — "I could not find the holder" is not "the holder is gone", and releasing on
    that ignorance is how two agents end up on one item. Callers that cannot find the row
    must say so, not pass a stand-in.
    """
    if dead_keys is None:
        from app.models import ApiKey

        key = db.get(ApiKey, agent.api_key_id) if agent.api_key_id else None
        revoked = key is not None and bool(key.revoked)
    else:
        revoked = bool(agent.api_key_id and agent.api_key_id in dead_keys)
    if revoked:
        return True
    return presence_state(agent, lease_seconds=lease_seconds, now=now) == "offline"


def _offline_holders(db: Session, agent_ids: set[str], *, now: datetime) -> set[str]:
    """Which of these agents the roster calls `offline` (GRPH-808).

    AN AGENT THIS FUNCTION CANNOT FIND IS NOT OFFLINE. A missing row means the reservation is
    orphaned, and "I could not find the holder" is not "the holder is gone" — releasing on
    ignorance is how two agents end up editing one file. Those reservations still expire on
    their own horizon, which is the safe direction to be wrong in.
    """
    if not agent_ids:
        return set()
    rows = db.scalars(select(Agent).where(Agent.id.in_(agent_ids))).all()
    return {a.id for a in rows if presence_state(a, now=now) == "offline"}


def requeue_offline_items(db: Session, *, project_id: str | None = None,
                          lease_seconds: int = DEFAULT_LEASE_SECONDS) -> list[str]:
    """Release items held by agents the roster calls offline (GRPH-850).

    `register_agent` promises "heartbeat … or you go offline and your items requeue".
    The promise was not kept: `_is_claimable` treated a stale lease as claimable, but the
    row stayed `in_progress` / `claimed_by=<dead agent>` until a human intervened. The
    planner had no release verb, `choose_resume` skipped `in_progress` unconditionally,
    and the salvage branch sat orphaned while a fresh spawn cut from main.

    Called from `fleet_status` — the supervisor's heartbeat poll — so the release happens
    on the same cadence that already detects the offline agent. Idempotent: a second call
    finds nothing to release.

    Bound-seat deaths are this set, not a neighbour of it (GRPH-1057). `sweep_offline` does
    not read `enrolment_id`, so a child that exited on a seat it was bound to is released
    on the same tick as an unbound agent that went quiet. A correct predicate that this
    function stopped calling would still leave the row stuck: the supervisor does not call
    `sweep_offline` itself.

    GRPH-2675: presence is not death. A holder inside its live lease (`claimed_at` +
    `lease_seconds`) is spared even when the roster calls it offline — it may be a live
    builder gone quiet. Only a revoked credential releases inside the lease. Each release
    records an event naming the item, the holder and this path, and `fleet_status` returns
    the released ids so a drain can count them.
    """
    from app.models import ApiKey

    now = datetime.now(timezone.utc)
    # Only an agent that holds a lease can have anything released, so only those are loaded
    # (GRPH-1253): the sweep ran on every roster read and built all ~6,400 rows to find two.
    stmt = select(Agent).where(
        Agent.id.in_(select(Item.claimed_by).where(Item.claimed_by.isnot(None))))
    if project_id:
        stmt = stmt.where(Agent.project_id == project_id)
    agents = list(db.scalars(stmt).all())
    if not agents:
        return []

    dead_keys: set[str] = set()
    keys = {k.id: k for k in db.scalars(select(ApiKey)).all()}
    dead_keys = {kid for kid, k in keys.items() if k.revoked}

    offline_ids = {
        a.id for a in agents
        if sweep_offline(db, a, dead_keys=dead_keys, lease_seconds=lease_seconds, now=now)
    }
    if not offline_ids:
        return []

    # GRPH-2675. A revoked credential is a deliberate kill; a presence lapse is not. Only the
    # second gets the lease grace below — a revoked holder is released even inside its lease.
    revoked_ids = {a.id for a in agents if a.api_key_id and a.api_key_id in dead_keys}

    released: list[str] = []
    for it in db.scalars(select(Item).where(Item.claimed_by.in_(offline_ids))).all():
        holder = it.claimed_by
        # GRPH-2675. Presence lapses at lease//4, a quarter of the lease. A holder that
        # registered and is inside its lease — `claimed_at`, stamped at claim/registration
        # and re-stamped by every heartbeat and lease post — may be alive but quiet: a long
        # tool call, or a supervisor idle in a cycle hold that stops posting keep-alives.
        # Releasing on presence alone wiped live builders (GRPH-2671). The live lease is the
        # grace window; the sweep waits for it to lapse before clearing the claim.
        if holder not in revoked_ids:
            claimed = _aware(it.claimed_at)
            # `<=`, matching `_is_claimable`: stale is age strictly past the lease. Releasing
            # at the exact second would clear a hold the claim path still calls live.
            if claimed is not None and now - claimed <= timedelta(seconds=lease_seconds):
                continue
        # GRPH-2637. This loop only sees holders the roster calls offline. A live
        # builder waiting on CI is not here, and `_is_claimable` keeps their item.
        # An offline holder is released even while that wait is open: a dead builder
        # whose CI never reports must not pin the item past the lease.
        # GRPH-3581. An exited builder's finished push waits for CI. The note's limit is for
        # a head CI never reports: a head that passed is kept past it, for the drain to move
        # to review, also when the drain was down across the deadline.
        # A red suite, or a deadline with no verdict, ends that wait. The release carries
        # the failing job or the timeout: `fleet_status` often sweeps before the drain
        # settles the exited child, and a release with no reason hands the item back blank.
        reason = None
        if it.status == "in_progress":
            if holder not in revoked_ids and items_svc.ci_wait_open(it, now):
                continue
            reason = items_svc.ci_wait_end_reason(it, now) or None
        if items_svc.release_item(db, it.id, holder, reason=reason):
            released.append(it.id)
            _record_requeue_event(db, it, holder)
    return released


def _record_requeue_event(db: Session, item: Item, holder: str) -> None:
    """GRPH-2675: a sweep release that clears a holder's claim is an event, not silence.

    Names the item, the holder and the path, so a planner can see that a claim was cleared
    by the offline sweep — the holder may have been a live builder gone quiet — instead of
    reading ordinary `in_progress`/`next` churn. Best-effort, like every audit write.
    """
    from app.services import events as events_svc

    events_svc.record(
        db, actor_type="system", surface="fleet", action="claim_requeued_offline",
        target_type="item", target_id=item.id, project_id=item.project_id,
        meta={"item": item.key, "holder": holder, "path": "requeue_offline_items"},
    )


def _record_claim_release_events(db: Session, cleared: list[tuple[Item, str]],
                                 path: str) -> None:
    """GRPH-2685: a sweep that clears a holder's claim is an event, not silence.

    `quarantine`, `end_wave` and `retire_wave` write `claimed_by=None` directly and never
    reached the audit the presence sweep (`_record_requeue_event`) and `release_item` carry,
    so a real claim-clear left no item event to read — the silent path a wiped builder could
    not distinguish from a misread. Names the item, the holder and the path.

    `cleared` is `(item, holder)` captured BEFORE the claim was cleared. Emitted AFTER the
    sweep's own commit: `events.record` commits/rolls back its own transaction, so a
    best-effort audit must not be able to roll back the sweep's work mid-loop.
    """
    from app.services import events as events_svc

    for item, holder in cleared:
        events_svc.record(
            db, actor_type="system", surface="fleet", action="claim_released_by_sweep",
            target_type="item", target_id=item.id, project_id=item.project_id,
            meta={"item": item.key, "holder": holder, "path": path},
        )


def active_reservations(db: Session, project_id: str | None = None, *,
                        now: datetime | None = None) -> list[AreaReservation]:
    """Reservations that have not expired.

    Filtered lazily at READ time rather than swept by a job, the same way `_is_claimable`
    already handles stale leases. A sweeper would add a failure mode lazy evaluation cannot
    have: a stopped sweeper silently freezing the divvy, with every cluster looking permanently
    taken and no error anywhere to explain it.
    """
    now = now or datetime.now(timezone.utc)
    rows = db.scalars(select(AreaReservation)).all()
    # A holder the roster already calls `offline` is not holding anything (GRPH-808). The
    # server knew this and did nothing with it: presence lapses at `lease_seconds // 4` and a
    # reservation runs to `lease_seconds`, so a provably dead agent kept everyone else out of
    # its files for the remaining three quarters of the horizon — 450s each, on the default,
    # and a wave of dead children stacks them.
    #
    # `offline` is already a conservative signal and was built to be: `heartbeat_interval` is
    # a third of the TTL, so an agent misses THREE consecutive beats before it counts as gone
    # — "one slow network round trip never releases a working agent's items". This spends that
    # margin rather than adding a shorter one of its own.
    #
    # Lazily, like the expiry beside it. A sweeper would add the failure mode this function's
    # docstring already refuses: a stopped sweeper silently freezing the divvy.
    dead = _offline_holders(db, {r.agent_id for r in rows if r.agent_id}, now=now)
    out = []
    for r in rows:
        if r.agent_id in dead:
            continue
        expires = r.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires is None or expires > now:
            out.append(r)
    if project_id and out:
        # Ids only, and only the held ones (GRPH-2970): this built every item of the project.
        item_ids = set(db.scalars(select(Item.id).where(
            Item.project_id == project_id, Item.id.in_({r.item_id for r in out}))))
        out = [r for r in out if r.item_id in item_ids]
    return out


# The most reservations one presence read resolves. NOT pagination: a live viewport snapshot
# cannot be paged, because half a fleet rendered looks exactly like a whole one. Over the cap
# the payload says `truncated` and reports the true `total` — a silent cut is the
# absence-reads-as-a-clean-result failure this codebase keeps naming.
PRESENCE_CAP = 200


def held_areas(db: Session, project_id: str | None = None, *,
               now: datetime | None = None,
               lease_seconds: int = DEFAULT_LEASE_SECONDS,
               cap: int = PRESENCE_CAP) -> dict:
    """Live reservations, resolved to code nodes, the agent, and the human behind it (D4).

    Reads `active_reservations`, so the LEASE CLOCK governs the glow: nothing here needs
    sweeping, and an agent that died stops holding by the same lapse that already frees its
    items. Inherited rather than reimplemented — one owner for "what is still held".

    **Areas that resolve to no node are reported, not dropped** (`off_map`). Measured on the
    live graph, 15 of 100 item touchpoints resolve to nothing: docs, config, `.cursor/rules/*`,
    and areas that are not repo paths at all (`vercel env`). A payload that silently omitted
    them would render an idle-looking codebase while someone was editing it, and its emptiness
    would be indistinguishable from nobody working. `reason` separates `undescribed` (no node
    at all) from `stale` (a node exists but `fresh=False` — `prune` marks, never deletes).

    No classification beyond that: `AGENTS.md` is a real repo path merely undescribed while
    `vercel env` never will be one, and the server cannot tell them apart from the string.
    Guessing misfiles `web/nginx.conf` one way and `../ascme-labs/**` the other.
    """
    from app.models import ApiKey, User
    from app.services import code_graph as code_svc

    now = now or datetime.now(timezone.utc)
    rows = active_reservations(db, project_id, now=now)
    total = len(rows)
    # Ordered before the cap, so a truncated payload is a deterministic prefix rather than
    # whatever the database happened to return.
    rows = sorted(rows, key=lambda r: (r.agent_id or "", r.area or "", r.item_id or ""))
    truncated = total > cap
    rows = rows[:cap]

    # Only the holders of the rows kept above are ever looked up (GRPH-1253); loading the
    # whole table here built every agent on the instance to read a handful.
    holder_ids = {r.agent_id for r in rows if r.agent_id}
    agents = ({a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(holder_ids))).all()}
              if holder_ids else {})
    keys = {k.id: k for k in db.scalars(select(ApiKey)).all()}
    users = {u.id: u for u in db.scalars(select(User)).all()}
    nodes = code_svc.list_nodes(db, project_id) if project_id else []
    node_by_path = {n.path: n for n in nodes}

    def holder(agent) -> dict:
        # Agent -> ApiKey -> User is the whole of G4: the colour the graph tints itself with is
        # the one this person's avatar already wears everywhere else in the app. No new
        # palette, and no assignment logic to get wrong.
        key = keys.get(agent.api_key_id) if agent is not None and agent.api_key_id else None
        user = users.get(key.user_id) if key is not None and key.user_id else None
        return {
            "agent_id": agent.id if agent is not None else None,
            "agent_label": agent.label if agent is not None else "",
            "active_role": agent.active_role if agent is not None else None,
            "state": (presence_state(agent, lease_seconds=lease_seconds, now=now)
                      if agent is not None else "offline"),
            "user_id": user.id if user is not None else None,
            "user_initials": user.initials if user is not None else "",
            "user_color": user.avatar if user is not None else None,
        }

    held: list[dict] = []
    off_map: list[dict] = []
    for r in rows:
        base = {
            "area": r.area,
            "item_id": r.item_id,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
            **holder(agents.get(r.agent_id)),
        }
        matched = sorted(p for p in node_by_path if code_svc.area_matches(r.area or "", p))
        fresh_paths = [p for p in matched if node_by_path[p].fresh]
        if fresh_paths:
            held.append({**base, "node_paths": fresh_paths, "predicted": bool(r.predicted)})
        if matched and len(fresh_paths) != len(matched):
            # A held area whose map is out of date carries the same message as an unplaceable
            # one, so it is reported rather than left to glow as though current.
            off_map.append({**base, "reason": "stale"})
        elif not matched:
            off_map.append({**base, "reason": "undescribed"})

    return {
        "served_at": now.isoformat(),
        "heartbeat_interval_seconds": heartbeat_interval_seconds(lease_seconds),
        "held": held,
        "off_map": off_map,
        "truncated": truncated,
        "total": total,
    }


def _normalise_area(area: str) -> str:
    return (area or "").strip().rstrip("/").lower()


def areas_collide(a: list[str], b: list[str], *,
                  shared: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """The overlapping areas between two sets — the UNION of two rules, deliberately.

    The reservation check and the partition must never disagree about what "collides" means,
    and measured against each other they did, in **both** directions:

        backend/app/services/fleet.py  vs  backend/app/services
            partition: no    (`_match` compares parent directories, and these differ)
            prefix:    yes

        area/0                         vs  area/1
            partition: yes   (siblings sharing a parent)
            prefix:    no

    So each caught a case the other missed. Taking the union makes the reservation at least
    as strict as the partition it guards — the asymmetry that matters, because a reservation
    LAXER than the partition hands out work the partition had already judged colliding, which
    is precisely the failure the reservation exists to prevent. Being stricter only costs a
    little parallelism, and it costs it visibly, as a queued cluster with a stated reason.

    `shared` is the project's non-chaining patterns (GRPH-2610). The partition drops the same
    paths before it compares, so a reservation that still collided on a doc would be stricter
    than the cluster it guards. Pass the same list both places. Omitting it leaves every path
    in the comparison, which is what callers without a project do.
    """
    from app.services.clustering import _match
    from app.services.rules import matches_shared

    if shared:
        a = [x for x in a if not matches_shared(x, shared)]
        b = [y for y in b if not matches_shared(y, shared)]

    out = []
    for x in a:
        nx = _normalise_area(x)
        if not nx:
            continue
        for y in b:
            ny = _normalise_area(y)
            if not ny:
                continue
            prefix = nx == ny or nx.startswith(ny + "/") or ny.startswith(nx + "/")
            if prefix or _match(x, y):
                out.append(x)
                break
    return out


def colliding_pairs(a: list[str], b: list[str], *, hard: bool = False,
                    hard_areas: tuple[str, ...] | list[str] | None = None
                    ) -> list[tuple[str, str]]:
    """(mine, theirs) for each area of `a` that collides, with the first area of `b` it hits.

    The same rule as `areas_collide`, kept as pairs so a refusal can name BOTH sides
    (GRPH-1399): "reserved by GRPH-A14717" sends the operator hunting through twenty
    touchpoints; "backend/tests/* vs backend/tests/test_graphban_release.py" is the answer.
    `hard=True` keeps only the pairs that block a drain (`hard_collide`, GRPH-1389).
    """
    out = []
    for x in a:
        for y in b:
            if (hard_collide([x], [y], hard_areas) if hard else areas_collide([x], [y])):
                out.append((x, y))
                break
    return out


def describe_pairs(pairs: list[tuple[str, str]], *, cap: int = 3) -> str:
    """"theirs vs mine, …" — the holder's area first, as the refusal reads "reserved by"."""
    shown = [f"{theirs} vs {mine}" for mine, theirs in pairs[:cap]]
    more = len(pairs) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


#: Areas whose collisions git cannot see (GRPH-1389). Empty since GRPH-2607: two new
#: migrations are renumbered onto the base head at merge (GRPH-2608), so the migrations
#: directory is not exclusive during the build and two items that each add one are seated
#: together. A project that still has a single-writer path lists it on `plan.exclusive_areas`.
#: A box whose pack lacks that rule reads this tuple. Every other overlap is a SOFT lease:
#: git reports a real conflict at merge time, so drains may overlap.
HARD_AREAS: tuple[str, ...] = ()


def is_hard_area(area: str, hard_areas: tuple[str, ...] | list[str] | None = None) -> bool:
    """True when `area` is (or lies under) a hard-leased path. A trailing glob is ignored.

    `hard_areas` is the project's `plan.exclusive_areas` (GRPH-1423); None reads `HARD_AREAS`."""
    hards = HARD_AREAS if hard_areas is None else _hard_paths(hard_areas)
    n = _normalise_area(area)
    while n.endswith("*") or n.endswith("/"):
        n = n.rstrip("*").rstrip("/")
    return any(n == h or n.startswith(h + "/") or h.startswith(n + "/") or h == n
               for h in hards if n)


def _hard_paths(paths) -> tuple[str, ...]:
    """Rule globs as bare directory prefixes: `db/migrations/**` -> `db/migrations`."""
    out = []
    for p in paths:
        n = _normalise_area(p) if isinstance(p, str) else ""
        while n.endswith("*") or n.endswith("/"):
            n = n.rstrip("*").rstrip("/")
        if n:
            out.append(n)
    return tuple(out)


def project_hard_areas(db: Session, project_id: str | None) -> tuple[str, ...]:
    """The project's exclusive areas: its resolved `plan.exclusive_areas` `paths`, in place of
    `HARD_AREAS` (GRPH-1423). A box whose pack lacks the rule reads the default."""
    from app.services import custom_rules, rule_toggles
    # GRPH-1873: an ACTIVE custom `exclusive_areas` rule adds its paths; an observing one holds
    # nothing (`claim_cluster` records what it would have).
    custom = tuple(p for _, paths in custom_rules.exclusive_area_rules(db, project_id)[0]
                   for p in paths)
    if rule_toggles.EXCLUSIVE_AREAS_RULE not in rule_toggles.LIBRARY:
        return HARD_AREAS + custom
    # GRPH-1777: an observing rule holds nothing; `claim_cluster` records what it would have.
    if rule_toggles.observing_since(db, rule_toggles.EXCLUSIVE_AREAS_RULE, project_id):
        return custom
    return rule_toggles.exclusive_paths(db, project_id) + custom


def custom_hold_rules(db: Session, project_id: str | None,
                      pairs: list[tuple[str, str]]) -> list[str]:
    """Ids of ACTIVE custom `exclusive_areas` rules whose paths hold any of `pairs`."""
    from app.services import custom_rules
    out: list[str] = []
    for rid, paths in custom_rules.exclusive_area_rules(db, project_id)[0]:
        if any(hard_collide([m], [t], paths) for m, t in pairs) and rid not in out:
            out.append(rid)
    return out


def hard_collide(a: list[str], b: list[str],
                 hard_areas: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """The overlaps in `areas_collide` that must stay exclusive: those touching a hard area.

    Reservation checks use this; `areas_collide` still defines clustering, so items that
    overlap stay one cluster for one agent, while two DRAINS no longer block each other on
    files git can merge."""
    out = [x for x in areas_collide(a, b)
           if is_hard_area(x, hard_areas)
           or any(is_hard_area(y, hard_areas) and areas_collide([x], [y]) for y in b)]
    # GRPH-1742: two DIFFERENT files under one exclusive prefix never overlap, yet that is the
    # case the rule exists for (two new migrations, two alembic heads). Name the prefix.
    for prefix in shared_exclusive_prefixes(a, b, hard_areas):
        if prefix not in out:
            out.append(prefix)
    return out


def _under_prefix(area: str, prefix: str) -> bool:
    n = _normalise_area(area)
    while n.endswith("*") or n.endswith("/"):
        n = n.rstrip("*").rstrip("/")
    return bool(n) and (n == prefix or n.startswith(prefix + "/"))


def shared_exclusive_prefixes(a: list[str], b: list[str],
                              hard_areas: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """The exclusive prefixes that BOTH area sets have an area under (GRPH-1742)."""
    hards = HARD_AREAS if hard_areas is None else _hard_paths(hard_areas)
    return [h for h in hards
            if any(_under_prefix(x, h) for x in a or []) and any(_under_prefix(y, h) for y in b or [])]


def reserve_areas(db: Session, *, agent_id: str, item_id: str, areas: list[str],
                  expires_at: datetime, predicted: bool) -> None:
    """THE one place an `AreaReservation` is constructed (PRD-20 §1.3, guarded by
    `test_area_reservation_has_exactly_one_construction_site`). `claim_cluster` reserves a
    cluster's areas through it; a bound seat's registration reserves one item's areas through
    it (PRD-36 D3). Adds rows; the caller commits, in the same transaction as the claim."""
    for area in areas:
        db.add(AreaReservation(agent_id=agent_id, item_id=item_id, area=area,
                               expires_at=expires_at, predicted=predicted))


def _holds_bound_item(db: Session, agent_id: str) -> str | None:
    """Return the item key if this agent holds a bound seat's item, else None (GRPH-886).

    A bound seat is one whose enrolment carries an item_id. When the agent registered on it,
    `_claim_bound_seat` claimed that item. The agent now holds exactly one item by bound
    lineage, and `claim_cluster` must refuse to hand it more — a bound child that vacuums the
    rest of the neighborhood skip-aheads the DAG (the seat was minted for ONE item, not the
    glob). The server refuses rather than asking the model to behave.
    """
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return None
    enrolment = db.get(Enrolment, agent.enrolment_id)
    if enrolment is None or not enrolment.item_id:
        return None
    item = db.get(Item, enrolment.item_id)
    if item is None:
        return None
    if item.claimed_by == agent_id:
        return item.key
    return None


def _capped(db: Session, project_id: str | None, cluster: dict, max_items: int) -> int:
    """`max_items`, lowered to the project's ceiling for the cluster's lane (GRPH-948).

    A cluster claim is a scheduling unit, not a delivery unit: one child took four web items
    in one call, built them on one branch, and the PR carried all four. The caller chose
    `max_items` and nothing above it said no. A `mixed` cluster touches web, so the web
    ceiling binds it too.
    """
    from app.services import delegation as delegation_svc
    from app.services import fleet_profiles as profiles_svc
    from app.services import rule_toggles

    lane = delegation_svc.lane_for(
        list(cluster.get("areas") or []), rule_toggles.path_classes(db, project_id))["value"]
    lanes = [lane] + (["frontend"] if lane == "mixed" else [])
    ceilings = [c for c in (profiles_svc.cluster_ceiling(db, project_id, ln) for ln in lanes)
                if c is not None]
    return min([max_items, *ceilings])


def claim_cluster(db: Session, *, agent_id: str, project_id: str | None = None,
                  max_items: int = 3,
                  lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict:
    """Lease a whole non-colliding cluster and reserve its touch-areas.

    **Checked against IN-FLIGHT reservations, not only the static partition.**
    `collision_clusters` partitions a snapshot; as work lands, measured touchpoints union
    with declared ones (P30 D10) and the partition moves under the fleet's feet. Handing
    clusters out from a stale snapshot re-introduces exactly the collisions the divvy exists
    to prevent.

    Reservations are written in the SAME transaction as the claims that justify them, so there
    is no window in which items are claimed but their areas unreserved — a window a second
    agent would claim straight through.

    GRPH-886: refuses when the caller already holds a bound seat's item. A bound seat is
    minted for ONE item; allowing `claim_cluster` on top of it would let a cheap adapter
    vacuum the rest of the neighborhood in one transaction, skip-ahead the DAG, and defeat
    the bound-seat invariant. The server refuses rather than asking the model to behave.
    """
    from app.services import collision as collision_svc
    from app.services import projects as projects_svc

    # GRPH-1955: an archived project takes no claims, refused before any seat check.
    projects_svc.refuse_if_archived(db, project_id, "claim_cluster")

    # GRPH-988: a review-only seat may not take build work, and a cluster IS build work. Each
    # member would raise from `claim_item`; answered once, here, with the sentence instead —
    # for the reason the two bound-seat refusals below give, that a refusal surfaced out of a
    # loop is a worse answer than the same refusal given before it starts.
    if items_svc.review_only_seat(db, agent_id):
        return {"claimed": False, "items": [], "areas": [], "predicted": False,
                "held_by": [], "reason": items_svc.REVIEW_ONLY_REFUSAL,
                "scope": items_svc.seat_scope(db, agent_id)}

    # GRPH-1089. A bound_only seat whose item has left in_progress may not take build work.
    # `claim_item` raises the same sentence from inside the member loop; answered once, here,
    # the way the review-only refusal above is, so the caller gets a reason rather than an
    # exception out of the loop. While the item is still in_progress this is None and the
    # bound-seat checks below still apply. It has to be here, not only in `claim_item`:
    # `_holds_bound_item` stops matching once the lease is released, and `open_bound_item`
    # passes an item that is in review or done.
    if reason := items_svc.bound_only_refusal(db, agent_id):
        return {"claimed": False, "items": [], "areas": [], "predicted": False,
                "held_by": [], "reason": reason,
                "scope": items_svc.seat_scope(db, agent_id)}

    # GRPH-886: a bound seat already holds one item. Refuse to hand out more.
    bound_item = _holds_bound_item(db, agent_id)
    if bound_item:
        return {"claimed": False, "items": [], "areas": [], "predicted": False,
                "held_by": [], "reason": f"bound seat already holds {bound_item}: "
                f"claim_cluster is refused for agents on bound seats",
                "scope": items_svc.seat_scope(db, agent_id)}

    # GRPH-948: a bound seat whose item is released, blocked or taken is not "holding" it, so
    # the check above lets it through — and `claim_item` would then refuse each member.
    # Refused once, here, with the sentence, instead of as a 500 from inside the loop.
    open_bound = items_svc.open_bound_item(db, agent_id)
    if open_bound:
        return {"claimed": False, "items": [], "areas": [], "predicted": False,
                "held_by": [], "reason": f"this seat is bound to {open_bound}, which is not in "
                f"review or done: finish it before claiming more",
                "scope": items_svc.seat_scope(db, agent_id)}

    now = datetime.now(timezone.utc)
    taken = active_reservations(db, project_id, now=now)
    # Somebody else's areas. An agent's own reservations do not block it: a worker asking for
    # more work should not be refused because of the cluster it is already holding.
    # GRPH-1138: an `override` decision lets members of that one cluster overlap each other, so
    # a reservation held for an item in an overridden cluster does not block that cluster.
    overrides = collision_svc.override_item_sets(db, project_id)
    # GRPH-827: the seat's scope filters the POOL, before clustering, for the reason
    # `clusters_for_project` gives — a cluster is a promise that its members do not collide,
    # and dropping members afterwards hands out a promise computed over items no longer in it.
    # Scoping here rather than skipping out-of-scope members below is also what keeps
    # `claim_item`'s refusal unreachable from this path: the two agree by construction.
    scope = items_svc.seat_scope(db, agent_id)
    scope_line = items_svc.seat_line(db, agent_id)
    scope_prd = "" if scope_line else scope
    #: (mine, theirs) for the first collision of each refused cluster — the refusal names both.
    collided: list[tuple[str, str]] = []
    #: Items skipped because the caller's declared tier is below the bounce (GRPH-1647).
    tier_blocks: list[dict] = []
    hards = project_hard_areas(db, project_id)
    # GRPH-1777: the paths an OBSERVING `plan.exclusive_areas` would hold, else none.
    from app.services import custom_rules as custom_rules_mod
    from app.services import rule_toggles as rule_toggles_mod
    #: (rule id, paths) for each OBSERVING exclusive-areas rule: the library rule and, GRPH-1873,
    #: every observing custom one.
    observed: list[tuple[str, tuple[str, ...]]] = []
    if rule_toggles_mod.EXCLUSIVE_AREAS_RULE in rule_toggles_mod.LIBRARY and \
            rule_toggles_mod.observing_since(
                db, rule_toggles_mod.EXCLUSIVE_AREAS_RULE, project_id):
        observed.append((rule_toggles_mod.EXCLUSIVE_AREAS_RULE,
                         rule_toggles_mod.exclusive_paths(db, project_id)))
    observed += [(rid, tuple(paths)) for rid, paths in
                 custom_rules_mod.exclusive_area_rules(db, project_id)[1]]

    for cluster in collision_svc.clusters_for_project(db, project_id,
                                                       lease_seconds=lease_seconds,
                                                       prd_id=scope_prd or None,
                                                       line_id=scope_line or None):
        members = set(cluster.get("items") or [])
        free = set().union(*[o for o in overrides if members <= o]) if overrides else set()
        blocked = [r.area for r in taken if r.agent_id != agent_id and r.item_id not in free]
        overlap = hard_collide(cluster.get("areas") or [], blocked, hards)
        if not overlap:
            for obs_rule, obs_paths in observed:
                would = hard_collide(cluster.get("areas") or [], blocked, obs_paths)
                if not would:
                    continue
                from app.services import rule_observations
                for r in taken:
                    if r.agent_id != agent_id and r.item_id not in free and hard_collide(
                            cluster.get("areas") or [], [r.area], obs_paths):
                        rule_observations.record(
                            db, project_id, obs_rule, "would_hold",
                            item_id=(cluster.get("items") or [None])[0],
                            detail={"areas": would, "held_by": r.agent_id,
                                    "held_item": r.item_id})
                        break
        if overlap:
            if len(collided) < 3:
                collided.extend(colliding_pairs(cluster.get("areas") or [], blocked, hard=True,
                                                hard_areas=hards)[:1])
            continue
        ids = (cluster.get("items") or [])[:_capped(db, project_id, cluster, max_items)]
        claimed = []
        for i in ids:
            try:
                it = items_svc.claim_item(db, i, agent_id, lease_seconds=lease_seconds)
            except items_svc.TierBelowNeeds as e:
                # A member the caller's tier cannot take. Skipped, not fatal: the rest of
                # the cluster may still be claimable, and a raise here is a 500 out of the
                # loop. The empty reply names `needs_tier` rather than "nothing ready".
                tier_blocks.append({"id": e.item_key, "needs_tier": e.needs_tier,
                                    "declared_tier": e.declared_tier})
                continue
            if it is not None:
                claimed.append(it)
        if not claimed:
            # Lost the race, or every member was below this agent's tier. Try the next
            # cluster. A tier skip stays on `tier_blocks` so the empty reply names
            # `needs_tier` instead of "nothing ready".
            continue
        reserve_areas(db, agent_id=agent_id, item_id=claimed[0].id,
                      areas=cluster.get("areas") or [],
                      expires_at=now + timedelta(seconds=lease_seconds),
                      predicted=bool(cluster.get("predicted")))
        db.commit()
        return {"claimed": True,
                "items": [{"id": it.key, "stored_id": it.id, "title": it.title} for it in claimed],
                "areas": cluster.get("areas") or [],
                "predicted": bool(cluster.get("predicted")),
                "reason": "", "scope": scope}

    # WHO is holding what, and until when. "All ready clusters collide with in-flight work" is
    # unactionable to the one caller most likely to see it: a solo human whose previous agent
    # died holding areas, for whom the answer is "wait N seconds" or "that agent is gone".
    # Same failure as an empty `claim_next` (GRPH-379) — a refusal that cannot be told apart
    # from having nothing to do.
    held = sorted({r.agent_id for r in taken if r.agent_id != agent_id})
    soonest = min((r.expires_at for r in taken if r.agent_id != agent_id), default=None)
    # GRPH-1711: a line seat whose pool is only unready items gets NO clusters, so nothing
    # collided — saying "collide" there points the caller at a reservation that is not the
    # cause. A real collision still wins; otherwise the unready items are the answer. Gated on
    # `scope_line` because `unready_line_items` is the line pool only for a line seat.
    unready = (items_svc.unready_line_items(db, project_id)
               if scope_line and not collided else [])
    if unready:
        named = "; ".join(f"{u['id']} (missing {' and '.join(u['missing'])})" for u in unready)
        reason = (f"nothing is claimable inside {scope}: the line's open items are unready — "
                  f"{named}. Writing an `## Acceptance` clause and touchpoints on an item "
                  f"puts it in the claim pool")
    elif held:
        free_in = max(0, int((_aware(soonest) - now).total_seconds())) if soonest else None
        reason = ("all ready clusters collide with areas held by "
                  + ", ".join(held)
                  + (f" ({describe_pairs(collided)})" if collided else "")
                  + (f" under {', '.join(hold_rules)}" if (hold_rules := custom_hold_rules(
                      db, project_id, collided)) else "")
                  + (f" — the earliest frees in {free_in}s" if free_in is not None else ""))
    elif tier_blocks and not held and not collided:
        # The board is not empty. Every ready item this sweep could see asked for a tier
        # above the one this agent declared. Saying "nothing ready" would send the worker
        # home (GRPH-1647).
        shown = ", ".join(f"needs_tier={t}" for t in sorted({b["needs_tier"] for b in tier_blocks}))
        reason = (f"{shown}: this agent's declared tier is below the tier the last bounce "
                  "named, so those items were skipped")
    else:
        # Two states, and the difference decides what the caller does next: an unscoped agent
        # with nothing to claim is done, a scoped one may be done only INSIDE its wave. Saying
        # "nothing ready to claim" to both is the flattening this repo keeps paying for.
        reason = ("nothing ready to claim" if not scope else
                  f"nothing ready to claim inside {scope}, which is the scope this seat was "
                  f"minted for — the project may have other work, and this seat may not take it")
        if tier_blocks:
            shown = ", ".join(
                f"needs_tier={t}" for t in sorted({b["needs_tier"] for b in tier_blocks}))
            reason = f"{reason}; {shown}"
    out = {"claimed": False, "items": [], "areas": [], "predicted": False,
           "held_by": held, "reason": reason, "scope": scope}
    if tier_blocks:
        out["needs_tier"] = tier_blocks
    return out


def holds_reservation(db: Session, *, agent_id: str, item_id: str) -> bool:
    """Does this agent hold an area reservation for this item? (GRPH-435)

    Existence only — one indexed lookup on the two columns that identify the pair. It answers
    the question `items.updated_at` cannot: `claim_cluster` writes its work here rather than
    on the item row, so an agent that took a cluster and touched nothing else looks, by the
    clock, exactly like one that claimed and walked away.

    Deliberately NOT solved by stamping `updated_at` when reservations are written. That
    would make the existing guard true as written, at the cost of moving the item's timestamp
    for a reason unrelated to the item's content — and `updated_at` is read by drift, by
    completeness and by every "has this changed" question in the codebase.

    Expiry is not consulted. The question is whether this agent DID the work, not whether the
    hold is still live; a lapsed reservation is still a record that they took it.
    """
    return db.scalars(
        select(AreaReservation.id)
        .where(AreaReservation.agent_id == agent_id, AreaReservation.item_id == item_id)
        .limit(1)
    ).first() is not None


def reservation_covers(area: str, path: str) -> bool:
    """Does reserved `area` name `path`? A glob, a directory, and `file::name` all count.

    This is "did the diff touch the reserved area", not "would clustering collide".
    A test-folder glob does not collide with the test file under it (GRPH-1399) and
    still covers that file: the diff changed it, so the reservation stays.
    """
    import fnmatch

    raw = (area or "").strip().rstrip("/")
    file = (path or "").strip()
    if not raw or not file:
        return False
    if "::" in raw and not any(c in raw for c in "*?["):
        raw = raw.split("::", 1)[0].rstrip("/")
    if any(c in raw for c in "*?["):
        return fnmatch.fnmatch(file, raw)
    return file == raw or file.startswith(raw + "/")


def _symbols_for_file(path: str, hunks: list, spans: list) -> list[str] | None:
    """The symbols that contain every hunk, or None when a line is unknown.

    None keeps the whole file. A deletion (end below start), a hunk in a gap, a
    hunk that crosses two symbols, or a map with no spans is unknown (GRPH-2611).
    """
    if not hunks or not spans:
        return None
    names: list[str] = []
    for pair in hunks:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return None
        try:
            start, end = int(pair[0]), int(pair[1])
        except (TypeError, ValueError):
            return None
        if end < start:
            return None
        hit = [s for s in spans
               if isinstance(s, dict)
               and isinstance(s.get("start"), int) and isinstance(s.get("end"), int)
               and s["start"] <= start and end <= s["end"] and s.get("name")]
        if len(hit) != 1:
            return None
        sym = f"{path}::{hit[0]['name']}"
        if sym not in names:
            names.append(sym)
    return names or None


def symbol_line_spans(db: Session, project_id: str | None, files: list[str]) -> dict:
    """Line spans the code map knows for `files`.

    `CodeNode` stores the symbol as `file::name` and no line range, so this is
    empty and every changed line is unknown: a touched file stays reserved whole
    (GRPH-2611). The caller still asks, so a map that later carries spans narrows
    without a second shrink.
    """
    if not project_id or not files:
        return {}
    return {}


def _symbol_area(area: str) -> bool:
    """A concrete `file::name`, not a glob that happens to contain a colon."""
    return "::" in (area or "") and not any(c in area for c in "*?[")


def kept_areas(reserved: list[str], files: list[str], hunks: dict | None,
               spans: dict | None, *, holds=None) -> list[str]:
    """Reservation areas the diff still occupies.

    An area that covers no changed file is dropped, glob and directory included:
    a push that edited one file under `pkg/*` stops reserving the rest of `pkg`.
    A changed file stays the whole file unless every hunk sits inside one known
    symbol AND that symbol still collides with the file. A symbol that does not
    collide would free the file it was meant to narrow, so the file stays.
    A `file::name` reservation is released only when the map places every hunk
    in some other symbol (GRPH-2611).
    """
    holds = holds or (lambda sym, area: bool(areas_collide([sym], [area])))
    changed = [f.strip() for f in (files or []) if isinstance(f, str) and f.strip()]
    ranges = hunks or {}
    known = spans or {}
    out: list[str] = []

    def add(area: str) -> None:
        if area and area not in out:
            out.append(area)

    for area in reserved or []:
        if not area:
            continue
        covered = [f for f in changed if reservation_covers(area, f)]
        if not covered:
            continue
        if _symbol_area(area):
            file = area.split("::", 1)[0]
            placed = _symbols_for_file(file, ranges.get(file) or [], known.get(file) or [])
            # Unknown lines keep the symbol. Placed lines release it only when
            # none of them are this symbol — the file reservation, if there is
            # one, is what requirement 8 refuses to free.
            if placed is None or area in placed:
                add(area)
            continue
        for file in covered:
            placed = _symbols_for_file(file, ranges.get(file) or [], known.get(file) or [])
            if placed and all(holds(sym, file) for sym in placed):
                for sym in placed:
                    add(sym)
            else:
                add(file)
    return out


def apply_reservation_shrink(db: Session, item: Item, diff: dict) -> dict:
    """Release this item's reservations the diff did not touch. The claim stays.

    Touchpoints are not written: a predicted path the diff missed stops reserving
    and stays declared for the PR gate (GRPH-2611). A narrowed area is a new row
    under the lease the claim already holds — `reserve_areas`, the one constructor —
    so the shrink does not mint a clock. Does not commit.
    """
    files = [f for f in (diff.get("files") or []) if isinstance(f, str)]
    rows = list(db.scalars(
        select(AreaReservation).where(AreaReservation.item_id == item.id)).all())
    spans = symbol_line_spans(db, item.project_id, files)
    kept = kept_areas([r.area for r in rows], files, diff.get("hunks") or {}, spans)
    keep = set(kept)
    present = {row.area for row in rows}
    groups: dict[tuple, list[str]] = {}
    for area in kept:
        if area in present:
            continue
        file = area.split("::", 1)[0]
        sources = [r for r in rows if reservation_covers(r.area, file)] or list(rows)
        expiries = [r.expires_at for r in sources if r.expires_at is not None]
        if not sources or not expiries or not sources[0].agent_id:
            # No lease to copy. Keep the source rows rather than free a file the
            # diff touched under a clock this shrink would have had to invent.
            for source in sources:
                keep.add(source.area)
            continue
        key = (sources[0].agent_id, min(expiries),
               all(bool(r.predicted) for r in sources))
        groups.setdefault(key, []).append(area)
    released: list[str] = []
    for row in rows:
        if row.area in keep:
            continue
        released.append(row.area)
        db.delete(row)
    for (agent_id, expires_at, predicted), areas in groups.items():
        reserve_areas(db, agent_id=agent_id, item_id=item.id, areas=areas,
                      expires_at=expires_at, predicted=predicted)
    written = [row.area for row in rows if row.area in keep]
    for areas in groups.values():
        written.extend(a for a in areas if a not in written)
    return {"released": released, "kept": written}


def release_reservations(db: Session, *, item_id: str | None = None,
                         agent_id: str | None = None) -> int:
    """Drop reservations when work ends. Called on sign_off / release / bounce.

    Explicit release matters even though rows expire lazily: an area held for the rest of a
    lease that nobody is editing any more is a cluster the divvy will not hand out, so the
    fleet idles for up to ten minutes on work that finished.
    """
    stmt = select(AreaReservation)
    if item_id:
        stmt = stmt.where(AreaReservation.item_id == item_id)
    if agent_id:
        stmt = stmt.where(AreaReservation.agent_id == agent_id)
    rows = db.scalars(stmt).all()
    for row in rows:
        db.delete(row)
    db.commit()
    return len(rows)


# ---- D5: the Fleet view's server half ------------------------------------------------------

# Fleet keys expire in a day by default. Ephemeral BECAUSE they are handed out by a UI and
# pasted into terminals: a credential that outlives the wave it was minted for is one nobody
# remembers issuing, and "End wave" is a hard stop rather than the only cleanup.
FLEET_KEY_DAYS = 1


#: What an asking key with no owner is told. Names the way out, which is a session.
MINT_NO_OWNER = "this credential has no owner; run `gban login` and mint from that session"

_MINT_FROM_SESSION = "run `gban login` and mint from that session, or mint in the Fleet view"

#: The rule a key's fleet mint is refused under (`services/rules.py`).
FLEET_MINT_RULE = "keys.fleet_mint_within_asking_key"


class FleetMintRefused(Exception):
    """An API key asked the fleet mint for more than the key itself holds."""

    hint = _MINT_FROM_SESSION


def _fleet_mint_owner(asking_key) -> tuple[str, str, str | None]:
    """`(owner_kind, owner_id, session_id)` copied from the key that asked (GRPH-2779).

    A key from before owners has no `owner_kind`. Minting from it would create another
    ownerless key, which P137 "Key owners" forbids, so it is refused with the way out.
    """
    kind, oid = asking_key.owner_kind, asking_key.owner_id
    if kind == "session":
        oid = oid or asking_key.session_id
        if oid:
            return "session", oid, asking_key.session_id or oid
    elif kind in ("person", "org") and oid:
        return kind, oid, None
    raise ValueError(MINT_NO_OWNER)


def _check_fleet_mint_within(asking_key, wanted: Sequence[str], scopes: Sequence[str]) -> None:
    """Refuse a mint that would give the new key more than the key that asked holds.

    A key never out-ranks its minter (`authz.key_writable_ids`). A session mint is a person
    spending their own authority. A key mint is a credential spending its own, and the
    route opened to keys by GRPH-2779 had no such bound: a worker-only wave key asked for
    `all-in-one` and was handed a planner. Three bounds, each refused rather than narrowed,
    because a key quietly minted with less than was asked is a credential that fails later
    for a reason nobody was told.
    """
    if asking_key.origin == "fleet" or (asking_key.fleet_wave or "").strip():
        # A wave key is what a mint hands OUT. One that could mint would renew itself past
        # its one day and into a wave name End wave does not sweep.
        raise FleetMintRefused("a fleet wave key cannot mint fleet keys")
    held = eligible_roles(asking_key)
    asked = ROLES if ALL_IN_ONE in wanted else tuple(dict.fromkeys(wanted))
    over = [r for r in asked if r not in held]
    if over:
        raise FleetMintRefused(
            f"the asking key is eligible for {', '.join(held)}; it cannot mint a key "
            f"permitting {', '.join(over)}")
    missing = [s for s in scopes if s not in (asking_key.scopes or [])]
    if missing:
        raise FleetMintRefused(
            f"the asking key does not carry the {', '.join(missing)} scope the minted key "
            f"would; a key never out-ranks the key that minted it")


def _review_seat_binding(db: Session, *, project_id: str, seat_ref: str, item_ref: str,
                         role: str, also: Sequence[str], user_id: str,
                         asking_key) -> tuple:
    """Check a review-seat key's binding before anything is minted (GRPH-3087).

    Returns `(seat, item)`. A malformed binding is a ValueError (422); asking for a seat
    this credential did not mint is `FleetMintRefused` (403). The minter is the credential
    that minted the seat: the API key its minting agent registered on, or the person who
    issued it from the Fleet view, signed in.
    """
    if role != "worker" or any(r != "worker" for r in also):
        raise ValueError("a review-seat key is a worker key: role is 'worker', with no `also`")
    seat = db.get(Enrolment, (seat_ref or "").strip()) if (seat_ref or "").strip() else None
    if seat is None or seat.project_id != project_id:
        raise ValueError("no such seat in this project")
    if not seat.review_only:
        raise ValueError("a review-seat key binds only a review-only seat; this seat may "
                         "take build work")
    state = enrolment_state(seat)
    if state != "unused":
        raise ValueError(f"that seat is already {state}; a review-seat key needs a seat "
                         "nobody has registered on")
    if asking_key is not None:
        minter = db.get(Agent, seat.minted_by) if seat.minted_by else None
        mine = minter is not None and minter.api_key_id == asking_key.id
    else:
        mine = bool(seat.issued_by) and seat.issued_by == user_id
    if not mine:
        raise FleetMintRefused("a review-seat key is minted only by the credential that "
                               "minted its seat")
    stored = keys_svc.resolve_item(db, (item_ref or "").strip()) if (item_ref or "").strip() else None
    item = db.get(Item, stored) if stored else None
    if item is None or item.project_id != project_id:
        raise ValueError("a review-seat key names the one item it reviews: no such item in "
                         "this project")
    return seat, item


#: The rule that keeps a question about work built outside the fleet with a person (GRPH-3109).
ARBITER_OUTSIDE_WORK_RULE = "arbiter.outside_work_goes_to_person"


def _arbiter_binding(db: Session, *, project_id: str, seat_ref: str, question_ref: str,
                     role: str, also: Sequence[str], user_id: str, asking_key) -> tuple:
    """Check an arbiter key's binding before anything is minted (GRPH-3109).

    Returns `(seat, question)`. A malformed binding is a ValueError (422); asking for a seat
    this credential did not mint is `FleetMintRefused` (403); a question about work filed by
    `request_review` is refused (`arbiter.outside_work_goes_to_person`): it goes to a person.
    """
    from app.errors import Refused
    from app.models import Link
    from app.services import outside_review, waits as waits_svc

    if role != "worker" or any(r != "worker" for r in also):
        raise ValueError("an arbiter key is a worker key: role is 'worker', with no `also`")
    seat = db.get(Enrolment, (seat_ref or "").strip()) if (seat_ref or "").strip() else None
    if seat is None or seat.project_id != project_id:
        raise ValueError("no such seat in this project")
    if not seat.review_only:
        raise ValueError("an arbiter key binds only a review-only seat; this seat may take "
                         "build work")
    state = enrolment_state(seat)
    if state != "unused":
        raise ValueError(f"that seat is already {state}; an arbiter key needs a seat nobody "
                         "has registered on")
    if asking_key is not None:
        minter = db.get(Agent, seat.minted_by) if seat.minted_by else None
        mine = minter is not None and minter.api_key_id == asking_key.id
    else:
        mine = bool(seat.issued_by) and seat.issued_by == user_id
    if not mine:
        raise FleetMintRefused("an arbiter key is minted only by the credential that minted "
                               "its seat")
    ref = (question_ref or "").strip()
    stored = keys_svc.resolve_item(db, ref) if ref else None
    question = db.get(Item, stored) if stored else None
    if question is None or question.project_id != project_id:
        raise ValueError("an arbiter key names the one question it recommends on: no such "
                         "item in this project")
    if not waits_svc.is_decision_wait(question):
        raise ValueError(f"{question.key} is not a decision wait")
    decision = question.decision if isinstance(question.decision, dict) else {}
    if question.status == "done" or decision.get("answer"):
        raise ValueError(f"{question.key} is already answered")
    about = [question] + list(db.scalars(select(Item).join(Link, Link.a == Item.id).where(
        Link.type == "dependency", Link.b == question.id)).all())
    outside = next((it for it in about if outside_review.filed_by_request_review(it)), None)
    if outside is not None:
        raise Refused(403, f"{question.key} is about {outside.key}, work built outside the "
                      "fleet (request_review); its question goes to a person, never to the "
                      "arbiter", rule_id=ARBITER_OUTSIDE_WORK_RULE,
                      hint="leave the question for a person to answer")
    return seat, question


def _spec_review_binding(db: Session, *, project_id: str, seat_ref: str, slug: str,
                         role: str, also: Sequence[str], user_id: str, asking_key) -> tuple:
    """Check a spec-review key's binding before anything is minted (GRPH-3467).

    Returns `(seat, slug)`. Same shape as an arbiter key's: a worker key on an unused
    review-only seat this credential minted, naming one system spec that exists.
    """
    from app.services import spec_reviews

    if role != "worker" or any(r != "worker" for r in also):
        raise ValueError("a spec-review key is a worker key: role is 'worker', with no `also`")
    seat = db.get(Enrolment, (seat_ref or "").strip()) if (seat_ref or "").strip() else None
    if seat is None or seat.project_id != project_id:
        raise ValueError("no such seat in this project")
    if not seat.review_only:
        raise ValueError("a spec-review key binds only a review-only seat; this seat may "
                         "take build work")
    state = enrolment_state(seat)
    if state != "unused":
        raise ValueError(f"that seat is already {state}; a spec-review key needs a seat "
                         "nobody has registered on")
    if asking_key is not None:
        minter = db.get(Agent, seat.minted_by) if seat.minted_by else None
        mine = minter is not None and minter.api_key_id == asking_key.id
    else:
        mine = bool(seat.issued_by) and seat.issued_by == user_id
    if not mine:
        raise FleetMintRefused("a spec-review key is minted only by the credential that "
                               "minted its seat")
    name = spec_reviews.named_spec(db, project_id, slug or "")
    if not name:
        raise ValueError("a spec-review key names the one system spec it reviews: no such "
                         "spec in this project")
    return seat, name


def mint_fleet_key(db: Session, *, user_id: str, project_id: str, role: str,
                   wave: str, label: str = "", also: Sequence[str] = (),
                   session_id: str | None = None, asking_key=None,
                   review_seat: str = "", review_item: str = "",
                   arbiter_seat: str = "", question: str = "", machine: str = "",
                   model: str = "", harness: str = "", build_only: bool = False,
                   commit: bool = True,
                   spec_review_seat: str = "", spec_slug: str = "") -> tuple:
    """A credential narrowed to a role — or to SEVERAL — and tagged to this wave.

    `session_id` is the signed-in session that asked and becomes the key's owner.
    `asking_key` is the API key that asked instead (GRPH-2779): the mint copies that key's
    owner, and stays inside what that key itself holds (`_check_fleet_mint_within`).

    `roles` is the ceiling from D2, so an agent on this key cannot register into a role
    outside it however its client is configured. The wave tag is what lets "End wave" revoke
    exactly the keys this view issued and never one a human minted by hand.

    **`also` is what makes an agent re-taskable, and it exists because the ceiling was
    otherwise a trap** (GRPH-780). Every fleet key permitted exactly one role, and
    `assign_role` refuses any role outside the ceiling — so `PUT /agents/{id}/role`, the
    route added to break the Super-Arc deadlock where a worker could not be promoted,
    refused for every agent a fleet actually runs. The remedy it named ("mint a credential
    for that role") does not move a running agent either: the ceiling belongs to the key the
    agent ALREADY holds, and a new key only helps an agent restarted on it.

    Opt-in, and narrow stays the default. A key that permits one role is a real bound worth
    keeping — it is what stops a client config from registering a worker as a planner — and
    widening it is a decision somebody makes for a specific agent, not a default that quietly
    removes the ceiling for everyone. The containment PRD-19 E7 cares about is untouched
    either way: an agent still cannot promote ITSELF, because `assign_role` is planner-gated
    and a worker calling it is refused before any ceiling is consulted.
    """
    from app.security.apikey import generate_api_key

    wanted = [role, *also]
    unknown = [r for r in wanted if r not in ROLES + (ALL_IN_ONE,)]
    if unknown:
        raise ValueError(
            f"unknown role: {unknown[0]!r}; valid roles are {', '.join(ROLES)}")
    if ALL_IN_ONE in wanted and len(set(wanted)) > 1:
        # All-in-one is every role already. Accepting the pair would store a posture and a
        # ceiling that disagree, and `is_single_posture` would then refuse the very role the
        # caller asked to add.
        raise ValueError(
            f"{ALL_IN_ONE!r} is a posture, not a role to combine — it is already every role")
    # `gate` follows the worker role (GRPH-543, S3). Completion needs an `attestation`, and
    # only a gate-scoped key may write one — so a credential that can sign work off must be
    # able to attest it, or the verdict it is entitled to give cannot be recorded. S2 moved
    # the gate scope onto authorship, making it safe for worker to carry gate.
    #
    # A planner-only key does NOT get it. A planner cannot build, so it has no work to attest.
    scopes = ["read", "write"]
    if any(r in ("worker", ALL_IN_ONE) for r in wanted):
        scopes.append("gate")
    # The `fleet` and `prd` tool tiers (GRPH-571) come with the credential rather than being
    # asked for. A planner without `propose_allocation` or `assign_role` cannot do the job it
    # was minted for, and it would fail by those tools being ABSENT from its manifest, which
    # reads as them not existing rather than as a missing grant.
    #
    # `prd` joins for the same argument applied to the reservation the tiering shipped blind:
    # TOOL_ROLES gives PRD authorship to the planner ALONE ("PRD authorship is the planner's"),
    # and the tiering put those verbs behind the `prd` tier — so the two ceilings composed
    # into "no fleet credential may author", which is not what either one says. The one role
    # permitted to author was the one role fleet.mint never granted the tier, and the
    # reservation became dead code the day it landed. All-in-one carries it too: its session
    # never narrows, and `answer_grill`'s own result tells the caller to record the answer via
    # `update_prd` — guidance into a tool the credential could not see.
    #
    # ONLY the planner (and all-in-one, which is every role). The reviewer was in this list
    # and the enrolment path is why it is not: a seat is taken on a hand-minted credential
    # that has no tiers, so granting the reviewer its tools HERE would work for a Fleet-view
    # key and silently not work for an enrolled one — the same agent, two ways in, two
    # different manifests. `review_recommendation` is core instead, which fixes both. The
    # enrolled planner has the same two ways in and no core fix available — authorship is the
    # heaviest tier in the product, which is exactly what every key should not be paying for —
    # so its answer is the mint dialog: select the PRDs tier on the hand-minted key the seat
    # rides.
    # The tiers follow the WIDEST role the key permits: a credential that may be re-tasked to
    # planner and cannot see `propose_allocation` would fail by those tools being absent,
    # which reads as them not existing rather than as a missing grant — the same argument the
    # single-role case makes, applied to the ceiling instead of to the role.
    tiers = ["fleet", "prd"] if any(r in ("planner", ALL_IN_ONE) for r in wanted) else []
    # GRPH-3087. A key bound to one review-only seat and one item. Checked before the owner
    # and the bounds so a malformed binding is named whatever else the caller asked for.
    seat = bound_item = None
    if (review_seat or "").strip() or (review_item or "").strip():
        seat, bound_item = _review_seat_binding(
            db, project_id=project_id, seat_ref=review_seat, item_ref=review_item,
            role=role, also=also, user_id=user_id, asking_key=asking_key)
    # GRPH-3109. A key bound to one seat and one question: the arbiter's key.
    arbiter = bound_question = None
    if (arbiter_seat or "").strip() or (question or "").strip():
        if seat is not None:
            raise ValueError("a key binds a review seat or an arbiter seat, not both")
        arbiter, bound_question = _arbiter_binding(
            db, project_id=project_id, seat_ref=arbiter_seat, question_ref=question,
            role=role, also=also, user_id=user_id, asking_key=asking_key)
        # GRPH-3214. An arbiter only recommends: it never builds, signs off or attests, so it
        # has no use for `gate`. Read and write whoever asks, so a read/write asking key can
        # mint it while `_check_fleet_mint_within` still holds for every other key.
        scopes = ["read", "write"]
    if build_only:
        if seat is not None or arbiter is not None:
            raise ValueError("a build-only key binds neither a review seat nor an arbiter seat")
        if role != "worker" or also:
            raise ValueError("a build-only key is a worker key")
    # GRPH-3467. A key bound to one review-only seat and one system spec.
    spec_seat = None
    if (spec_review_seat or "").strip() or (spec_slug or "").strip():
        if seat is not None or arbiter is not None:
            raise ValueError("a key binds one kind of seat: review, arbiter or spec review")
        spec_seat, spec_slug = _spec_review_binding(
            db, project_id=project_id, seat_ref=spec_review_seat, slug=spec_slug, role=role,
            also=also, user_id=user_id, asking_key=asking_key)
    if asking_key is not None:
        # Every refusal comes before anything is minted. The owner first: a key from before
        # owners is told to sign in whatever else it asked for.
        owner_kind, owner_id, session_id = _fleet_mint_owner(asking_key)
        _check_fleet_mint_within(asking_key, wanted, scopes)
    else:
        owner_kind, owner_id = ("session" if session_id else None), session_id
    if arbiter is not None:
        # GRPH-3425. The start is recorded in this transaction, before the key exists: refused
        # with a 409 (turned off, or one already running) it leaves no key and costs no try.
        from app.models import Project
        from app.services import arbiter_starts

        arbiter_starts.begin(db, project=db.get(Project, project_id), question=bound_question,
                             seat_id=arbiter.id, machine=machine, model=model, harness=harness)
    row, plaintext = generate_api_key(
        db, user_id, label or f"fleet {'+'.join(dict.fromkeys(wanted))}", scopes, project_id,
        FLEET_KEY_DAYS, tool_tiers=tiers, origin="fleet", commit=False,
        owner_kind=owner_kind, owner_id=owner_id, session_id=session_id)
    if asking_key is not None:
        # The two bounds that are carried rather than refused, because carrying them still
        # mints a key that does what was asked. A key limited to one PRD mints a key limited
        # to the same PRD (GRPH-1973), and a key that ends sooner than a day mints one that
        # ends with it.
        row.prd_id = asking_key.prd_id
        ends = asking_key.expires_at
        if ends is not None:
            ends = ends if ends.tzinfo else ends.replace(tzinfo=timezone.utc)
            row.expires_at = min(row.expires_at, ends)
    # `all-in-one` mints an UNNARROWED credential — all three roles — which is what makes an
    # agent registering on it unrestricted. It is still wave-tagged, so "End wave" sweeps it
    # like any other: the posture differs, the lifecycle does not.
    row.roles = list(ROLES) if role == ALL_IN_ONE else list(dict.fromkeys(wanted))
    # …and records that all-in-one was CHOSEN. `roles` alone cannot say so — all three is also
    # what a key with nothing set resolves to — and without the distinction a `role_hint` from
    # a client config silently narrows the posture picked in the UI.
    row.posture = POSTURE_SINGLE if role == ALL_IN_ONE else None
    row.fleet_wave = wave
    if seat is not None:
        row.review_seat_id = seat.id
        row.review_item_id = bound_item.id
    if spec_seat is not None:
        row.spec_review_seat_id = spec_seat.id
        row.spec_review_slug = spec_slug
    if arbiter is not None:
        row.arbiter_seat_id = arbiter.id
        row.arbiter_question_id = bound_question.id
    if build_only:
        row.build_only = True
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()  # GRPH-3427: the caller's transaction commits the key with its other rows
    return row, plaintext


class EnrolmentError(ValueError):
    """A seat that cannot be redeemed, with a reason a human can act on."""


def _hash_code(code: str) -> str:
    import hashlib

    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def issue_enrolment(db: Session, *, project_id: str, role: str, wave: str | None = None,
                    issued_by: str | None = None, minted_by: str | None = None,
                    reissued_from: str | None = None, item_id: str | None = None,
                    delegation_id: str | None = None,
                    prd_id: str | None = None,
                    line_id: str | None = None,
                    review_only: bool = False,
                    bound_only: bool = False,
                    batch_of: str | None = None,
                    commit: bool = True) -> tuple[Enrolment, str]:
    """Mint one SEAT and return (row, plaintext). The code is shown once.

    `commit=False` (GRPH-3427) flushes instead, so the seat is written in the caller's
    transaction with the rows that go with it.

    One seat per agent, never one per role: two agents redeeming the same code would share an
    enrolment and therefore fail `independent`, so a wave that looked correctly provisioned
    would have review silently disabled inside it.
    """
    import secrets
    import uuid

    if role not in ROLES + (ALL_IN_ONE,):
        raise ValueError(
            f"unknown role: {role!r}; valid roles are {', '.join(ROLES)}")
    if prd_id and line_id:
        # GRPH-1685. A seat has one scope. Both would be a seat that claims nothing, or one
        # whose scope depends on which column a reader checked first.
        raise ValueError("a seat cannot be scoped to both a PRD and a line")
    if item_id and role != "worker":
        # PRD-36 D1: a bound seat is worker-only — a worker takes review through claim_review
        # and must not be steered to one item by whoever minted its seat.
        raise ValueError(f"a bound seat is worker-only; cannot bind an item to a {role!r} seat")
    if item_id and review_only:
        # GRPH-988. A bound seat's item is BUILD-claimed at registration (`_claim_bound_seat`
        # goes through `claim_item`), which would make this reviewer the author of the one
        # item it was steered to — and the self-review ban is keyed on authorship, so the seat
        # would be refused the sign-off it was minted for. The two seat kinds answer opposite
        # questions ("which one item may you take" against "may you take any"), so a seat
        # carrying both carries no usable instruction. Refused at MINT, where it is a
        # planner's typing mistake, rather than at registration, where it is a dead child.
        raise ValueError("a review-only seat cannot also be bound to an item: binding "
                         "build-claims the item at registration, which would make the "
                         "reviewer its author and the self-review ban would then refuse it")
    if bound_only and review_only:
        raise ValueError("a bound_only seat cannot also be review-only: the two flags "
                         "answer opposite questions")
    if bound_only and not item_id:
        # A flag with nothing to name is a silent no-op: claim_review would keep working
        # and the minter would believe the child had been told to stop.
        raise ValueError("bound_only needs an item this seat is bound to")
    body = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    code = f"{role.upper().replace('-', '')}-{body}"
    row = Enrolment(
        id=str(uuid.uuid4()), project_id=project_id, code_hash=_hash_code(code),
        code_prefix=code.split("-")[-1][:2], role=role, wave=wave,
        issued_by=issued_by, minted_by=minted_by, reissued_from=reissued_from,
        item_id=item_id or None, delegation_id=delegation_id or None,
        # GRPH-827. Resolved to a stored id by the caller if it was given a key: the seat
        # outlives whatever typed it, and a key that gets retagged would silently widen the
        # scope to everything.
        prd_id=prd_id or None,
        line_id=line_id or None,
        # GRPH-988. Stored, not inferred: a seat that may review but not build is a fact
        # about the wave that minted it, and nothing downstream can reconstruct it.
        review_only=bool(review_only),
        # GRPH-1089. Stored, not inferred from item_id: a bound seat that may still review
        # other items is the default, and a crash must not be what turns it off or on.
        bound_only=bool(bound_only),
        # GRPH-2495. The batch's first seat, so `independent` can tell one worker's
        # registrations apart from two sessions without the worker declaring a parent.
        batch_of=batch_of or None,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=ENROLMENT_TTL_MINUTES),
    )
    from app.services import runs as runs_svc

    row.run_id = runs_svc.open_for_seat(
        db, project_id=project_id, wave=wave, minted_by=minted_by, issued_by=issued_by,
        prd_id=prd_id, line_id=line_id).id
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row, code


def mint_enrolment_as(db: Session, *, minter_id: str, project_id: str, role: str,
                      api_key, wave: str | None = None, item_id: str | None = None,
                      delegation_id: str | None = None,
                      prd_id: str | None = None,
                      line_id: str | None = None,
                      review_only: bool = False,
                      bound_only: bool = False,
                      batch_of: str | None = None) -> tuple[Enrolment, str]:
    """A planner mints a seat for an agent it is about to spawn (PRD-19 E7 / D-g).

    An orchestrator cannot paste a code out of a UI, so the capability has to exist for an
    autonomous fleet to be possible at all. Two things keep it from becoming a self-review
    vector, and both are structural rather than extra checks:

    **The role gate makes this planner-only**, and a planner is already refused `claim_next` —
    so it has no authored work a laundered reviewer seat could sign off. The containment is
    that the role holding the capability cannot build.

    **The minted seat records `minted_by` and does NOT set parentage.** Recording the minter as
    the parent is the intuitive move and would break the feature outright: `independent` treats
    siblings under one parent as one call tree, so every seat a planner issued would be
    mutually non-independent and no agent in an autonomously provisioned fleet could review any
    other. Parentage keeps meaning what it means — a subagent declaring it runs inside another
    agent's process — and `minted_by` carries the audit trail instead.
    """
    from app.security import authz

    allowed = eligible_roles(api_key)
    if role != ALL_IN_ONE and role not in allowed:
        # The credential is still the ceiling. A planner reshuffles within what it holds; it
        # does not manufacture authority its own key was never granted.
        raise authz.Forbidden(
            f"this credential is eligible for {', '.join(allowed)}; cannot mint a {role!r} seat",
            hint="mint a credential for that role in the Fleet view first")
    refuse_second_unstick(db, project_id, wave)
    return issue_enrolment(db, project_id=project_id, role=role, wave=wave, minted_by=minter_id,
                           item_id=item_id, delegation_id=delegation_id, prd_id=prd_id,
                           line_id=line_id,
                           review_only=review_only, bound_only=bound_only,
                           batch_of=batch_of)


UNSTICK_WAVE_PREFIX = "unstick:"


class UnstickAttemptRecorded(ValueError):
    """A second unstick seat for a drain and reason: the one attempt is spent."""


def unstick_wave(drain: str, reason: str) -> str:
    """The `wave` label an unstick seat carries: the stuck drain and the stuck reason.

    The server is the standing watcher's memory (GRPH-P115 D1). A seat already records its
    wave, so the pair is stored there and no column is needed. The stuck alert for the same
    pair carries the same string (`alerts.STUCK_KIND`)."""
    return f"{UNSTICK_WAVE_PREFIX}{drain}:{reason}"


def unstick_attempt(db: Session, project_id: str, drain: str, reason: str) -> dict | None:
    """The seat recorded for this drain and reason that counts as an attempt, or None.

    A seat that expired unredeemed was never an attempt (the child never registered), so a
    watcher that crashed before the child came up spawns again. Revoked seats do not count
    either. Newest first, so the answer is the latest attempt."""
    return _unstick_attempt_for_wave(db, project_id, unstick_wave(drain, reason))


def _unstick_attempt_for_wave(db: Session, project_id: str, wave: str) -> dict | None:
    for seat in list_enrolments(db, project_id, wave=wave):
        if seat["state"] in ("unused", "consumed"):
            return seat
    return None


def refuse_second_unstick(db: Session, project_id: str, wave: str | None) -> None:
    """Every mint of an `unstick:` wave goes through here, whichever door it came in by:
    one attempt per stuck drain and reason is a server rule, not the watcher's promise."""
    if not wave or not wave.startswith(UNSTICK_WAVE_PREFIX):
        return
    seat = _unstick_attempt_for_wave(db, project_id, wave)
    if seat is not None:
        raise UnstickAttemptRecorded(
            f"an unstick attempt is already recorded for {wave[len(UNSTICK_WAVE_PREFIX):]} "
            f"(seat {seat['id']}, {seat['state']}); one attempt per stuck reason")


def unstick_state(db: Session, project_id: str, drain: str, reason: str) -> dict:
    """What the server remembers for one stuck drain and reason: the attempt seat's state
    (`unused`, `consumed`, or None) and whether its Response Needed is open."""
    from app.services import alerts as alerts_svc

    seat = unstick_attempt(db, project_id, drain, reason)
    return {"drain": drain, "reason": reason, "seat": seat["state"] if seat else None,
            "seat_id": seat["id"] if seat else None,
            "alert_open": alerts_svc.stuck_alert_open(db, project_id,
                                                      unstick_wave(drain, reason))}


def mint_unstick_seat(db: Session, *, minter_id: str, project_id: str, api_key,
                      drain: str, reason: str) -> tuple[Enrolment, str] | None:
    """Mint the one unstick seat for a drain and reason, or None when an attempt is recorded.

    One attempt per stuck reason: the second call returns None rather than a second seat."""
    try:
        return mint_enrolment_as(db, minter_id=minter_id, project_id=project_id, role="worker",
                                 api_key=api_key, wave=unstick_wave(drain, reason))
    except UnstickAttemptRecorded:
        return None


def reissue_enrolment(db: Session, *, enrolment_id: str) -> tuple[Enrolment, str]:
    """Replace a dead seat, pointing back at it.

    The recovery path for a crashed agent, and the reason a seat needs no `max_uses`: the
    replacement leaves a record rather than erasing the evidence that something died.
    """
    old = db.get(Enrolment, enrolment_id)
    if old is None:
        raise EnrolmentError("no such seat")
    return issue_enrolment(db, project_id=old.project_id, role=old.role, wave=old.wave,
                           issued_by=old.issued_by, minted_by=old.minted_by,
                           reissued_from=old.id,
                           # GRPH-988. Carried across, because the alternative is a recovery
                           # path that silently WIDENS: a review-only seat reissued as a plain
                           # worker seat hands the replacement child the `claim_next` its wave
                           # was forbidden, and nothing in the reissue reply would say so. A
                           # control that a crash removes is not a control.
                           review_only=old.review_only,
                           # GRPH-1089. Carried across, and the ITEM with it, only when the
                           # flag is set. An ordinary bound seat still drops item_id on
                           # reissue — that binding is claimed once, at the first registration.
                           # A bound_only seat that came back unbound would be a crash that
                           # widens the seat: the replacement child could claim_review, which
                           # is the power the flag exists to remove.
                           bound_only=bool(old.bound_only),
                           item_id=old.item_id if old.bound_only else None,
                           delegation_id=old.delegation_id if old.bound_only else None,
                           # GRPH-2495. A batch mate's replacement is still that worker's
                           # seat. A SEED's replacement joins the batch the old seed heads,
                           # so its mates keep naming one batch; a seat that headed nothing
                           # stays outside every batch.
                           batch_of=old.batch_of or (old.id if _heads_a_batch(db, old.id)
                                                     else None))


def _heads_a_batch(db: Session, enrolment_id: str) -> bool:
    return db.scalars(select(Enrolment.id).where(Enrolment.batch_of == enrolment_id)
                      .limit(1)).first() is not None


def enrolment_state(row: Enrolment, *, now: datetime | None = None) -> str:
    """`unused` | `consumed` | `expired` | `revoked` — DERIVED, never swept.

    Same shape as presence: there is no job to forget to run, and no window where a seat reads
    redeemable minutes after it stopped being so.
    """
    now = now or datetime.now(timezone.utc)
    if row.revoked:
        return "revoked"
    if row.consumed_at is not None:
        # Consumed OUTRANKS expiry: the TTL bounds how long a code may be REDEEMED, not how
        # long the session it granted may run. A worker mid-build does not lose its role
        # thirty minutes in — ending the wave is what takes it.
        return "consumed"
    exp = row.expires_at
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return "expired" if exp is not None and exp <= now else "unused"


def project_of_enrolment_code(db: Session, code: str) -> str | None:
    """Which project a seat was minted on, or None for an unknown code. A seat is project-bound
    at mint, and a spawned child knows only its code — so when it registers without naming a
    project, the seat is the one thing that can (PRD-36 check finding: a multi-project key's
    DEFAULT project is not the seat's, and the child was refused for it)."""
    row = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
    return row.project_id if row is not None else None


def consume_enrolment(db: Session, *, code: str, project_id: str, api_key) -> Enrolment:
    """Redeem a seat, or refuse with a reason. **Nothing is written on a refusal.**

    The ceiling is checked BEFORE consumption, so a code the credential may not honour does
    not burn the seat — an operator who mints the wrong pairing gets to fix it and retry with
    the code they already handed out.

    A ceiling conflict is REFUSED rather than narrowed. Clamping a reviewer seat to `worker`
    would leave the roster showing a worker where a reviewer was deliberately issued, which is
    the one state an operator cannot debug from the UI.
    """
    row = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
    if row is None:
        raise EnrolmentError("no such enrolment code")
    if row.project_id != project_id:
        # Named without echoing which project, since the caller may not be entitled to it.
        raise EnrolmentError("that seat belongs to a different project")
    state = enrolment_state(row)
    if state != "unused":
        raise EnrolmentError(f"that seat is already {state}"
                             + (" — reissue it from the Fleet view" if state == "consumed" else ""))
    allowed = eligible_roles(api_key)
    # A pre-merge reviewer seat resolves to worker on read (S3 D-b), so the ceiling check
    # compares resolved values — a key eligible for worker can redeem a stored reviewer seat.
    seat_role = _resolve_stored_role(row.role)
    if seat_role != ALL_IN_ONE and seat_role not in allowed:
        raise EnrolmentError(
            f"this credential is eligible for {', '.join(allowed)}; the seat grants "
            f"{seat_role!r}. Mint a credential for that role"
            + (f", or issue a {allowed[0]!r} seat" if allowed else ""))
    return row


#: The capability fields a supervisor may record for the child it launches (GRPH-3117).
#: `host` is GRPH-3348: the launching program knows its machine, so the child's registration
#: carries it even when the child never declares one.
LAUNCH_FIELDS = ("vendor", "model", "tier", "effort", "host")


def _key_minted_seat(db: Session, api_key, seat: Enrolment) -> bool:
    """Whether `api_key` is the seat's MINTER's credential (GRPH-3117).

    Narrower than `_key_supervises_seat`: a key that only shares the seat's wave is not its
    minter. A seat a person issued has no minting agent, so it is that person's own keys
    with planner in their ceiling. A review-seat key is the child's, never the minter's.
    """
    if getattr(api_key, "review_seat_id", None):
        return False
    key_project = getattr(api_key, "project_id", None)
    if key_project and key_project != seat.project_id:
        return False
    if seat.minted_by:
        minter = db.get(Agent, seat.minted_by)
        key_id = getattr(api_key, "id", None)
        return bool(key_id and minter is not None and minter.api_key_id == key_id)
    user = getattr(api_key, "user_id", None)
    return bool(user and seat.issued_by == user and "planner" in eligible_roles(api_key))


def record_seat_launch(db: Session, api_key, *, code: str, launched: dict) -> dict:
    """Record what the supervisor is about to start on this seat (GRPH-3117).

    Kept on the SEAT because no agent row exists yet; `register_agent` lays it over what the
    child declares. A second record that names a vendor, model, tier or effort replaces the
    first: a failover starts the same seat on another model. A host-only record, or an empty
    one, fills in the machine and leaves a model already stored (GRPH-3348). After
    registration it is refused, so a run's identity cannot be rewritten once work is
    attributed to it.

    An unknown code and somebody else's seat are the same 404: a refusal must not confirm
    that a seat exists.
    """
    seat = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
    if seat is None or not _key_minted_seat(db, api_key, seat):
        raise ObservationError(404, "no such seat")
    state = enrolment_state(seat)
    if state != "unused":
        raise ObservationError(409, f"that seat is already {state}; a launch is recorded "
                                    "before the child registers")
    kept = {}
    for field in LAUNCH_FIELDS:
        value = str(launched.get(field) or "").strip()
        if value and value.lower() != UNDECLARED:
            kept[field] = value
    prior = dict(seat.launched) if isinstance(seat.launched, dict) else {}
    # A named model replaces the record (failover). Host alone must not: `gbfleet up`
    # with a literal command posts only the machine, and a model already stored stays.
    if any(field in kept for field in ("vendor", "model", "tier", "effort")):
        stored = kept
    elif "host" in kept:
        stored = {**prior, "host": kept["host"]}
    else:
        stored = prior
    seat.launched = stored or None
    db.flush()
    return {"seat_id": seat.id, "launched": stored}


def list_enrolments(db: Session, project_id: str | None = None,
                    wave: str | None = None, minted_by: str | None = None) -> list[dict]:
    """Every seat with its DERIVED state, newest first.

    `minted_by` is the scope PRD-22 §6 turns on: mint, list and retire are ONE capability
    with one bound, and it is the provenance already recorded at mint time. A planner
    passing its own id sees the seats it issued and nothing else — not another planner's,
    and not the hand-minted long-lived credentials that were never its business.

    It is also returned on every row, because a seat whose minter is invisible cannot be
    scoped by anyone reading the list, and the audit trail `mint_enrolment_as` records
    instead of parentage is only a trail if something surfaces it.

    **No part of the code comes back, not even a display fragment.** An API key shows a prefix
    because it is long-lived and a human needs to match it against a config; a seat lives for
    thirty minutes and is identified by its role and wave. Returning two characters of a
    six-character code would cut the search space from ~887M to ~923k for no benefit anyone
    asked for — small surface, but surface bought with nothing.
    """
    stmt = select(Enrolment)
    if project_id:
        stmt = stmt.where(Enrolment.project_id == project_id)
    if wave:
        stmt = stmt.where(Enrolment.wave == wave)
    if minted_by:
        stmt = stmt.where(Enrolment.minted_by == minted_by)
    rows = list(db.scalars(stmt.order_by(Enrolment.created_at.desc())).all())
    # Intentionally no state filter: a consumed/expired/revoked row is the record
    # reissue leaves behind. Dropping it here hides the dead seat from the Fleet view.
    return [{
        "id": r.id,
        "role": r.role,
        "wave": r.wave,
        "state": enrolment_state(r),
        "consumed_by": r.consumed_by,
        "minted_by": r.minted_by,
        "reissued_from": r.reissued_from,
        "expires_at": r.expires_at.isoformat() if r.expires_at else None,
    } for r in rows]


def list_credentials(db: Session, project_id: str | None = None) -> list[dict]:
    """Credentials that can reach this project, with what each is FOR.

    `wave` distinguishes a wave artifact from somebody's long-lived credential — the same
    distinction End wave makes, surfaced so a human can see it before pressing anything.
    Never returns key material: `prefix` is the display fragment already stored.

    `last_used` is None for a key nothing has authenticated with yet; `created_at` is what a
    reader ranks such a key by. `gban keys` shows the 20 most recently active from the pair
    (GRPH-3092): without them every key tied and the list was the 20 newest, used or not.
    """
    from app.models import ApiKey

    stmt = select(ApiKey)
    if project_id:
        stmt = stmt.where(ApiKey.project_id == project_id)
    rows = list(db.scalars(stmt.order_by(ApiKey.created_at.desc())).all())
    # Counted in SQL, per listed key (GRPH-2152): this built every Agent row in the instance
    # (52,113 on the box) to count how many name each of a handful of keys.
    agents_by_key: dict[str, int] = {}
    for batch in _batches([r.id for r in rows]):
        for kid, n in db.execute(select(Agent.api_key_id, func.count())
                                 .where(Agent.api_key_id.in_(batch))
                                 .group_by(Agent.api_key_id)).all():
            agents_by_key[kid] = n
    return [{
        "id": r.id,
        "name": r.name,
        "prefix": r.prefix,
        "wave": r.fleet_wave,
        "revoked": bool(r.revoked),
        "posture": r.posture,
        "roles": list(r.roles or []),
        "agents": agents_by_key.get(r.id, 0),
        "expires_at": r.expires_at.isoformat() if r.expires_at else None,
        "created_at": _utc_stamp(r.created_at),
        "last_used": _utc_stamp(r.last_used),
    } for r in rows]


def _utc_stamp(when: datetime | None) -> str | None:
    """An ISO timestamp with the UTC offset written out, whichever engine read the column.

    SQLite hands a timezone column back naive and Postgres hands it back aware. Two stamps
    of one list are ranked as text by the reader, so they are written in one form.
    """
    if when is None:
        return None
    return _aware(when).astimezone(timezone.utc).isoformat(timespec="microseconds")


def live_waves(db: Session, project_id: str | None = None) -> list[str]:
    """Waves that still own something — newest first.

    A wave is PROVISIONED while it holds at least one un-revoked seat or wave-tagged key.
    Everything else is history, and offering to end it again is noise: on the acceptance walk
    the selector listed three waves of which none had a single live seat between them.
    """
    from app.models import ApiKey

    labels: set[str] = set()
    seats = select(Enrolment).where(Enrolment.revoked.is_(False))
    keys = select(ApiKey).where(ApiKey.fleet_wave.isnot(None), ApiKey.revoked.is_(False))
    if project_id:
        seats = seats.where(Enrolment.project_id == project_id)
        keys = keys.where(ApiKey.project_id == project_id)
    for row in db.scalars(seats).all():
        if row.wave:
            labels.add(row.wave)
    for row in db.scalars(keys).all():
        if row.fleet_wave:
            labels.add(row.fleet_wave)

    def order(w: str) -> int:
        return int(w[5:]) if w.startswith("wave-") and w[5:].isdigit() else -1

    return sorted(labels, key=lambda w: (order(w), w), reverse=True)


def revoke_expired_keys(db: Session, *, project_id: str) -> int:
    """Revoke credentials that have already expired.

    EXPIRED ONLY, and deliberately not "unused": a key minted five minutes ago for a machine
    nobody has set up yet has never been used, and sweeping on that signal would revoke an
    operator's own setup before they finished it. Expiry is unambiguous — the key is already
    dead and this only tidies the list.
    """
    from app.models import ApiKey

    now = datetime.now(timezone.utc)
    rows = [r for r in db.scalars(
        select(ApiKey).where(ApiKey.project_id == project_id,
                             ApiKey.revoked.is_(False),
                             ApiKey.expires_at.isnot(None))).all()
        if r.expires_at and (r.expires_at.replace(tzinfo=timezone.utc)
                             if r.expires_at.tzinfo is None else r.expires_at) <= now]
    from app.security.apikey import mark_revoked

    for r in rows:
        # A fixed expires_at passing is not idleness: nothing measured use here (GRPH-2780).
        mark_revoked(r, "expiry")
    db.commit()
    # GRPH-2632: a dead credential must not leave live GitHub tokens behind (owner decision 7).
    from app.services import drains as drains_svc

    for r in rows:
        drains_svc.revoke_github_tokens_for_key(db, r.id)
    return len(rows)


def next_wave(db: Session, project_id: str) -> str:
    """The next unused `wave-N` for this project.

    Computed SERVER-SIDE because the client got it wrong: the Fleet view hardcoded `wave-1`,
    so every wave since PRD-17 landed in one bucket — 19 seats and 15 keys deep by the time
    anyone noticed. End wave therefore always ended *everything*, and two waves could never
    run side by side. A number the UI has to remember to increment is a number that stays 1.

    Reads both tables: a wave owns seats now and owned keys before PRD-19, and reusing a label
    from either would let End wave reach back into a cohort somebody already finished with.
    """
    from app.models import ApiKey

    labels = set(db.scalars(
        select(Enrolment.wave).where(Enrolment.project_id == project_id)).all())
    labels |= set(db.scalars(
        select(ApiKey.fleet_wave).where(ApiKey.project_id == project_id)).all())
    highest = 0
    for label in labels:
        if label and label.startswith("wave-") and label[5:].isdigit():
            highest = max(highest, int(label[5:]))
    return f"wave-{highest + 1}"


def revoke_unused_seats(db: Session, *, project_id: str, wave: str | None = None) -> int:
    """Revoke seats nobody redeemed. Consumed ones are left alone — they are the record of
    which agent took what, and End wave is the thing that stops live sessions."""
    rows = [r for r in db.scalars(_wave_seats(project_id, wave)).all()
            if r.consumed_at is None]
    for r in rows:
        r.revoked = True
    db.commit()
    return len(rows)


def issue_wave(db: Session, *, project_id: str, roles: list[str], wave: str,
               issued_by: str | None = None) -> list[tuple[Enrolment, str]]:
    """One seat per entry, so `["worker", "worker"]` issues TWO.

    Repeats are the point rather than a quirk of the API: two agents sharing a seat share a
    session and cannot review each other, so a wave of two workers needs two codes.
    """
    return [issue_enrolment(db, project_id=project_id, role=r, wave=wave, issued_by=issued_by)
            for r in roles]


def _wave_seats(project_id: str | None, wave: str | None):
    """The seats a wave owns. ONE selector, used by both the preview and the act — two would
    let the confirm name a number the button then does not deliver."""
    stmt = select(Enrolment).where(Enrolment.revoked.is_(False))
    if wave:
        stmt = stmt.where(Enrolment.wave == wave)
    if project_id:
        stmt = stmt.where(Enrolment.project_id == project_id)
    return stmt


def end_wave(db: Session, *, project_id: str | None, wave: str | None = None) -> dict:
    """Revoke a wave's keys, release every lease and reservation it holds. A hard stop.

    **All of it, at once.** A half-ended wave — keys revoked but leases still held — is the
    genuinely confusing state: work that no living agent can finish, held by credentials that
    no longer authenticate, and nothing in the roster explaining why the queue is stuck.

    Only keys carrying a `fleet_wave` tag are touched. A hand-minted key is somebody's
    long-lived credential and revoking it would be a surprise this button never promised.
    """
    from app.models import ApiKey

    stmt = select(ApiKey).where(ApiKey.fleet_wave.isnot(None), ApiKey.revoked.is_(False))
    if wave:
        stmt = stmt.where(ApiKey.fleet_wave == wave)
    if project_id:
        stmt = stmt.where(ApiKey.project_id == project_id)
    keys = list(db.scalars(stmt).all())

    # The wave's SEATS (PRD-19 D-e). This is what makes a credential no longer need to be
    # per-wave: revoking the grant stops the agent, and the config keeps authenticating.
    seats = list(db.scalars(_wave_seats(project_id, wave)).all())

    agents = []
    for k in keys:
        agents.extend(db.scalars(select(Agent).where(Agent.api_key_id == k.id)).all())
    seat_ids = [s.id for s in seats]
    if seat_ids:
        for a in db.scalars(select(Agent).where(Agent.enrolment_id.in_(seat_ids))).all():
            if a not in agents:
                agents.append(a)

    released, reservations = [], 0
    cleared: list[tuple[Item, str]] = []
    for a in agents:
        for it in db.scalars(select(Item).where(Item.claimed_by == a.id)).all():
            holder = it.claimed_by
            it.claimed_by = None
            it.claimed_at = None
            it.assignee = ""
            if it.status == "in_progress":
                _release_to_open(db, it)
            released.append(it.id)
            cleared.append((it, holder))
        reservations += len(db.scalars(
            select(AreaReservation).where(AreaReservation.agent_id == a.id)).all())
        for row in db.scalars(
                select(AreaReservation).where(AreaReservation.agent_id == a.id)).all():
            db.delete(row)
        # An un-acked ROLE directive is simply dropped: nothing assumed it delivered, and the
        # role it named is moot now. The session_expired directive needs no seeding here — it
        # is derived from the seat, so revoking the seat below IS the notification.
        a.role_acked_at = a.role_assigned_at
    from app.security.apikey import mark_revoked

    for k in keys:
        # The wave ended; no person pressed Revoke on these rows (GRPH-2780).
        mark_revoked(k, "wave_ending")
    for s in seats:
        s.revoked = True
    db.commit()
    # GRPH-2632: revoke every GitHub token minted on the wave's credentials, so a lost host's
    # token dies with the credential rather than living out its hour (owner decision 7).
    from app.services import drains as drains_svc

    github_tokens_revoked = sum(
        drains_svc.revoke_github_tokens_for_key(db, k.id)["revoked"] for k in keys)
    _record_claim_release_events(db, cleared, "end_wave")
    return {"keys_revoked": len(keys), "seats_revoked": len(seats), "agents": len(agents),
            "leases_released": len(released), "reservations_released": reservations,
            "github_tokens_revoked": github_tokens_revoked}


def retire_wave(db: Session, *, minter_id: str, project_id: str | None,
                wave: str | None = None) -> dict:
    """A planner retires the seats IT minted. PRD-22 §6.

    Spin-up was agent-callable and spin-down was not, and that asymmetry fails in the
    direction that costs money: a fleet that can grow and cannot shrink. Mint, list and
    retire are one capability with one scope — `minted_by` — which is the provenance
    `mint_enrolment_as` already records.

    The containment argument is the one minting already makes: the capability is
    planner-only and a planner cannot build, so it has no authored work that revoking its
    own seats could launder.

    **Scope: seats this caller minted, and nothing else.** Not another planner's, and not
    API keys — `end_wave` revokes keys because a human is ending a whole wave; a planner
    never minted a key and retiring one would be a surprise it never promised. The human
    `end_wave` stays and stays broader; this is a scoped subset, not a replacement.

    **Effect: revoke those seats and release what agents on them hold, in one
    transaction.** A half-retired wave — seats dead, leases held — is the genuinely
    confusing state: work no living agent can finish, held by credentials that no longer
    authenticate, and nothing in the roster explaining why the queue is stuck.

    **It does not stop processes, and the return value refuses to imply otherwise.** The
    server has no process control; that is PRD-22's premise, not an omission. Termination
    follows because the planner then calls the supervisor's local `stop`, or the
    supervisor's backstop poll notices. So the result carries `agents_still_running` —
    agents on the retired seats that were seen within the presence TTL and are therefore
    probably still executing, right now, against seats that no longer authenticate.
    Without that number `{"seats_revoked": 4}` reads as "the wave is over", which is
    exactly the misreading that leaves four children building in the dark.
    """
    now = datetime.now(timezone.utc)
    stmt = select(Enrolment).where(Enrolment.minted_by == minter_id,
                                   Enrolment.revoked.is_(False))
    if project_id:
        stmt = stmt.where(Enrolment.project_id == project_id)
    if wave:
        stmt = stmt.where(Enrolment.wave == wave)
    seats = list(db.scalars(stmt).all())

    seat_ids = [s.id for s in seats]
    agents: list[Agent] = []
    if seat_ids:
        agents = list(db.scalars(select(Agent).where(Agent.enrolment_id.in_(seat_ids))).all())

    released, reservations = [], 0
    cleared: list[tuple[Item, str]] = []
    for a in agents:
        for it in db.scalars(select(Item).where(Item.claimed_by == a.id)).all():
            holder = it.claimed_by
            it.claimed_by = None
            it.claimed_at = None
            it.assignee = ""
            if it.status == "in_progress":
                _release_to_open(db, it)
            released.append(it.id)
            cleared.append((it, holder))
        for row in db.scalars(
                select(AreaReservation).where(AreaReservation.agent_id == a.id)).all():
            db.delete(row)
            reservations += 1
        # An un-acked role directive is moot once the seat is gone; the session_expired
        # directive is derived from the seat, so revoking it IS the notification.
        a.role_acked_at = a.role_assigned_at

    still_running = [a.id for a in agents
                     if presence_state(a, now=now) != "offline"]

    for seat in seats:
        seat.revoked = True
    db.commit()
    _record_claim_release_events(db, cleared, "retire_wave")

    return {
        "seats_revoked": len(seats),
        "agents": len(agents),
        "leases_released": len(released),
        "reservations_released": reservations,
        # Never omitted and never implied. An empty list means the supervisor has nothing
        # left to stop; a populated one means these processes are still going, and
        # retiring a seat did not and could not touch them.
        "agents_still_running": still_running,
        "stopped_no_processes": True,
    }


def end_wave_preview(db: Session, *, project_id: str | None, wave: str | None = None) -> dict:
    """What `end_wave` would destroy, so the confirm can name it before acting.

    A confirm that says "are you sure?" teaches people to click through it; one that says
    "revoke 4 keys, release 3 leases?" is a decision.
    """
    from app.models import ApiKey

    stmt = select(ApiKey).where(ApiKey.fleet_wave.isnot(None), ApiKey.revoked.is_(False))
    if wave:
        stmt = stmt.where(ApiKey.fleet_wave == wave)
    if project_id:
        stmt = stmt.where(ApiKey.project_id == project_id)
    keys = list(db.scalars(stmt).all())
    agent_ids = [a.id for k in keys
                 for a in db.scalars(select(Agent).where(Agent.api_key_id == k.id)).all()]
    leases = len(db.scalars(select(Item).where(Item.claimed_by.in_(agent_ids))).all()) \
        if agent_ids else 0
    reservations = len(db.scalars(
        select(AreaReservation).where(AreaReservation.agent_id.in_(agent_ids))).all()) \
        if agent_ids else 0
    return {"keys": len(keys), "seats": len(list(db.scalars(_wave_seats(project_id, wave)).all())),
            "agents": len(agent_ids), "leases": leases, "reservations": reservations}


def _live_reviewer_tools(db: Session, agents: list[Agent],
                         project_id: str | None) -> list[frozenset[str]]:
    """Tools declared by reviewers who could actually take an item in this project right now.

    Offline, quarantined, expired-seat and non-worker agents do not count. Counting them
    would let a dead declaration clear `needs_human`, which is the mark reading clean because
    somebody once registered with `gh` and then left.
    """
    out: list[frozenset[str]] = []
    candidates = [a for a in agents
                  if not (project_id and a.project_id != project_id)
                  and presence_state(a) not in ("offline", "quarantined")]
    # One read of the seats for every candidate, not `session_expired`'s `db.get` per agent:
    # the same test (a seat that is not `consumed`), without a statement per enrolled agent.
    seat_ids = {a.enrolment_id for a in candidates if a.enrolment_id}
    seats = ({e.id: e for e in db.scalars(
        select(Enrolment).where(Enrolment.id.in_(seat_ids))).all()} if seat_ids else {})
    for agent in candidates:
        seat = seats.get(agent.enrolment_id) if agent.enrolment_id else None
        if seat is not None and enrolment_state(seat) != "consumed":
            continue
        if agent.active_role not in ("worker", ALL_IN_ONE):
            continue
        out.append(declared_tools(agent.capabilities))
    return out


def _present_agents(db: Session, project_id: str | None) -> list[Agent]:
    """The agents `presence_state` could call present, read with a SQL bound (GRPH-2152).

    A superset of what `_live_reviewer_tools` keeps: it is cut at the presence TTL measured
    from a clock read BEFORE the one `presence_state` reads, so nothing it would keep is left
    out, and it still applies its own test to every row. Offline agents — almost all of a
    long-lived project's rows — are never built.
    """
    cut = datetime.now(timezone.utc) - timedelta(seconds=presence_ttl_seconds())
    stmt = select(Agent).where(Agent.last_seen_at >= cut)
    if project_id:
        stmt = stmt.where(Agent.project_id == project_id)
    return list(db.scalars(stmt.order_by(Agent.project_id, Agent.number)).all())


def review_queue(db: Session, project_id: str | None = None) -> list[dict]:
    """Items awaiting review, each carrying WHO BUILT IT.

    The ban is rendered as a negative on the item — "AGT-4 built it" — rather than as a list
    of who is eligible. The refusal belongs to the item, and stating it that way is what makes
    the invariant legible at a glance instead of something a reader has to reconstruct.
    """
    stmt = select(Item).where(Item.status == "review")
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    rows = list(db.scalars(stmt.order_by(Item.sort_order, Item.number)).all())
    # Only the agents a row names, plus the live candidates `_live_reviewer_tools` reads
    # (GRPH-2152). This used to build every Agent in the instance — 52,113 on the box — for a
    # queue of a few rows, which is most of why the Fleet page took ~15 s to paint.
    named = {i for it in rows for i in (it.built_by, it.review_claimed_by) if i}
    holders: dict[str, Agent] = {}
    for batch in _batches(sorted(named)):
        for a in db.scalars(select(Agent).where(Agent.id.in_(batch))).all():
            holders[a.id] = a
    labels = {a.id: (a.label or a.id) for a in holders.values()}
    live_tools: dict[str | None, list[frozenset[str]]] = {}
    out = []
    for it in rows:
        # ONE read of liveness, and every field below derives from it. Each field used to call
        # `review_claim_holder` for itself, which was three chances per row to disagree about the
        # same fact — and now that a hold can lapse on presence as well as on the clock, a row
        # that got it wrong would say "nobody is on this" about work somebody died holding.
        lapse = review_claim_lapse(it)
        holder = it.review_claimed_by if (lapse is None and it.review_claimed_by) else None
        # GRPH-1055. `clause_needs` is what the description declared. `needs_human` is true
        # when no live reviewer declared all of it — including a `human-only` clause, and a
        # `gh` clause while every child is shimmed off `gh`. Both are always present: an
        # absent key would read as "nobody looked", and an empty list is the true answer for
        # an ordinary item.
        needs = acceptance_needs(it.description or "")
        if it.project_id not in live_tools:
            live_tools[it.project_id] = _live_reviewer_tools(
                db, _present_agents(db, it.project_id), it.project_id)
        out.append({
            "id": it.id, "key": it.key, "title": it.title, "branch": it.branch,
            "built_by": it.built_by,
            "built_by_label": labels.get(it.built_by) if it.built_by else None,
            # WHO IS ON IT NOW. Items in this queue are `review`, so `reviewed_by` is empty here by
            # definition — the verdict is written at sign-off, which is when the item leaves. The
            # queue's question is "is somebody already looking at this", and after the split
            # (GRPH-395) that is the live claim, not the verdict.
            "reviewed_by": holder,
            # Taken this many times WITHOUT a verdict (GRPH-771).
            "review_takes": it.review_takes or 0,
            # HOW LONG the LIVE claim has run. Null when nothing holds it — "held for 0s" next to
            # an item nobody has opened is a worse lie than saying nothing.
            "held_for_seconds": (int((datetime.now(timezone.utc) - _aware(it.review_claimed_at)).total_seconds())
                                 if holder and it.review_claimed_at else None),
            # Derived from the LIVE HOLD, never from whether the agent has heartbeat since it
            # claimed — the queue and the heartbeat path must not answer the same question two
            # different ways.
            "holder_state": (holder_presence(holders[holder]) if holder and holder in holders
                             # A hold that lapsed ON PRESENCE still names the state that lapsed it
                             # (GRPH-991). `reviewed_by` is null on this row and null for an item
                             # nobody ever took, and those are not the same claim — dropping the
                             # state as well would render a crashed reviewer as an empty queue,
                             # which is the absence reading as clean in the one place an operator
                             # looks. An age lapse renders nothing here: the clock working as
                             # designed is not an agent's state.
                             else (lapse if lapse in REVIEW_LAPSE_PRESENCE else None)),
            # ...and WHO held it, so a lapsed row is not a state with no author. Mutually
            # exclusive with `reviewed_by` by construction, which is what lets a reader tell
            # "free, nobody has opened it" from "free, its reviewer is gone" at a glance.
            "lapsed_holder": it.review_claimed_by if (lapse is not None and it.review_claimed_by) else None,
            "clause_needs": sorted(needs),
            "needs_human": bool(needs) and not any(needs <= have for have in live_tools[it.project_id]),
        })
    return out


def review_siblings(db: Session, project_id: str | None = None) -> dict:
    """What builds beside a review, and which reviews wait on a conflicted rebase (GRPH-2844).

    `building`: items being built on a file an item in review also declares, one row per
    pair, with the files (P143 "Telemetry"). Since GRPH-2841 a review stops no such build, so
    the pair is work that will be rebased when the review merges. Paths compare by the rule
    the partition uses (`areas_collide`), without the project's shared files.
    `undeclared`: items in either state with no touchpoint. Whether they share a file is not
    known, so they are named: an empty `building` beside them is not "nothing overlaps".
    `rechecks`: items in review whose last conflicted rebase no sign-off has answered yet
    (`recheck_brief`), with the hunks. `recheck_only` False means no sign-off attests the
    head the rebase started from, so that review is a full one.
    """
    from app.services import rule_toggles

    stmt = select(Item).where(Item.status.in_(("in_progress", "review")))
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    rows = list(db.scalars(stmt.order_by(Item.sort_order, Item.number)).all())
    shared = {p: rule_toggles.shared_file_patterns(db, p) for p in {r.project_id for r in rows}}
    reviews = [r for r in rows if r.status == "review"]
    building = []
    for it in rows:
        if it.status != "in_progress":
            continue
        for other in reviews:
            if other.project_id != it.project_id or (
                    it.repo and other.repo and it.repo != other.repo):
                continue
            files = areas_collide(list(it.touchpoints or []), list(other.touchpoints or []),
                                  shared=shared[it.project_id])
            if files:
                building.append({"id": it.id, "key": it.key, "title": it.title,
                                 "builder": it.claimed_by or None,
                                 "review_id": other.id, "review_key": other.key,
                                 "files": sorted(set(files))})
    rechecks = []
    for it in reviews:
        brief = recheck_brief(it)
        if brief is None:
            continue
        rechecks.append({"id": it.id, "key": it.key, "title": it.title,
                         "commit": brief["commit"], "recheck_only": brief["recheck_only"],
                         "hunks": [items_svc.hunk_label(h) for h in brief["hunks"]]})
    return {"building": building, "rechecks": rechecks,
            "undeclared": [it.key for it in rows if not it.touchpoints]}


def cluster_board(db: Session, project_id: str | None = None) -> list[dict]:
    """Clusters with who holds them and — for a held-back one — WHY.

    "Collides with `backend/app/models/`, queued until AGT-2 releases" is the difference
    between a human trusting the divvy and overriding it. Without the reason a queued cluster
    looks like the fleet being stuck.
    """
    from app.services import collision as collision_svc

    taken = active_reservations(db, project_id)
    holders: dict[str, str] = {}
    for r in taken:
        holders.setdefault(_normalise_area(r.area), r.agent_id)

    out = []
    clusters = collision_svc.clusters_for_project(db, project_id)
    wanted = {i for c in clusters for i in (c.get("items") or [])}
    by_id = ({i.id: i for i in db.scalars(select(Item).where(Item.id.in_(wanted))).all()}
             if wanted else {})
    for c in clusters:
        areas = c.get("areas") or []
        blocking = [(a, holders[k]) for a in areas
                    if (k := _normalise_area(a)) in holders]
        rows = [by_id.get(i) for i in (c.get("items") or [])]
        out.append({
            "items": [r.key for r in rows if r is not None],
            "areas": areas,
            "predicted": bool(c.get("predicted")),
            "held_by": blocking[0][1] if blocking else None,
            "blocked_on": blocking[0][0] if blocking else None,
        })
    return out


# ---- D6: allocation, and the directive downlink ---------------------------------------------

def propose_allocation(db: Session, project_id: str | None = None, *,
                       lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict:
    """What the fleet SHOULD look like, given who is here and what is ready.

    **The server proposes; the planner commits.** Nothing here writes a role — whether the
    planner is a human clicking Apply or an orchestrator agent calling `assign_role`, both go
    through the same commit path. A proposal that assigned itself would make the Fleet view's
    diff a formality and take the decision away from the only actor positioned to weigh it.

    The shape of the answer, and the reasoning that fixes it:

    - **One worker per free cluster, never more.** A fourth worker with no non-colliding
      cluster is not a worker — it is an agent that will be refused by the divvy every time it
      asks. S3 merged reviewer into worker, so surplus agents beyond the free clusters become
      workers that pull from the review queue — the place the fleet is actually short.
    - Offline and quarantined agents are not allocated. They cannot act, and counting them
      produces a plan whose arithmetic is right and whose fleet does not exist.
    """
    from app.services import collision as collision_svc

    # Offline agents are cut in SQL, not built and then dropped (GRPH-2319).
    now = datetime.now(timezone.utc)
    roster = [a for a in list_agents(db, project_id, lease_seconds=lease_seconds, now=now,
                                     where=present_clause(db, now=now,
                                                          lease_seconds=lease_seconds))
              if a["state"] not in ("offline", "quarantined")]
    reserved = {_normalise_area(r.area) for r in active_reservations(db, project_id)}
    free_clusters = [
        c for c in collision_svc.clusters_for_project(db, project_id)
        if not any(_normalise_area(a) in reserved for a in (c.get("areas") or []))
    ]

    n = len(roster)
    if n == 0:
        return {"workers": 0, "reviewers": 0, "mapping": [], "rationale":
                "no agents online — nothing to allocate"}

    # AGENTS ON A SINGLE-POSTURE CREDENTIAL CANNOT BE RE-TASKED — `assign_role` refuses them,
    # because the posture is a property of the credential rather than a role ceiling. Proposing
    # a reviewer among them is a plan that can never be committed: the Fleet view would offer
    # an Apply the server is structurally required to refuse.
    #
    # The narrow condition is the POSTURE, not the all-in-one role. An agent that resolved to
    # all-in-one merely because its credential was unnarrowed and it stated no preference IS
    # re-taskable, and the ordinary allocation below is both committable and better for it.
    #
    # Nor do they need a reviewer proposed: an all-in-one agent files into the review pool and
    # pulls from it like every other posture, and both independence gates already govern the
    # outcome, so N of them review each other. What they need is a cluster each.
    single = [a for a in roster if a["credential_posture"] == POSTURE_SINGLE]
    if single and len(single) == n:
        mapping = [{"agent": a["id"], "role": ALL_IN_ONE,
                    "cluster": (free_clusters[i]["items"] if i < len(free_clusters) else [])}
                   for i, a in enumerate(roster)]
        return {
            "workers": n, "reviewers": 0, "mapping": mapping,
            "rationale": (
                f"{n} all-in-one agent(s) and {len(free_clusters)} free cluster(s): each takes "
                "a cluster. " + ("They review each other — an all-in-one agent files into the "
                                 "review pool and pulls from it, and cannot pass its own work."
                                 if n > 1 else
                                 "One agent has nobody to review for, so review is the human's "
                                 "— or the project owner turns on self-review.")
            ),
        }
    if n == 1:
        # One agent reviews nothing, so make it a worker and say why rather than proposing a
        # reviewer that would idle the only pair of hands in the room.
        return {"workers": 1, "reviewers": 0,
                "mapping": [{"agent": roster[0]["id"], "role": "worker",
                             "cluster": (free_clusters[0]["items"] if free_clusters else [])}],
                "rationale": "one agent: nobody to review for, so it works"}

    # S3: every agent is a worker. Surplus agents beyond the free clusters pull from the
    # review queue — the place the fleet is actually short — rather than idling as a
    # separate "reviewer" role that no longer exists.
    want_with_cluster = min(len(free_clusters), n) if free_clusters else 0
    # PRD-62 S4: the entitlement axis, after tier and matrix score. Agents whose entitlement
    # has no headroom (or would leave no reviewer vendor) are not handed a cluster first.
    from app.services import routing as routing_svc
    axis = routing_svc.axis(db, project_id, [a["id"] for a in roster])
    roster = sorted(roster, key=lambda a: bool(axis[a["id"]]) and axis[a["id"]]["entitlement_id"] is None)
    mapping = []
    for i, agent in enumerate(roster):
        row = {"agent": agent["id"], "role": "worker",
               "cluster": free_clusters[i]["items"] if i < want_with_cluster else []}
        if axis[agent["id"]] is not None:
            row["entitlement"] = axis[agent["id"]]
        mapping.append(row)
    return {
        "workers": n,
        "reviewers": 0,
        "mapping": mapping,
        "rationale": (
            f"{len(free_clusters)} free cluster(s) for {n} agent(s): "
            f"{want_with_cluster} worker(s) with a cluster, "
            f"{n - want_with_cluster} pulling from the review queue."
        ),
    }


def assign_role(db: Session, *, agent_id: str, role: str, reason: str = "") -> Agent:
    """Commit a role change. It takes effect on the agent's NEXT POLL, not on a reconnect.

    `role_assigned_at > role_acked_at` is the whole mechanism — no queue table, because the
    comparison IS the outbox and a table would be a second place for the same fact to live.

    **At most one outstanding directive per agent, ever.** Re-assigning before the first was
    collected simply overwrites it: the agent needs to know what its role is NOW, and
    delivering a superseded instruction first would have it adopt a role the planner has
    already changed its mind about.
    """
    from app.models import ApiKey
    from app.security import authz

    agent = db.get(Agent, agent_id)
    if agent is None:
        raise ValueError(f"unknown agent: {agent_id}")
    if role not in ROLES + (ALL_IN_ONE,):
        raise ValueError(
            f"unknown role: {role!r}; valid roles are {', '.join(ROLES)}")
    key = db.get(ApiKey, agent.api_key_id) if agent.api_key_id else None
    if key is not None and role != ALL_IN_ONE and is_single_posture(key):
        # The same narrowing that `register_agent` refuses, arriving through the other door.
        # Fixing only the registration path would leave a planner able to demote a deliberately
        # single-agent credential into a role that cannot finish its own work.
        raise authz.Forbidden(
            f"{agent_id} authenticates with an all-in-one credential, which is a posture "
            f"rather than a role ceiling; it cannot be re-tasked to {role!r}",
            hint="mint a role-narrowed credential in the Fleet view for a fleet agent")
    if key is not None and role != ALL_IN_ONE and role not in eligible_roles(key):
        # The credential is the ceiling and a directive cannot climb past it. Otherwise the
        # planner could issue a role the agent will be refused for on every call — a fleet
        # arguing with itself while both halves believe they are right.
        raise authz.Forbidden(
            f"{agent_id} authenticates with a key eligible for "
            f"{', '.join(eligible_roles(key))}; {role!r} is not among them",
            # The old hint said "mint a credential for that role", which is true and does not
            # finish the job: the ceiling belongs to the key this agent is ALREADY holding,
            # so a new key changes nothing until the agent is running on it. Saying so is the
            # difference between a next step and a wall with a sign on it (GRPH-780).
            hint=(f"a role change cannot climb past the credential the agent already holds. "
                  f"Mint a key permitting both roles — Fleet view, or `gban keys mint --role "
                  f"{eligible_roles(key)[0] if eligible_roles(key) else 'worker'} --role "
                  f"{role}` — and register the agent on it."))
    agent.active_role = role
    agent.role_assigned_at = datetime.now(timezone.utc)
    caps = dict(agent.capabilities or {})
    caps["directive_reason"] = reason
    agent.capabilities = caps
    db.commit()
    db.refresh(agent)
    return agent


def pending_directive(agent: Agent, *, expired: bool = False) -> dict | None:
    """The directive an agent has not yet collected, or None.

    Derived from the two timestamps rather than stored as a flag, so there is no state to
    leave set after delivery — and no way for the roster and the outbox to disagree.
    """
    if agent is None:
        return None
    if expired:
        # Checked FIRST: an agent whose seat is gone does not care what role it was last
        # assigned. Rides the existing outbox rather than a new channel — the whole point of
        # D6 was that intent travels on whatever the agent polls next.
        #
        # **And unlike a role change, this one REPEATS, deliberately.** A role change is an
        # EVENT and redelivering it would have an agent re-adopt a role it already holds. An
        # expired session is a STATE: it stays true until the agent re-enrols, so every poll
        # should keep saying so. Acking it would leave a stuck agent hearing nothing while
        # every role-gated call it makes is refused.
        return {
            "type": "session_expired",
            "role": None,
            "reason": "the wave ended, or your seat was revoked",
            "next": "call register_agent with a fresh enrolment_code from the Fleet view",
        }
    if agent.role_assigned_at is None:
        return None
    assigned, acked = agent.role_assigned_at, agent.role_acked_at
    if assigned.tzinfo is None:
        assigned = assigned.replace(tzinfo=timezone.utc)
    if acked is not None and acked.tzinfo is None:
        acked = acked.replace(tzinfo=timezone.utc)
    if acked is not None and acked >= assigned:
        return None
    reason = (agent.capabilities or {}).get("directive_reason") or ""
    return {
        "type": "role_change",
        # Pre-merge "reviewer" resolves to "worker" on read (S3 D-b).
        "role": _resolve_stored_role(agent.active_role),
        "reason": reason,
        # The machine-readable next step, so an agent adopts the role without parsing prose.
        "next": _directive_next(agent.active_role),
    }


def _directive_next(role: str) -> str:
    # A pre-merge reviewer resolves to worker (S3 D-b).
    role = _resolve_stored_role(role)
    if role == "planner":
        return "call propose_allocation — you no longer claim work yourself"
    return "call claim_cluster — you are working again"


def collect_directive(db: Session, agent_id: str | None) -> dict | None:
    """Take the outstanding directive and ACK it in the same breath.

    Acked on delivery rather than on the agent's next call, because a second round trip to
    confirm is a round trip that can be lost — and a directive redelivered forever is worse
    than one delivered once, since the agent would keep re-adopting a role it already holds.
    """
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    expired = session_expired(db, agent)
    directive = pending_directive(agent, expired=expired)
    if directive is None and not expired:
        # The touchpoint gate refused this agent's branch a PR (GRPH-1591).
        gate = _take_gate_directive(db, agent)
        if gate is not None:
            return gate
    if directive is None:
        # A human answered a question this agent asked (GRPH-1137). Delivered once, after any
        # role change, which is the more urgent fact.
        from app.services import waits as waits_svc

        answered = waits_svc.answer_directive(db, agent_id)
        if answered is not None:
            return answered
        # A PRD link request or thread message pending for a PRD this agent works (GRPH-P104 S3).
        from app.services import link_delivery

        return link_delivery.link_directive(db, agent_id)
    agent.role_acked_at = datetime.now(timezone.utc)
    db.commit()
    return directive


# ---- D7: the long-poll ------------------------------------------------------------------------

# The ceiling on a park. Bounded because an unbounded block is a connection an operator cannot
# reason about and a client cannot distinguish from a hang. 60s is also roughly where an edge
# proxy starts closing idle requests, so a longer park would be severed rather than answered.
MAX_WAIT_SECONDS = 60
POLL_INTERVAL_SECONDS = 1.0


def park(db: Session, attempt, *, agent_id: str | None = None,
         wait_seconds: int | None = None, sleep=None):
    """Retry `attempt(db)` until it yields something, a directive arrives, or time runs out.

    Returns whatever `attempt` returned, or None on timeout. The whole value is in what it
    replaces: a worker spinning `claim_next` every five seconds costs twelve tool calls a
    minute and twelve manifests' worth of attention to notice nothing changed.

    **No transaction is held while parked.** `db.rollback()` before each sleep returns the
    connection to the pool, so a fleet of parked agents does not consume the pool by sitting
    still — which is the failure that would make this feature worse than the spinning it
    replaces, and it would only show up under load.

    **An outstanding directive wakes the park early.** A re-tasked agent that stayed parked
    for its full minute would keep working the old role for that minute, and the whole promise
    of D6 is that reassignment lands on the next poll. The directive is DETECTED here and
    collected by the response envelope, so it is still acked exactly once.
    """
    sleep = sleep or time.sleep
    wait = max(0, min(int(wait_seconds or 0), MAX_WAIT_SECONDS))
    deadline = time.monotonic() + wait
    slept = 0.0
    while True:
        result = attempt(db)
        if result is not None:
            return result
        if agent_id:
            parked = db.get(Agent, agent_id)
            if (pending_directive(parked) is not None
                    or (parked is not None and (parked.capabilities or {}).get(GATE_DIRECTIVES))):
                return None
        # Bounded by BOTH the wall clock and the time actually slept. Wall alone is correct in
        # production and a trap under test: an injected no-op `sleep` never advances it, so the
        # loop spins hot for the full minute — which is how this arrived, as an 84-second test
        # run. Counting the sleeps means the bound holds whether or not they really happen.
        remaining = min(deadline - time.monotonic(), wait - slept)
        if remaining <= 0:
            return None
        # Release the connection BEFORE sleeping, not after waking.
        db.rollback()
        interval = min(POLL_INTERVAL_SECONDS, remaining)
        slept += interval
        sleep(interval)


# ---- observations: facts only the supervisor knows (GRPH-975) ---------------------------------


#: What this route records today. `lease` (GRPH-1116) is a keep-alive on this same
#: route, not a new one: the supervisor's client may not call `heartbeat`. `pushed_head`
#: (GRPH-973) is still later — named so a post of it is a 422 that says so, not a silent
#: no-op and not a second route somebody adds beside this one. GRPH-1236 adds two:
#: `merged_trunk` (the trunk was merged into the branch before it was proposed) and
#: `behind_conflict`, the one kind that also moves the item (`_send_back_behind`).
#: GRPH-1591 adds `undeclared_held`: the touchpoint gate refused the PR, so a `review` item
#: goes back to `in_progress` for its builder, with a directive naming the files.
#: GRPH-1891 adds `unpushed`: the drain found a review item's branch only in its own clone
#: and could not push it. Not `withheld`, whose note says the branch WAS pushed.
#: GRPH-1021 adds `build_outcome`: what the child left at reap, posted for every reaped item
#: so the three endings — committed, built-and-stranded, nothing built — are told apart
#: on the item itself. The reap disposition (`only_credential`, `salvaged`) stays the
#: wave's bookkeeping and keeps its meaning; this is the fact that reaches the ITEM.
#: GRPH-2479 adds `moved`: the remote refused the item's branch because the name carries
#: another item's commits, so the supervisor pushed the tip under a free name. The one
#: kind that re-points `item.branch`: the PR, the review and the CI attestation all read
#: that field, and left on the old name they would read the other item's work.
#: GRPH-2839 adds two for a block: `block_held` (it reached `review` with a piece unfinished,
#: and goes back to `in_progress` as `undeclared_held` does) and `block_pieces` (the commits
#: that delivered each piece, for its reviewer).
OBSERVATION_KINDS = ("cut_from", "pr_opened", "salvage", "withheld", "merged_trunk",
                     "behind_conflict", "undeclared_warned", "undeclared_held",
                     "rule_would_have", "unpushed", "build_outcome", "moved",
                     "changed_symbols", "block_held", "block_pieces")

#: The prefix of a `moved` note (GRPH-2479), followed by the new branch in backticks.
BRANCH_MOVED_MARKER = "gbfleet: branch moved to "

#: The prefix of every `build_outcome` note (GRPH-1021), followed by one of
#: `BUILD_OUTCOMES`. A reader finds the outcome by this marker, not by the prose after it.
BUILD_OUTCOME_MARKER = "gbfleet: build outcome: "

#: `committed` — the branch carries a commit beyond its base and the child left the tree
#: clean. `stranded` — the child exited on a dirty tree: it wrote work and never committed
#: it (salvaged onto a branch nobody proposes, or left in the tree). `nothing` — no commit
#: beyond the base and nothing left in the tree.
BUILD_OUTCOMES = ("committed", "stranded", "nothing")
OBSERVATION_LATER = ("pushed_head",)

_CUT_BASE = re.compile(r"^[0-9a-f]{7,40}$")


class ObservationError(Exception):
    """A refused observation. `status` is the HTTP status the route returns."""

    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


def _supervisor_wave_key(api_key) -> bool:
    """A credential that cuts trees: a fleet wave key, or the project key `gban setup` mints.

    `planner` in `eligible_roles` is the ceiling. A worker-only key fails it. An empty
    roles list resolves to every role, and that is what `gban setup` stores — the mint
    posts `project_id`, `expires_in_days=None` and the fleet and prd tiers, and never
    writes `roles`. Requiring a stored `["planner", "worker"]` would refuse the caller
    this route exists for. An all-in-one fleet key passes the same way.

    `fleet_wave` empty used to mean "hand-minted, refuse". That tag is how End wave finds
    keys it issued. The setup key is hand-minted on purpose: project-scoped, non-expiring,
    never swept, and the process that minted the seats. An unscoped key still fails here.
    It has no project to bind the minted-by check to, and a wave label is not a project
    boundary (GRPH-975). Which item the key may write about is `_wave_cut_item`. A setup
    key has no wave string, so it matches only through the minted-by branch.

    The children hold the same key material. The scope check below is what stops one of
    them writing about an item this key's seats did not cut.
    """
    if "planner" not in eligible_roles(api_key):
        return False
    if (getattr(api_key, "fleet_wave", None) or "").strip():
        return True
    return bool(getattr(api_key, "project_id", None))


def _minter_keys(db: Session, seats) -> dict[str, "ApiKey | None"]:
    """The credential each seat's minting agent registered on, by agent id."""
    from app.models import ApiKey

    ids = {s.minted_by for s in seats if s.minted_by}
    if not ids:
        return {}
    agents = list(db.scalars(select(Agent).where(Agent.id.in_(ids))).all())
    key_ids = {a.api_key_id for a in agents if a.api_key_id}
    keys = ({k.id: k for k in db.scalars(select(ApiKey).where(ApiKey.id.in_(key_ids))).all()}
            if key_ids else {})
    return {a.id: keys.get(a.api_key_id) for a in agents}


def _seat_user(seat, minters: dict) -> str | None:
    """The user a seat was issued for: the minting agent's key owner, or the human issuer."""
    if seat.minted_by:
        k = minters.get(seat.minted_by)
        return k.user_id if k is not None else None
    return seat.issued_by


def _key_supervises_seat(api_key, seat, minters: dict) -> bool:
    """Whether this supervisor credential may record observations about `seat`'s work.

    Either the seat's wave string is the key's wave, or the agent that minted it
    authenticated with this very key; and a project-scoped key only ever matches a seat in
    its own project. Deliberately NOT "any key of the same user": the children of a wave
    hold its key, and that rule would let one plant a base on an item another wave cut.
    A same-user seat this key cannot record is caught before a child spawns instead, by
    `check_seats` (GRPH-1648), which names the key to run on.
    """
    key_project = getattr(api_key, "project_id", None)
    if key_project and key_project != seat.project_id:
        return False
    fleet_wave = (getattr(api_key, "fleet_wave", None) or "").strip()
    if seat.wave and fleet_wave and seat.wave == fleet_wave:
        return True
    key_id = getattr(api_key, "id", None)
    minter_key = minters.get(seat.minted_by) if seat.minted_by else None
    return bool(key_id and minter_key is not None and minter_key.id == key_id)


def _wave_cut_item(db: Session, api_key, item: Item) -> bool:
    """Whether a seat from this credential's wave is how this item got a tree.

    The CLI's `--wave` and `ApiKey.fleet_wave` are different strings in production (the
    flag defaults to `wave`, the minted key stores `wave-1`). Matching only those two
    would leave the route refusing the one caller it exists for. A seat counts when it
    is bound to the item, or its `consumed_by` is the item's claimer or author — the
    second is how a cluster sibling is covered at PR and salvage time, after the child
    has claimed — AND `_key_supervises_seat` says this key may write about it. Revoked
    seats still count: a late receipt is the case the route is for, and a revoke must
    not erase the base.

    A project-scoped key only matches a seat in its own project. `next_wave` restarts
    at `wave-1` in every project, and `can_write` is the user's membership, so the wave
    string alone would let project A's planner plant a base on an item project B's
    first wave cut. An unscoped key has no project to compare and stays on the checks
    below.
    """
    key_project = getattr(api_key, "project_id", None)
    if key_project and key_project != item.project_id:
        return False
    holders = [h for h in (item.claimed_by, item.built_by) if h]
    bound = [Enrolment.item_id == item.id]
    if holders:
        bound.append(Enrolment.consumed_by.in_(holders))
    seats = list(db.scalars(
        select(Enrolment).where(Enrolment.project_id == item.project_id, or_(*bound))
    ).all())
    if not seats:
        return False
    minters = _minter_keys(db, seats)
    return any(_key_supervises_seat(api_key, seat, minters) for seat in seats)


def _item_drain_id(db: Session, item: Item) -> str | None:
    """The drain that covers this item's PRD or line, or None when it is in none.

    A PRD or a line is UNIQUE to one drain (`DrainScope`), so this is one identity, not a
    search across every drain of the project.
    """
    from app.models import DrainScope

    if item.prd_id:
        found = db.scalar(select(DrainScope.drain_id).where(DrainScope.prd_id == item.prd_id))
        if found:
            return found
    if item.line_id:
        return db.scalar(select(DrainScope.drain_id).where(DrainScope.line_id == item.line_id))
    return None


def _key_hosts_drain(db: Session, api_key, drain_id: str) -> bool:
    """Whether an agent registered on this key has declared as a host of `drain_id`."""
    from app.models import DrainHost

    key_id = getattr(api_key, "id", None)
    if not key_id or not drain_id:
        return False
    host_agents = list(db.scalars(
        select(DrainHost.agent_id).where(DrainHost.drain_id == drain_id)).all())
    if not host_agents:
        return False
    return db.scalar(select(Agent.id).where(
        Agent.id.in_(host_agents), Agent.api_key_id == key_id).limit(1)) is not None


def _drain_may_record_pr(db: Session, api_key, item: Item) -> bool:
    """A later wave of the same drain may record `pr_opened` (GRPH-3741).

    `_key_supervises_seat` stays the seat rule: a numbered wave label is not a drain.
    The recorded identity is the drain host row the supervisor already posts. Only
    `pr_opened` uses this path, so a later wave still cannot plant `cut_from` on an
    item another wave cut, and `harness.watcher_attempts` is unchanged.
    """
    key_project = getattr(api_key, "project_id", None)
    if key_project and key_project != item.project_id:
        return False
    drain_id = _item_drain_id(db, item)
    return bool(drain_id and _key_hosts_drain(db, api_key, drain_id))


SETUP_KEY_FIX = ("run the planner, and `gbfleet up`/`until`, on the project-scoped key "
                 "`gban setup` mints")


def check_seats(db: Session, api_key, codes: Sequence[str]) -> dict:
    """Can this supervisor credential record observations for each of these seats? (GRPH-1648)

    The start-up check `gbfleet up` and `until` run before spawning a child. Read-only.
    A seat this KEY cannot see — an unknown code, another user's seat, a project the user
    cannot write, a project outside the key's own (`authz.key_readable_ids`) — answers
    `unknown seat`, the same for all four, so the check is no better a probe than the 404
    it replaces. The person's grant is not the key's: a key made for one project learns
    nothing of a seat in another, not its fragment, its minter or its project. A seat of
    the same user inside the key's reach is explained: who minted it, on what kind of key,
    and which key to run on instead. A key that supervises the seat but has no `write`
    scope is told so, because every observation it posts would be refused.
    """
    from app.security import authz

    rows: list[tuple[str, Enrolment | None]] = []
    for code in codes:
        c = (code or "").strip()
        if not c:
            continue
        rows.append((c, db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(c)))))
    minters = _minter_keys(db, [r for _, r in rows if r is not None])
    user = getattr(api_key, "user_id", None)
    readable = set(authz.key_readable_ids(db, api_key))
    writable = set(authz.key_writable_ids(db, api_key))
    out: list[dict] = []
    for index, (_code, seat) in enumerate(rows):
        # The index in the list sent, and the display fragment: never the code itself, which
        # is a bearer token for as long as the seat lives.
        if (seat is None or seat.project_id not in readable
                or _seat_user(seat, minters) != user
                or not authz.can_write(db, user, seat.project_id)):
            out.append({"index": index, "seat": "", "ok": False, "reason": "unknown seat"})
            continue
        shown = {"index": index, "seat": seat.code_prefix}
        if _key_supervises_seat(api_key, seat, minters):
            if seat.project_id not in writable:
                out.append({**shown, "ok": False, "minted_by": seat.minted_by,
                            "reason": "this key has no `write` scope, so it cannot record "
                                      "the seat's work; run gbfleet on a key that has it"})
                continue
            out.append({**shown, "ok": True, "minted_by": seat.minted_by})
            continue
        minter_key = minters.get(seat.minted_by) if seat.minted_by else None
        who = f"agent {seat.minted_by}" if seat.minted_by else "the Fleet view"
        if minter_key is not None and not minter_key.project_id:
            why = (f"the seat was minted by {who} on an UNSCOPED key ({minter_key.prefix}), "
                   f"which can never supervise its own seats, so no key can record this "
                   f"wave; {SETUP_KEY_FIX}, and mint the seats again from there")
        elif minter_key is not None:
            why = (f"the seat was minted by {who} on another key ({minter_key.name}, "
                   f"{minter_key.prefix}); run gbfleet on that key")
        else:
            why = (f"the seat was issued by {who} for wave {seat.wave or '(none)'}, and this "
                   f"key is not that wave's key; run gbfleet on the key minted for it")
        out.append({**shown, "ok": False, "minted_by": seat.minted_by, "reason": why})
    return {"kind": "seats", "checked": out, "ok": all(r["ok"] for r in out)}


def _review_seat_check(db: Session, api_key, codes: Sequence[str]) -> dict:
    """`check_seats` for a review-seat key (GRPH-3087): its own seat is ok, any other
    code answers `unknown seat`, the same as a code nobody minted."""
    out: list[dict] = []
    for index, code in enumerate(c.strip() for c in codes if (c or "").strip()):
        seat = db.scalar(select(Enrolment).where(Enrolment.code_hash == _hash_code(code)))
        if seat is not None and seat.id == api_key.review_seat_id:
            out.append({"index": index, "seat": seat.code_prefix, "ok": True,
                        "minted_by": seat.minted_by})
        else:
            out.append({"index": index, "seat": "", "ok": False, "reason": "unknown seat"})
    return {"kind": "seats", "checked": out, "ok": all(r["ok"] for r in out)}


def seat_supervision_warning(api_key) -> str | None:
    """Why no supervisor will be able to record this key's seats, or None (GRPH-1648).

    Returned beside the code by `mint_enrolment` and `delegate(seat=true)`. Not a refusal:
    the seat still works for the child. But a seat is recorded only by its minter's key or
    its wave's key, and this key fails the supervisor gate, so every base, lease and PR
    receipt for it would be lost. `gbfleet up`/`until` refuse such seats at start-up.
    """
    if "planner" not in eligible_roles(api_key):
        problem = "this key has no planner role"
    elif not (getattr(api_key, "project_id", None)
              or (getattr(api_key, "fleet_wave", None) or "").strip()):
        problem = "this key is unscoped (it spans several projects)"
    else:
        return None
    return (f"{problem}, so no supervisor can record observations (base, lease, PR) for the "
            f"seats it mints, and `gbfleet up`/`until` will refuse them at start-up. Fix: "
            f"{SETUP_KEY_FIX}, and mint the seats there")


def _build_outcome_receipt(*, branch: str, commit: str | None, outcome: str | None,
                           reason: str | None) -> dict:
    """The note naming what a reaped child left behind (GRPH-1021).

    Three endings used to read the same from the item: built and committed, built and
    never committed (salvaged onto a branch nobody proposes), and nothing built at all.
    The outcome word comes straight after `BUILD_OUTCOME_MARKER` so it is read, not
    inferred from the presence or absence of some other note.
    """
    named = (outcome or "").strip()
    if named not in BUILD_OUTCOMES:
        raise ObservationError(
            422, f"build_outcome names one of {', '.join(BUILD_OUTCOMES)}")
    short = (commit or "").strip()[:12]
    at = f" `{short}`" if short else ""
    if named == "committed":
        detail = f"the child committed its work onto `{branch}`{at}"
    elif named == "stranded":
        detail = (f"the child exited on a dirty tree; its uncommitted work is on `{branch}`"
                  f"{at} and is not proposed as a PR")
    else:
        detail = f"`{branch}` carries no commit beyond its base and the tree held no work"
    why = (reason or "").strip()
    if why:
        detail += f" ({why})"
    if named == "committed":
        detail += _head_tail(commit)
    return {"kind": "note", "detail": f"{BUILD_OUTCOME_MARKER}{named} — {detail}"}


def _head_tail(commit: str | None) -> str:
    """`; gbfleet: head is <sha>` for a well-formed sha, else nothing (GRPH-2429).

    Only a `committed` build and a trunk merge carry it. A stranded build's commit is a
    salvage nobody proposes, and naming it a head would let a reviewer attest it.
    """
    sha = (commit or "").strip().lower()
    return f"; {items_svc.HEAD_MARKER}{sha}" if _CUT_BASE.fullmatch(sha) else ""


def _changed_symbol_paths(reason: str | None) -> list[str]:
    """Non-empty lines of a `changed_symbols` reason, in order, duplicates dropped."""
    out: list[str] = []
    seen: set[str] = set()
    for line in (reason or "").splitlines():
        path = line.strip()
        if path and path not in seen:
            seen.add(path)
            out.append(path)
    return out


def _observation_receipt(kind: str, *, branch: str, base: str | None, url: str | None,
                         commit: str | None, reason: str | None,
                         outcome: str | None = None) -> dict:
    """The note or url receipt, composed here so the caller cannot supply one.

    A child holding the wave key could otherwise post an attestation-shaped receipt.
    The bytes of the cut-from note match what `_record_cut_from` used to send, because
    `cut_from_commits` reads that prose and nothing else.
    """
    if kind == "cut_from":
        sha = (base or "").strip()
        if not _CUT_BASE.fullmatch(sha):
            raise ObservationError(
                422, "cut_from base must be 7–40 lowercase hex characters")
        beyond = (reason or "").strip()
        if beyond:
            # GRPH-2832. The branch head is not the base: a resume, holding commits beyond
            # it. Saying it carries none of the item's work was the opposite of the fact.
            # The base sha still follows the marker first, so `cut_from_commits` reads it.
            return {"kind": "note", "detail": (
                f"{items_svc.CUT_FROM_MARKER}{sha} (`{branch}`) — the base; the branch "
                f"holds commit(s) beyond it: {beyond}"
            )}
        return {"kind": "note", "detail": (
            f"{items_svc.CUT_FROM_MARKER}{sha} (`{branch}`) — the base, which "
            f"{items_svc.CUT_EMPTY}"
        )}
    if kind == "pr_opened":
        link = (url or "").strip()
        if not (link.startswith("https://") or link.startswith("http://")):
            raise ObservationError(422, "pr_opened url must be an http(s) URL")
        return {"kind": "url",
                "detail": f"draft PR opened by gbfleet for {branch}",
                "url": link}
    if kind == "salvage":
        short = (commit or "").strip()[:12]
        detail = f"salvaged onto `{branch}`" + (f" `{short}`" if short else "")
        if reason and reason.strip():
            detail += f" ({reason.strip()})"
        detail += "; not proposed as a PR"
        return {"kind": "note", "detail": detail}
    if kind == "withheld":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "withheld names why the PR was not proposed")
        return {"kind": "note",
                "detail": f"pushed `{branch}`; not proposed as a PR — {why}"}
    if kind == "unpushed":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "unpushed names why the push failed")
        return {"kind": "note", "detail": (
            f"gbfleet: `{branch}` was never pushed and the push failed; "
            f"not proposed as a PR — {why}")}
    if kind == "build_outcome":
        return _build_outcome_receipt(branch=branch, commit=commit, outcome=outcome,
                                      reason=reason)
    if kind == "moved":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "moved names the branch the push was refused on")
        return {"kind": "note",
                "detail": f"{BRANCH_MOVED_MARKER}`{branch}` — {why}{_head_tail(commit)}"}
    if kind == "merged_trunk":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "merged_trunk names the ref and the sha merged")
        return {"kind": "note", "detail": f"gbfleet: `{branch}`: {why}{_head_tail(commit)}"}
    if kind == "undeclared_warned":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "undeclared_warned names the files")
        return {"kind": "note", "detail": (
            f"gbfleet: `{branch}`: PR opened with file(s) outside every declared touchpoint "
            f"(build.undeclared_files = warn): {why}. The merge still refuses a file no "
            "signed-off item covers.")}
    if kind == "behind_conflict":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "behind_conflict names the ref and the files")
        return {"kind": "note", "detail": f"gbfleet: not proposed as a PR — {why}"}
    if kind == "undeclared_held":
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, "undeclared_held names the files outside touchpoints")
        return {"kind": "note", "detail": f"gbfleet: `{branch}` held from review — {why}"}
    if kind in ("block_held", "block_pieces"):
        why = (reason or "").strip()
        if not why:
            raise ObservationError(422, f"{kind} names the block's pieces")
        said = "held from review" if kind == "block_held" else "block pieces"
        return {"kind": "note", "detail": f"gbfleet: `{branch}` {said} — {why}"}
    if kind == "changed_symbols":
        paths = _changed_symbol_paths(reason)
        if not paths:
            raise ObservationError(
                422, "changed_symbols names the paths the diff changed, one per line")
        shown = ", ".join(paths[:8])
        more = len(paths) - min(len(paths), 8)
        if more > 0:
            shown += f" and {more} more"
        return {"kind": "note", "detail": f"gbfleet: `{branch}` changed {shown}"}
    raise ObservationError(
        422,
        f"unknown observation kind {kind!r}; this route records "
        f"{', '.join(OBSERVATION_KINDS)}. {', '.join(OBSERVATION_LATER)} extend this "
        "same route later and are not accepted yet",
    )


#: `item.bounced_by["kind"]` (GRPH-3544). A reader tells a reviewer's verdict from a program's
#: return by this, never by the wording of `bounce_reason`.
BOUNCED_BY_REVIEWER = "reviewer"
BOUNCED_BY_PROGRAM = "program"


def _by_program(agent_id: str | None = None) -> dict:
    """`bounced_by` for a return no reviewer decided. `agent_id` is the supervisor that
    called `bounce`, or None when the server moved the row itself."""
    return {"kind": BOUNCED_BY_PROGRAM, "agent": agent_id}


def _send_back_behind(db: Session, item: Item, *, branch: str, reason: str) -> None:
    """Return an item whose branch conflicts with the trunk to `next` (GRPH-1236).

    The supervisor withheld the PR, and before this the item went on to `review` and
    `done` with nothing to merge. A person then reopened it by hand. Now it goes back
    to `next` and keeps its branch. `bounce_reason` carries the resume brief, because
    that is what `choose_resume` reads before it resumes a branch instead of cutting a
    new one from the base.

    Not a reviewer bounce. No verdict is written and the attempt is not closed as
    `bounced`, so the builder's vendor and model are not charged a failed review.
    Telemetry only reads `bounce_reason` on a `bounced` outcome. A `done` item is left
    alone: reopening finished work is a person's call.
    """
    if item.status not in ("in_progress", "review"):
        return
    release_reservations(db, item_id=item.id)
    _release_to_open(db, item)
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    item.review_claimed_by = None
    item.review_claimed_at = None
    item.branch = branch or item.branch
    item.bounce_reason = reason
    item.bounce_kind = None  # not a reviewer's bounce; see `bounce` (GRPH-2369)
    item.bounced_by = _by_program()


#: The directive kind `_hold_undeclared` queues on the builder (GRPH-1591).
GATE_DIRECTIVES = "gate_directives"


def _hold_undeclared(db: Session, item: Item, *, branch: str, reason: str,
                     gate: str = "touchpoint_gate", then: str = "") -> None:
    """Take a `review` item whose branch the touchpoint gate refused back to `in_progress`
    (GRPH-1591), and tell its builder why.

    GRPH-1587 sat in `review` with no PR and no CI run: the gate correctly withheld the PR
    for a stray `-E` sed backup, and nothing moved the item. A reviewer can sign off only
    what a PR carries, so `review` without one is a state nobody can finish.

    The builder keeps the claim and the authorship. This is not a bounce — no verdict, no
    `bounced` attempt — because the fix is the builder's to make in the same tree: drop
    the files or declare them. `bounce_reason` carries the brief too, so a builder that has
    already exited is resumed on this branch with the files named rather than rebuilt. A
    `done` item is left alone, as `_send_back_behind` leaves it.

    The directive rides the agent's outbox (`collect_directive`), delivered once. `gate` and
    `then` are its type and next step for the other gate that holds this way, an unfinished
    block (GRPH-2839).
    """
    if item.status == "done":
        return
    if item.status == "review":
        item.status = "in_progress"
        item.review_claimed_by = None
        item.review_claimed_at = None
        item.claimed_by = item.claimed_by or item.built_by
        item.claimed_at = datetime.now(timezone.utc)
    item.branch = branch or item.branch
    item.bounce_reason = reason
    item.bounce_kind = None  # not a reviewer's bounce; see `bounce` (GRPH-2369)
    item.bounced_by = _by_program()
    who = item.claimed_by or item.built_by
    agent = db.get(Agent, who) if who else None
    if agent is None:
        return
    caps = dict(agent.capabilities or {})
    queued = [d for d in (caps.get(GATE_DIRECTIVES) or []) if d.get("item") != item.key]
    queued.append({
        "type": gate,
        "item": item.key,
        "branch": branch,
        "reason": reason,
        "next": then or (
                 f"{item.key} is back in_progress and no PR was opened: remove the named "
                 "file(s) from the branch and commit, or declare them with "
                 f"update_item(id=\"{item.key}\", touchpoints=[...]) and a note; then run "
                 "`gbfleet check-touchpoints` and move it to review again"),
    })
    caps[GATE_DIRECTIVES] = queued
    agent.capabilities = caps


def _take_gate_directive(db: Session, agent: Agent | None) -> dict | None:
    """Pop the oldest touchpoint-gate directive queued on `agent` (GRPH-1591), or None."""
    if agent is None:
        return None
    caps = dict(agent.capabilities or {})
    queued = list(caps.get(GATE_DIRECTIVES) or [])
    if not queued:
        return None
    first = queued.pop(0)
    if queued:
        caps[GATE_DIRECTIVES] = queued
    else:
        caps.pop(GATE_DIRECTIVES, None)
    agent.capabilities = caps
    db.commit()
    return first


def _record_lease(db: Session, item: Item, *, branch: str, agent_id: str | None,
                  commit: str | None) -> dict:
    """Keep `agent_id`'s lease alive while its process is, without becoming the author.

    The supervisor posts this because the child cannot: a long test run makes no
    server call, and `fleet_status` then reads the agent offline. `requeue_offline_items`
    keeps a build claim until `claimed_at` plus the lease, and releases it once that
    lease has lapsed (GRPH-2675). Two clocks have to move. `last_seen_at` is what presence
    reads; `claimed_at` is what `_is_claimable` and that grace read. Moving either one
    through `items.heartbeat`
    would be the worker tool this credential does not have, and it would also let
    `onupdate` stamp `updated_at` a moment later, so a keep-alive would look like a write
    and a child that never touched the item would keep `built_by` (GRPH-434).

    The relative order is the authorship clock. A row whose `updated_at` was already
    strictly after `claimed_at` stays strictly after; a row that was not stays not.
    Both columns are set in one UPDATE so `onupdate` cannot reorder them.

    A real commit — a sha that is not the recorded cut-from base — is written once per
    sha. Repeating it on every beat would fill the evidence the next reviewer reads. The
    note does not itself move `updated_at`: `committed_by` is what `release_item` reads,
    and moving the clock here would keep the author even with that check deleted.

    Not a re-claim. When `claimed_by` is somebody else, or the item is no longer
    `in_progress`, the answer is `extended: false` and nothing is written. Taking the
    item back would be the supervisor doing the child's work.
    """
    who = (agent_id or "").strip()
    if not who:
        raise ObservationError(422, "lease names the agent whose pid is alive")
    if not branch:
        raise ObservationError(422, "an observation names the branch")
    if item.claimed_by != who or item.status != "in_progress":
        return {"item_id": item.key, "kind": "lease", "recorded": True, "extended": False}

    now = datetime.now(timezone.utc)
    claimed = _aware(item.claimed_at)
    updated = _aware(item.updated_at)
    wrote = claimed is not None and updated is not None and updated > claimed
    if wrote:
        kept = now + timedelta(microseconds=1)
    elif item.updated_at is not None:
        kept = item.updated_at
    else:
        kept = now

    evidence = item.evidence
    sha = (commit or "").strip().lower()
    bases = items_svc.cut_from_commits(evidence)
    # Once per sha, not once per agent (GRPH-2429): a child that commits again — a merge
    # from main after a conflict send-back — has moved the head, and only a note naming
    # the new sha makes it one `sign_off` will accept.
    on_branch = (
        bool(_CUT_BASE.fullmatch(sha))
        and not any(items_svc.same_commit(sha, base) for base in bases)
    )
    if (on_branch and not any(items_svc.same_commit(sha, seen)
                              for seen in items_svc.committed_commits(evidence))):
        evidence = items_svc.append_evidence(evidence, [{
            "kind": "note",
            "detail": f"{items_svc.COMMITTED_MARKER}{sha} on `{branch}` by {who}",
        }])

    values: dict = {"claimed_at": now, "updated_at": kept}
    if evidence is not item.evidence:
        values["evidence"] = evidence
    # GRPH-2637. The column is what `engine_evidence` used to bind, and only a gate key
    # could write it. The same raw UPDATE moves it to the push the supervisor observed,
    # including a later beat of a sha whose note already landed, without moving
    # `updated_at`. A cut-from base is not this item's head.
    if on_branch and not items_svc.same_commit(sha, item.head_commit):
        values["head_commit"] = sha
    db.execute(update(Item).where(Item.id == item.id).values(**values))
    db.expire(item)

    agent = db.get(Agent, who)
    if agent is not None:
        # Presence only. `state` stays what it was: a quarantined agent is quarantined
        # because `presence_state` reads that before the clock, and a keep-alive is not
        # a phase change.
        agent.last_seen_at = now
    extend_reservations(db, agent_id=who, item_id=item.id, now=now)
    return {"item_id": item.key, "kind": "lease", "recorded": True, "extended": True}


def _record_rule_would_have(db: Session, item: Item, *, rule_id: str | None,
                            outcome: str | None, commit: str | None, branch: str,
                            reason: str | None) -> dict:
    """GRPH-1778 (P91 S6): the supervisor reports what an OBSERVING supervisor-enforced rule
    would have done. Only the rules and outcomes in `SUPERVISOR_OUTCOMES`; a rule that is not
    observing records nothing (the supervisor read a stale toggle)."""
    from app.services import rule_observations as ro
    from app.services import rule_toggles
    allowed = ro.SUPERVISOR_OUTCOMES.get((rule_id or "").strip())
    if allowed is None:
        raise ObservationError(
            422, f"rule_would_have names one of {', '.join(sorted(ro.SUPERVISOR_OUTCOMES))}")
    if outcome not in allowed:
        raise ObservationError(422, f"{rule_id} records {', '.join(allowed)}, not {outcome!r}")
    if not rule_toggles.observing_since(db, rule_id, item.project_id):
        return {"item_id": item.key, "kind": "rule_would_have", "recorded": False,
                "reason": f"{rule_id} is not observing"}
    detail = {k: v for k, v in (("branch", branch), ("reason", (reason or "").strip())) if v}
    ro.record(db, item.project_id, rule_id, outcome, item_id=item.id,
              commit=(commit or None), detail=detail)
    return {"item_id": item.key, "kind": "rule_would_have", "recorded": True}


def record_observation(db: Session, api_key, *, item_key: str, kind: str,
                       branch: str = "", base: str | None = None,
                       url: str | None = None, commit: str | None = None,
                       reason: str | None = None, agent_id: str | None = None,
                       seats: Sequence[str] | None = None, rule_id: str | None = None,
                       outcome: str | None = None,
                       diff: dict | None = None, pieces: list | None = None) -> dict:
    """Record one supervisor fact on an item this credential's wave cut.

    `kind="seats"` writes nothing: it is the start-up check (`check_seats`, GRPH-1648),
    on this route so the supervisor's path allow-list does not widen.

    Does not commit — the route does, matching `post_attempt`. A credential with no
    planner in its ceiling, or an unscoped key with no wave, is 403. An item this
    key's seats did not cut, or one the key cannot write, is 404 with the same
    message a missing item gets, so the refusal is not a probe. The exception is
    `pr_opened`: a key whose agent is a declared host of the drain covering the
    item's PRD or line may record the pull request even when a later wave minted
    that key (GRPH-3741). Other kinds stay on the seat check.
    """
    from app.security import authz

    if getattr(api_key, "review_seat_id", None):
        # GRPH-3087. A review-seat key posts here only the start-up seat check `gbfleet up`
        # runs before it starts its child, and only its own seat answers ok.
        if kind != "seats":
            raise ObservationError(
                403, "this credential is limited to one review seat and one item; it "
                "records no supervisor fact")
        return _review_seat_check(db, api_key, seats or [])
    if not _supervisor_wave_key(api_key):
        raise ObservationError(
            403,
            "this credential is not a supervisor key: recording a cut needs planner "
            "among its roles, and either a fleet wave or a project-scoped key (the "
            "credential gban setup mints). A worker-only key and an unscoped key are "
            "refused here",
        )
    if kind == "seats":
        return check_seats(db, api_key, seats or [])
    named = (item_key or "").strip()
    if not named:
        raise ObservationError(422, "an observation names an item")
    stored = keys_svc.resolve_item(db, named)
    item = db.get(Item, stored) if stored else None
    if item is None or item.project_id not in authz.key_writable_ids(db, api_key):
        raise ObservationError(404, "no such item")
    if not _wave_cut_item(db, api_key, item):
        if not (kind == "pr_opened" and _drain_may_record_pr(db, api_key, item)):
            raise ObservationError(404, "no such item")
    cleaned = (branch or "").strip()
    if kind == "rule_would_have":
        return _record_rule_would_have(db, item, rule_id=rule_id, outcome=outcome,
                                       commit=commit, branch=cleaned, reason=reason)
    if kind == "lease":
        return _record_lease(
            db, item, branch=cleaned, agent_id=agent_id, commit=commit)
    if kind == "pieces":
        # GRPH-2840. Attempts at a block's pieces, kept on the pieces and not as a receipt.
        from app.services import pieces as pieces_svc
        try:
            told = pieces_svc.report(db, item, pieces or [])
        except pieces_svc.PieceError as exc:
            raise ObservationError(422, str(exc)) from exc
        return {"item_id": item.key, "kind": kind, "recorded": True, **told}
    if kind in OBSERVATION_KINDS and not cleaned:
        raise ObservationError(422, "an observation names the branch")
    receipt = _observation_receipt(
        kind, branch=cleaned, base=base, url=url, commit=commit, reason=reason,
        outcome=outcome)
    item.evidence = items_svc.append_evidence(item.evidence, [receipt])
    if kind == "behind_conflict":
        _send_back_behind(db, item, branch=cleaned, reason=(reason or "").strip())
    if kind == "undeclared_held":
        _hold_undeclared(db, item, branch=cleaned, reason=(reason or "").strip())
    if kind == "block_held" and item.status == "review":
        _hold_undeclared(
            db, item, branch=cleaned, reason=(reason or "").strip(), gate="block_gate",
            then=(f"{item.key} is back in_progress and no PR was opened: finish the named "
                  "piece(s), then move it to review again"))
    if kind == "changed_symbols":
        # GRPH-2609. Union only. The declared file touchpoint stays: this records what
        # the diff changed, and it does not shrink the reservation (that is a later item).
        # An empty reason is refused in the receipt, before this write.
        widened = items_svc.union_touchpoints(item.touchpoints, _changed_symbol_paths(reason))
        grew = list(widened or []) != list(item.touchpoints or [])
        item.touchpoints = widened
        if grew:
            # GRPH-3585. A save of the bug skips the verdict update unless its own inputs
            # changed, so widening them here updates the verdicts itself (bugs only).
            from app.services import harness as harness_svc
            harness_svc.on_bug_updated(db, item)
        from app.services import areas as areas_svc
        areas_svc.refresh_item(db, item)  # GRPH-3486: new touchpoints can change a suggestion
    if kind == "moved":
        # GRPH-2479. The old name is another item's ref on the remote. Everything that
        # reads `item.branch` — the PR, a reviewer's fetch, `items_on_branch` in the CI
        # attestation — has to read the name this item's commits are actually under.
        item.branch = cleaned
    if receipt.get("kind") == "url":
        # The cooldown clock. `update_item` starts it from a url receipt; this route is
        # now the writer of that receipt, so the clock has to start here or a draft PR
        # the supervisor opened would not count.
        item.pr_linked_at = items_svc.pr_linked_at([receipt], item.pr_linked_at)
    from app.services import gitops as gitops_svc
    gitops_svc.apply_observe_answer(db, item)
    gitops_svc.apply_already_evidence(item)
    # GRPH-2611. Only a committed push whose diff was read. `diff is None` is an
    # unreadable diff and leaves the reservation. `nothing` and `stranded` are not
    # a push. The seat and the touchpoints are not touched.
    shrink = None
    if (kind == "build_outcome" and (outcome or "").strip() == "committed"
            and isinstance(diff, dict)):
        shrink = apply_reservation_shrink(db, item, diff)
    result = {"item_id": item.key, "kind": kind, "recorded": True}
    if shrink is not None:
        result["reservations_released"] = shrink["released"]
        result["reservations_kept"] = shrink["kept"]
    return result
