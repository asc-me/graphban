"""The one place the supervisor talks to Graphban, and the only calls it may make.

PRD-22 §4. The authority table says the supervisor may not mint a seat, decide or
assign a role, claim work, sign off, bounce, decide independence, or judge whether a
diff is worth resuming. Prose is exactly what stops binding when somebody adds a
convenient call, so the permitted tool names are a frozenset and every outbound call
goes through one function that checks it.

**This is not a security boundary and must not be described as one.** The server
enforces authority: a credential's `eligible_roles` still binds, a planner still cannot
build, and a supervisor that bypassed this module entirely would gain nothing it was
not already given. What the allowlist buys is that widening the supervisor's reach
becomes a deliberate edit to a named set with a test in front of it, rather than a call
site somebody adds while doing something else.

The chokepoint pays for itself anyway — auth, timeouts, offline detection and the D-a
error shape all want one place to live.

**The allowlist is per-holder, not per-package.** `allowed` defaults to the supervisor's set;
`gbagent` (PRD-24 S3) is a worker in the same distribution with a different job, and passes
its own. Widening `ALLOWED_TOOLS` to cover both would have given the supervisor a worker's
reach for no reason but sharing a transport.
"""

from __future__ import annotations

import base64
import copy
import itertools
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote

import httpx

from . import __version__
from . import item_cache as item_cache_mod
from . import observe

#: Every Graphban tool the supervisor is permitted to call. Pinned exactly by
#: `test_client.py`, so an addition fails a test rather than passing review.
#:
#: Both entries are reads. The supervisor decides HOW MANY children of an
#: already-authorised kind to run; `propose_allocation` decides the MIX (D-j) and the
#: planner mints against it. `fleet_status` is the backstop poll that notices a seat
#: revoked while a child is still building (D-d).
#:
#: `list_enrolments` belongs here once GRPH-451 ships it — planner-scoped seat state is
#: what makes the backstop prompt rather than inferential.
ALLOWED_TOOLS: frozenset[str] = frozenset({"fleet_status", "propose_allocation"})

#: The REST paths this client may POST to (PRD-38 D3). `ALLOWED_TOOLS` governs `/api/mcp` and
#: says nothing about anything else, so a route that is not a tool would otherwise be a second
#: surface on a credential with authority, reached by whoever thought of it first. Pinned by
#: exact equality in `test_client.py` for the same reason the tool set is.
ATTEMPTS_PATH = "/api/fleet/attempts"
#: What this supervisor is about to start on a seat (GRPH-3117), so the child's agent record
#: names its model and tier whether or not the child repeats them.
SEAT_LAUNCHES_PATH = "/api/fleet/seat-launches"
#: Names of skills and MCP servers, so the Harness page can show where harnesses differ.
#: The same rule as attempts: a REST route on this credential is a deliberate widening,
#: and the body is names only — the scanner drops URLs, headers and paths before posting.
SURFACE_PATH = "/api/harness/surface"
GRID_PATH = "/api/harness/grid"
#: The repo suite (GRPH-P98 §3): read with `get_suite`, written with `adopt_suite`.
SUITE_PATH = "/api/bench/suite"
BENCH_RESULTS_PATH = "/api/bench/results"
BENCH_SEAT_PATH = "/api/bench/seat"
SUITE_ADOPT_PATH = "/api/bench/suite/adopt"
#: Commits a reviewer sent back and the later commit signed off (GRPH-3725): a read.
SENDBACK_PAIRS_PATH = "/api/bench/sendback-pairs"
#: A baseline run (GRPH-P98 §4): open it for a scratch project and seats, post its results.
BENCH_RUNS_PATH = "/api/bench/runs"
BENCH_RESULTS_PATH = "/api/bench/results"
#: Facts only the supervisor knows about a tree it cut (GRPH-975): the base, the draft PR,
#: a salvage, a withheld proposal. One route, so a later kind extends it rather than adding
#: a path. The body is those facts; the server composes the note. Not a tool — widening
#: `ALLOWED_TOOLS` for this is the thing PRD-22 §4 forbids.
OBSERVATIONS_PATH = "/api/fleet/observations"
#: A `--prd` drain's outcome (GRPH-P99): the server holds the last notice and answers
#: `changed` false for a post identical to it.
DRAIN_NOTICES_PATH = "/api/fleet/drain-notices"
MODEL_INVENTORY_PATH = "/api/fleet/model-inventory"
#: A `--on stuck` watcher's record per drain and stuck reason (GRPH-2286): the one unstick
#: seat and the one Response Needed, kept on the server so the watcher keeps no memory.
UNSTICK_PATH = "/api/fleet/unstick"
#: A standing watcher's cycle (GRPH-2342): its tag, event and `--every`, posted once per cycle so
#: Home can say "watcher not reporting" instead of reading a silent watcher as zero stalled drains.
WATCHER_REPORT_PATH = "/api/fleet/watchers/report"
#: A drain's merger lease (GRPH-2398): a Merger asks before it lands a PR, so only one host
#: merges a drain's PRs at a time. One conditional write on the server decides.
MERGER_LEASE_PATH = "/api/fleet/merger-lease"
# GRPH-2411 (P122 "Outposts"): a host leases a cluster of its drain, and declares itself on it.
CLUSTER_LEASE_PATH = "/api/fleet/cluster-lease"
DRAIN_HOST_PATH = "/api/fleet/drain-host"
#: One finished cycle: the versions it ran and whether it stalled (GRPH-2627).
DRAIN_CYCLE_PATH = "/api/fleet/drain-cycle"
#: A drain host's ask for a GitHub installation token (GRPH-2632): the supervisor's
#: coordination with the box on the drain credential, like DRAIN_HOST_PATH — not an
#: agent's act, so a REST route and not a tool.
GITHUB_TOKEN_PATH = "/api/fleet/github-token"  # nosec B105 — a REST path, not a credential
GITLAB_TOKEN_PATH = "/api/fleet/gitlab-token"  # nosec B105 — a REST path, not a credential
TIER_MAP_PATH = "/api/fleet/tier-map"
WATCHER_ATTEMPTS_PATH = "/api/fleet/watcher-attempts"
#: The deployment and org ceilings, one read per watcher cycle (GRPH-2746). Not a drain
#: read: a `--prd` / `--line` / `--drain` run still takes its limits from the drain record.
SPEND_LIMITS_PATH = "/api/fleet/spend-limits"
#: GRPH-2715. qwen-code attempts whose token counts are still null. One fixed path.
QWEN_UNREPORTED_PATH = "/api/fleet/qwen-unreported"
# GRPH-1346: the start-up probe of that route. It must be a body the route VALIDATES, or
# FastAPI answers 422 before `record_observation` reaches its credential check and the probe
# reads every key as fine. A real kind and an item id no key can resolve: a key that cannot
# supervise is 403 at the credential gate, a key that can is 404 "no such item" at the item
# gate, and nothing is written either way. `gban.doctor.PROBE_BODY` is the same body.
OBSERVATION_PROBE_ITEM = "__gbfleet_probe_no_such_item__"
OBSERVATION_PROBE = {"item_id": OBSERVATION_PROBE_ITEM, "kind": "cut_from"}
BENCH_REQUESTS_PATH = "/api/bench/requests"
ALLOWED_PATHS: frozenset[str] = frozenset(
    {ATTEMPTS_PATH, SEAT_LAUNCHES_PATH, SURFACE_PATH, OBSERVATIONS_PATH, DRAIN_NOTICES_PATH, MODEL_INVENTORY_PATH,
     UNSTICK_PATH, WATCHER_REPORT_PATH, MERGER_LEASE_PATH, CLUSTER_LEASE_PATH,
     DRAIN_HOST_PATH, DRAIN_CYCLE_PATH, GITHUB_TOKEN_PATH, GITLAB_TOKEN_PATH,
     SUITE_ADOPT_PATH,
     BENCH_RUNS_PATH, BENCH_RESULTS_PATH, BENCH_SEAT_PATH,
     BENCH_REQUESTS_PATH + "/claim", BENCH_REQUESTS_PATH + "/claim-task"})


#: Where a key bound to ONE review-only seat and ONE item is minted (GRPH-3087), for the
#: container an outside review runs in (GRPH-3053). Deliberately NOT in `ALLOWED_PATHS`: the
#: same route mints wave keys with a planner's reach, and this client asks for none of
#: those — `_is_review_seat_key_mint` admits the one bound shape and nothing else.
FLEET_KEYS_PATH = "/api/fleet/keys"


def _is_review_seat_key_mint(path: str, payload: dict) -> bool:
    """A POST to the key route that can only yield a review-seat key: a `worker` key naming
    its seat and its item, with no extra role. Any other body to that path is refused."""
    return (path == FLEET_KEYS_PATH and payload.get("role") == "worker"
            and not payload.get("also")
            and bool(str(payload.get("review_seat") or "").strip())
            and bool(str(payload.get("item") or "").strip()))


def _is_arbiter_key_mint(path: str, payload: dict) -> bool:
    """A POST to the key route that can only yield an arbiter key (GRPH-3109, GRPH-3110): a
    `worker` key naming its review-only seat and its one question, with no extra role."""
    return (path == FLEET_KEYS_PATH and payload.get("role") == "worker"
            and not payload.get("also") and not payload.get("review_seat")
            and bool(str(payload.get("arbiter_seat") or "").strip())
            and bool(str(payload.get("question") or "").strip()))


def _is_spec_review_key_mint(path: str, payload: dict) -> bool:
    """A POST to the key route that can only yield a spec-review key (GRPH-3467, GRPH-3468): a
    `worker` key naming its review-only seat and its one system spec, with no extra role."""
    return (path == FLEET_KEYS_PATH and payload.get("role") == "worker"
            and not payload.get("also") and not payload.get("review_seat")
            and not payload.get("arbiter_seat")
            and bool(str(payload.get("spec_review_seat") or "").strip())
            and bool(str(payload.get("spec_slug") or "").strip()))


#: The specs waiting for a security review, read by the `spec-review` watcher (GRPH-3468).
SPEC_REVIEWS_WAITING_PATH = "/api/specs/reviews/waiting"


def _is_build_key_mint(path: str, payload: dict) -> bool:
    """A POST to the key route that can only yield a build-only key (GRPH-3503): a `worker`
    key flagged `build_only`, with no extra role and no review or arbiter binding."""
    return (path == FLEET_KEYS_PATH and payload.get("role") == "worker"
            and not payload.get("also") and payload.get("build_only") is True
            and not payload.get("review_seat") and not payload.get("arbiter_seat"))


#: Where the `ruling-wanted` watcher reads the arbiter switch and the questions wanted, and
#: records each arbiter child it ran (GRPH-3110). The project id is part of the path.
ARBITER_PATH = "/api/projects/{project}/arbiter"
ARBITER_TRIES_PATH = ARBITER_PATH + "/tries"
_ARBITER_TRIES_RE = re.compile(r"^/api/projects/[^/]+/arbiter/tries$")


def _is_arbiter_try(path: str) -> bool:
    return bool(_ARBITER_TRIES_RE.match(path))


#: The whole-server arbiter watcher's four routes (GRPH-3427, GRPH-3431): its key reaches these
#: and nothing else. Deliberately outside `ALLOWED_PATHS`, like the per-project arbiter routes.
ARBITER_WANTED_PATH = "/api/arbiter/wanted"
ARBITER_STARTS_PATH = "/api/arbiter/starts"
ARBITER_SERVER_TRIES_PATH = "/api/arbiter/tries"
ARBITER_WATCHER_PATH = "/api/arbiter/watcher"
#: The same key's contract-negotiation routes (GRPH-3675, GRPH-3676).
ARBITER_TURNS_PATH = "/api/arbiter/turns"
ARBITER_TURN_STARTS_PATH = "/api/arbiter/turns/starts"
ARBITER_TURN_TRIES_PATH = "/api/arbiter/turns/tries"

#: A repository's contribution setting and the watcher's target-read report (GRPH-3556, P170).
#: The project id is part of the path, so `_post` admits the report by its shape, like the
#: arbiter's /tries route. The report names the target it read, the outcome and the time,
#: never the login.
CONTRIBUTIONS_PATH = "/api/projects/{project}/contributions"
CONTRIBUTION_TARGET_REPORT_PATH = CONTRIBUTIONS_PATH + "/target-report"
CONTRIBUTION_LOOK_REPORT_PATH = CONTRIBUTIONS_PATH + "/look-report"
CONTRIBUTION_SENT_FILES_PATH = CONTRIBUTIONS_PATH + "/sent-files"
CONTRIBUTION_UPDATE_PROBLEM_PATH = CONTRIBUTIONS_PATH + "/update-problem"
#: Contribution requests and the preview the watcher prepares for one (GRPH-3566, P170).
CONTRIBUTION_REQUESTS_PATH = CONTRIBUTIONS_PATH + "/requests"
_CONTRIBUTION_TARGET_REPORT_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/target-report$")
_CONTRIBUTION_LOOK_REPORT_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/look-report$")
_CONTRIBUTION_UPDATE_PROBLEM_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/update-problem$")
_CONTRIBUTION_PREVIEW_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/requests/[^/]+/preview$")
_CONTRIBUTION_FAILURE_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/requests/[^/]+/failure$")
_CONTRIBUTION_OPENED_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/requests/[^/]+/opened$")
_CONTRIBUTION_OPENING_PROBLEM_RE = re.compile(
    r"^/api/projects/[^/]+/contributions/requests/[^/]+/opening-problem$")


def _is_contribution_target_report(path: str) -> bool:
    return bool(_CONTRIBUTION_TARGET_REPORT_RE.match(path))


def _is_contribution_look_report(path: str) -> bool:
    return bool(_CONTRIBUTION_LOOK_REPORT_RE.match(path))


def _is_contribution_update_problem(path: str) -> bool:
    return bool(_CONTRIBUTION_UPDATE_PROBLEM_RE.match(path))


def _sent_file_path(path: str) -> str:
    r"""Undo preview escapes in one pass, keeping literal \xNN text intact."""
    def unescape(match: re.Match[str]) -> str:
        byte = match.group(1)
        return chr(0xDC00 + int(byte, 16)) if byte else "\\"

    return re.sub(r"\\\\|\\x([89a-f][0-9a-f])", unescape, path)


def _is_contribution_preview(path: str) -> bool:
    return bool(_CONTRIBUTION_PREVIEW_RE.match(path))


def _is_contribution_failure(path: str) -> bool:
    return bool(_CONTRIBUTION_FAILURE_RE.match(path))


def _is_contribution_opened(path: str) -> bool:
    return bool(_CONTRIBUTION_OPENED_RE.match(path))


def _is_contribution_opening_problem(path: str) -> bool:
    return bool(_CONTRIBUTION_OPENING_PROBLEM_RE.match(path))


def _is_bench_request_act(path: str) -> bool:
    """`/api/bench/requests/<id>/heartbeat|progress`: the id is part of the path (GRPH-2090)."""
    head, _, rest = path.partition(BENCH_REQUESTS_PATH + "/")
    parts = rest.split("/")
    return (not head and len(parts) == 2 and bool(parts[0])
            and parts[1] in ("heartbeat", "progress", "task-heartbeat", "outcome"))

#: Short on purpose. This is a measurement posted beside real work; a supervisor waiting on it
#: is a supervisor not starting a child.
ATTEMPT_TIMEOUT = 2.0


#: What a proxy answers while the server behind it restarts (GRPH-3024). A 500 is not here: a
#: server that is up and failing does not get better by waiting.
RESTART_HTTP = (502, 503, 504)


def is_restarting(exc: BaseException | None) -> bool:
    """Whether `exc` is what a restarting server looks like, so waiting is the right answer
    (GRPH-3024, `outage.RestartWait`): the connection was refused or dropped, the name did not
    resolve, or a proxy answered 502, 503 or 504. A timeout is not one: a server that accepts
    and does not answer is up."""
    return bool(getattr(exc, "restarting", False))


def is_timeout(exc: BaseException | None) -> bool:
    """Whether `exc` is a server read that did not answer within its deadline (GRPH-3058). Not
    a restart (`is_restarting`), and a one-off run still fails on it at once. A standing
    watcher waits it out instead (`outage.RestartWait(timeouts=True)`): its cycle only reads,
    so one cut short loses nothing, and exiting stops the drain it started."""
    return bool(getattr(exc, "timed_out", False))


def _timed_out(exc: BaseException) -> bool:
    """httpx's half of `is_timeout`. `_Abandoned` (our own deadline) is a ReadTimeout too."""
    return isinstance(exc, httpx.TimeoutException)


def _connection_lost(exc: BaseException) -> bool:
    """httpx's half of `is_restarting`. A failed TLS check also arrives as a ConnectError, and
    no wait fixes a certificate."""
    if not isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return False
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, ssl.SSLError):
            return False
        seen = seen.__cause__ or seen.__context__
    return True


class NotPermitted(RuntimeError):
    """The supervisor tried to make a call PRD-22 §4 says it may not make."""


class ObservationRefused(RuntimeError):
    """The observations route refused, or never answered (GRPH-975).

    Telemetry swallows a failure and returns None, because a measurement that could fail a
    spawn is worse than no measurement. A base or a PR receipt is the opposite: None would
    read as landed, `sign_off` would report the commit uncompared, and the wave log — the
    only place the refusal used to be visible — would say nothing. The caller records the
    reason on the wave and carries on. It does not raise out of the wave.

    `status` is the HTTP status when the server answered, None when it never did — a 403 is
    "this credential cannot supervise" and a dropped connection is not.
    """

    def __init__(self, message: str = "", status: int | None = None, body: str = "",
                 restarting: bool = False, timed_out: bool = False) -> None:
        super().__init__(message)
        #: See `is_timeout`.
        self.timed_out = timed_out
        self.status = status
        #: See `is_restarting`.
        self.restarting = restarting or status in RESTART_HTTP
        #: The reply body when the server answered (a 409 carries `current_version`).
        self.body = body


class ReviewSeatKeyUnsupported(ObservationRefused):
    """The server answered the review-seat key mint with a key that is NOT bound to the seat
    (GRPH-3053): it is from before GRPH-3087 and ignored the binding. The key is dropped."""


class ArbiterKeyUnsupported(ObservationRefused):
    """The server answered the arbiter key mint with a key that is NOT bound to the seat and
    the question (GRPH-3110): it is from before GRPH-3109 and ignored the binding. The key is
    dropped and no arbiter child starts."""


class BuildKeyUnsupported(ObservationRefused):
    """The server answered the build-only key mint with a key that is not build-only
    (GRPH-3503). The key is dropped and the drain falls back to its own key."""


class ServerUnreachable(RuntimeError):
    """No answer from Graphban.

    Distinct from every other failure on purpose: D-i turns on it. Unreachable means
    stop spawning and let each child run to its own lease deadline. A refused call or a
    tool error means the server is fine and answered.
    """

    def __init__(self, message: str = "", tool: str = "", restarting: bool = False,
                 timed_out: bool = False) -> None:
        super().__init__(message)
        self.tool = tool
        #: See `is_timeout`.
        self.timed_out = timed_out
        #: See `is_restarting`.
        self.restarting = restarting


class ProtocolError(RuntimeError):
    """A reply that was not the JSON-RPC exchange we asked for."""


class KeyIdled(ProtocolError):
    """The box refused this key as idled out (`revoked_act: idle`, GRPH-P137). A
    `ProtocolError`, so a holder that does not renew sees the same failure as before."""


class KeyDead(RuntimeError):
    """An idled-out key this machine cannot renew: no gban session here, a session the box
    will not refresh, or a renewal it refused. `str()` is the one line a drain stops on,
    naming why and `gban login`."""


class ToolFailed(RuntimeError):
    """The server ran the tool and reported a failure (`isError`)."""

    def __init__(self, tool: str, code: str, message: str, hint: str = "") -> None:
        self.tool = tool
        self.code = code
        self.hint = hint
        super().__init__(f"{tool}: {code}: {message}" + (f" ({hint})" if hint else ""))


class Moved(ToolFailed):
    """A decision was not sent: the item changed on the server after this pass listed it
    (GRPH-3202). A `ToolFailed`, so every caller that already handles a refused write
    handles this one: nothing was written, and the next pass decides on a fresh listing."""


#: Writes that decide where an item goes: a release, a reopen, a bounce, a block, a hand-out.
#: `update_item` is one only when it sets `status` or `blocker`; evidence, touchpoints and
#: branch writes record what happened and are sent as they always were.
DECISION_TOOLS: frozenset[str] = frozenset({"bounce", "release_item", "delegate"})
_DECISION_FIELDS = ("status", "blocker")

#: What a decision is taken on. A row from the pass's shared listing stands for the item only
#: while these still read the same on the server. Not `version`: a child's heartbeat and this
#: process's own evidence move that, and neither changes what a release or a bounce should do.
MOVED_FIELDS = ("status", "blocker", "tags", "claimed_by", "review_claimed_by", "branch",
                "bounce_reason")


def _decides(tool: str, arguments: dict) -> bool:
    return tool in DECISION_TOOLS or (
        tool == "update_item" and any(k in arguments for k in _DECISION_FIELDS))


def _own_fields(tool: str, arguments: dict) -> tuple[str, ...]:
    """The `MOVED_FIELDS` a write that decides nothing sets itself: a branch or tags recorded
    by `update_item`. Empty for every other call, and for a decision, which reads first."""
    if tool != "update_item" or _decides(tool, arguments):
        return ()
    own = [key for key in MOVED_FIELDS if key in arguments]
    if arguments.get("clear_branch") and "branch" not in own:
        own.append("branch")
    return tuple(own)


def _as_listed(row: dict) -> tuple:
    """`MOVED_FIELDS` of a row, comparable between a list row and an item read (both are the
    server's one item rendering). An empty value and an absent one are the same answer."""
    out = []
    for key in MOVED_FIELDS:
        value = row.get(key)
        if key == "tags":
            value = sorted(str(t) for t in value or [])
        out.append(value or "")
    return tuple(out)


#: The reads one `until` tick reuses (GRPH-2791).
ITEM_READ = "get_item_details"
ROSTER_READ = "fleet_status"

#: Tools that change no item and no roster row, so they drop nothing a tick has read.
#: A tool that is not here is treated as a write: a new one costs a re-read until somebody
#: lists it, never a stale answer.
_KEEPS_READS: frozenset[str] = frozenset({
    ITEM_READ, ROSTER_READ, "search_items", "collision_clusters", "propose_allocation",
    "related_work", "get_backlog", "get_context", "get_prd", "get_rule_toggles",
    "list_entitlements", "list_project_links", "prd_coverage", "report_entitlement_event",
    "report_utilization", "mint_enrolment",
})

#: Writes that change the roster itself. Every other write drops item rows only.
_ROSTER_WRITES: frozenset[str] = frozenset({
    "register_agent", "retire_wave", "add_to_drain", "remove_from_drain",
})


def _named_items(arguments: dict) -> set[str]:
    """The item ids a write names, whichever argument carries them."""
    found: set[str] = set()
    for key in ("id", "item", "item_id", "a", "b", "items"):
        value = arguments.get(key)
        for one in value if isinstance(value, (list, tuple)) else (value,):
            if isinstance(one, str) and one:
                found.add(one)
    return found


class TickReads:
    """What one `until` tick has already read: the roster, and each item (GRPH-2791).

    Off until `begin`, so `up`, `mcp`, the watchers and every CLI command read the server
    each time, as they always have. `begin` starts a tick and forgets the last one: nothing
    is reused across ticks. A write drops the rows it names, so a read after this
    supervisor's own write is fresh. Only a successful read is kept.

    The planner and the supervisor client of one run share one of these (`share_reads`).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        #: Moves on every begin, end and drop. A reply is stored only if this has not moved
        #: since its request was sent: an answer from before a write is not one from after.
        self._stamp = 0
        self._items: dict[str, tuple[str, bool, dict]] = {}
        self._rosters: dict[str, dict] = {}
        #: The pass's one listing of open items (GRPH-3202), per question:
        #: question -> (item cache epoch when asked, when asked, rows or None when incomplete)
        self._listings: dict[str, tuple[int, float, list[dict] | None]] = {}
        #: item id -> `_as_listed` of the row the shared listing handed a caller this pass,
        #: until the server is asked about that item again (GRPH-3202). A decision write on
        #: one of these reads the item first.
        self._handed: dict[str, tuple] = {}

    @property
    def active(self) -> bool:
        return self._active

    def hand(self, rows) -> None:
        """These rows left the shared listing for a caller, who may decide on them."""
        with self._lock:
            if self._active:
                for row in rows:
                    if isinstance(row, dict) and row.get("id"):
                        self._handed[str(row["id"])] = _as_listed(row)

    def handed(self, item: str) -> tuple | None:
        with self._lock:
            return self._handed.get(str(item))

    def settle(self, items=None) -> None:
        """The server has answered for these items since (every item when None): a decision
        on them is as fresh as it was before there was a shared listing."""
        with self._lock:
            if items is None:
                self._handed.clear()
            else:
                for item in items:
                    self._handed.pop(str(item), None)

    def own_write(self, item: str, fields: tuple[str, ...], now: dict) -> None:
        """This process set `fields` on `item` itself, and `now` is the server's reply to
        that write. The row handed out before is still what a decision is checked against,
        except in those fields: what this process wrote is not somebody else's change, and
        its next decision on the item would otherwise refuse itself. Every other field
        keeps the listing's word, so a change somebody else made still stops the write."""
        with self._lock:
            was = self._handed.get(str(item))
            if was is None:
                return
            said = _as_listed(now)
            self._handed[str(item)] = tuple(
                said[i] if key in fields else was[i] for i, key in enumerate(MOVED_FIELDS))

    def listing(self, question: str, epoch: int, now: float
                ) -> tuple[bool, list[dict] | None]:
        """(held, rows) for this pass's open listing. Not held when it was never asked, was
        asked at another epoch of the item cache, or is older than `TRUST_S`. Held with
        None rows: asked this pass and it was not the whole board, so do not ask again."""
        with self._lock:
            got = self._listings.get(question)
            if not self._active or got is None or got[0] != epoch \
                    or now - got[1] > item_cache_mod.TRUST_S:
                return False, None
            return True, got[2]

    def put_listing(self, question: str, epoch: int, asked: float,
                    rows: list[dict] | None) -> None:
        with self._lock:
            if self._active:
                self._listings[question] = (epoch, asked, rows)

    def begin(self) -> None:
        self._reset(True)

    def end(self) -> None:
        self._reset(False)

    def _reset(self, active: bool) -> None:
        with self._lock:
            self._active = active
            self._stamp += 1
            self._items.clear()
            self._rosters.clear()
            self._listings.clear()
            self._handed.clear()

    @property
    def stamp(self) -> int:
        return self._stamp

    def get(self, tool: str, arguments: dict) -> dict | None:
        """A copy of this tick's answer to the same question, or None when it was not asked.

        A row read WITH its brief answers a light read; a light row never answers a brief.
        """
        with self._lock:
            found = None
            if tool == ROSTER_READ:
                found = self._rosters.get(_question(arguments))
            elif tool == ITEM_READ:
                question, full, row = self._items.get(
                    str(arguments.get("id") or ""), ("", False, None))
                if row is not None and question == _question(arguments) \
                        and (full or arguments.get("include_brief") is False):
                    found = row
            return copy.deepcopy(found)

    def put(self, tool: str, arguments: dict, reply: dict, stamp: int) -> None:
        if tool not in (ITEM_READ, ROSTER_READ):
            return
        with self._lock:
            if tool == ROSTER_READ:
                # The read runs the server's offline sweep, which clears claims. A row read
                # before it still shows the dead holder.
                for item in reply.get("requeued") or []:
                    self._items.pop(str(item), None)
            if not self._active or stamp != self._stamp:
                return
            if tool == ROSTER_READ:
                self._rosters[_question(arguments)] = copy.deepcopy(reply)
            elif arguments.get("id"):
                self._items[str(arguments["id"])] = (
                    _question(arguments), arguments.get("include_brief") is not False,
                    copy.deepcopy(reply))

    def wrote(self, tool: str, arguments: dict) -> None:
        """Forget what this call may have changed. A write that names no item drops them all."""
        if tool in _KEEPS_READS:
            return
        with self._lock:
            self._stamp += 1
            named = _named_items(arguments)
            for item in named:
                self._items.pop(item, None)
            if not named:
                self._items.clear()
            if tool in _ROSTER_WRITES:
                self._rosters.clear()

    def forget_roster(self) -> None:
        with self._lock:
            self._stamp += 1
            self._rosters.clear()

    def forget_briefs(self) -> None:
        with self._lock:
            self._stamp += 1
            self._items = {k: v for k, v in self._items.items() if not v[1]}

    def seen_item(self, item_id: str) -> dict | None:
        """This tick's row for `item_id`, brief or not, without asking anybody."""
        with self._lock:
            got = self._items.get(str(item_id))
            return copy.deepcopy(got[2]) if got else None


def _question(arguments: dict) -> str:
    """The arguments that decide the answer. `include_brief` is judged by `TickReads.get`."""
    return json.dumps({k: v for k, v in arguments.items() if k != "include_brief"},
                      sort_keys=True, default=str)


class CallCount:
    """Every MCP tool call that left this process, by tool (GRPH-3202). A pass logs what it
    made: nothing reported how many calls a pass cost, so 60,000 an hour went unseen."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_tool: dict[str, int] = {}
        self._by_reason: dict[str, int] = {}

    def add(self, tool: str, reason: str = "") -> None:
        with self._lock:
            self._by_tool[tool] = self._by_tool.get(tool, 0) + 1
            if tool == ITEM_READ:
                self._by_reason[reason] = self._by_reason.get(reason, 0) + 1

    def snapshot(self) -> tuple[dict[str, int], dict[str, int]]:
        """Take both counts at the same instant, even with another caller on a thread."""
        with self._lock:
            return dict(self._by_tool), dict(self._by_reason)

    @staticmethod
    def since(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
        """The calls made between two snapshots, by tool, busiest first."""
        moved = {t: n - before.get(t, 0) for t, n in after.items() if n > before.get(t, 0)}
        return dict(sorted(moved.items(), key=lambda kv: (-kv[1], kv[0])))


#: The process's count. One `until` runs per process; `gbfleet mcp` and the CLI add to it too.
CALLS = CallCount()


def share_reads(*clients: Any) -> TickReads:
    """One tick cache for every client of a run that is the same reader, and return it.

    Two clients on another key, server or project may be told different things, so they are
    left with their own. A stand-in with no `reads` is left alone.
    """
    first = clients[0]
    reads = getattr(first, "reads", None)
    if not isinstance(reads, TickReads):
        return TickReads()
    for other in clients[1:]:
        if isinstance(getattr(other, "reads", None), TickReads) and all(
                getattr(other, k) == getattr(first, k)
                for k in ("base_url", "api_key", "project_id")):
            other.reads = reads
    return reads


def moved(client: Any, row: Any) -> bool:
    """Whether `row` (a listed row, or an item id) no longer stands for its item, asked of
    the server now (GRPH-3202). For a site that is about to release, reopen, bounce or block
    from a listed row: on True it leaves the item alone this pass. `Graphban.call` refuses
    such a write anyway (`Moved`); asking first lets a site skip before it logs or counts.

    False for a stand-in client with no such check, and for a row the server answered
    directly: both decide as they always did."""
    check = getattr(client, "moved_since_listed", None)
    item = row.get("id") if isinstance(row, dict) else row
    if not callable(check) or not item:
        return False
    if not check(str(item)):
        return False
    observe.emit("listed_row_moved", item=str(item),
                 detail=f"{item}: changed on the server after this pass listed it; "
                        "nothing is decided from that row, the next pass lists it again")
    return True


def listed_row_now(client: Any, row: dict) -> dict | None:
    """`Graphban.listed_row_now`, for a site whose test is its own and not `MOVED_FIELDS`:
    it applies that test again to what comes back. A stand-in client gets `row` back."""
    read = getattr(client, "listed_row_now", None)
    return read(row) if callable(read) else row


def item_now(client: Any, item: str) -> dict:
    """`item` as the server holds it NOW, for a caller about to act on what it says: a merge,
    or clearing a blocker (GRPH-3202). Not this pass's earlier read, not an answer a list
    row vouches for, and not a done item's own standing (`item_cache.DONE_TRUST_S`): somebody
    else can take an item out of `done`, and then no `status=done` listing returns a row
    that says so. Raises what `call` raises. The answer is kept for whoever only reports.

    A stand-in client holds nothing, so it is asked as it is."""
    if isinstance(client, Graphban):
        with client._now():
            return client.call(ITEM_READ, id=item) or {}
    return client.call(ITEM_READ, id=item) or {}


def item_heard(client: Any, item: str) -> tuple[dict, bool]:
    """`item`, and whether the server answered just now. False: the answer is one this
    process held, from this pass or an earlier one. For a site that reads an item every pass
    and acts on it rarely (GRPH-3202): it reads the held answer, and asks `item_now` before
    it acts only when the answer in hand was not the server's own. Raises what `call` raises.

    A stand-in client holds nothing, so its answer is always the server's."""
    if isinstance(client, Graphban):
        return client.item_heard(item)
    return client.call(ITEM_READ, id=item) or {}, True


def forget_roster(client: Any) -> None:
    """Make this client's next roster read ask the server.

    For a poll that waits for the roster to CHANGE (a child registering): this tick's
    earlier answer would be the same answer until the window closed.
    """
    reads = getattr(client, "reads", None)
    if isinstance(reads, TickReads):
        reads.forget_roster()


@dataclass
class Graphban:
    """A Graphban server, reachable and holding a credential somebody handed us.

    Holds whatever credential the human gave it, and nothing more (PRD-22 §4). It
    cannot widen that: the ceiling is server-side.
    """

    base_url: str
    api_key: str
    timeout: float = 30.0
    #: TOTAL seconds one request may take, start to last byte (GRPH-1179). `timeout` is per
    #: read, so a server that trickles bytes can hold a call open indefinitely.
    deadline: float = 90.0
    #: Injected by tests via `httpx.MockTransport`. Production leaves it None and gets
    #: httpx's default — there is no second code path, which is the point.
    transport: httpx.BaseTransport | None = None
    #: Which tools THIS holder may call. Defaults to the supervisor's set; `gbagent` passes a
    #: worker's instead (PRD-24 S3). One checked call, two different keys — the alternative was
    #: widening `ALLOWED_TOOLS` to cover a worker, which would hand the supervisor authority
    #: PRD-22 §4 says it must not have, for no reason but sharing a transport.
    allowed: frozenset[str] = ALLOWED_TOOLS
    #: The project every call names unless the caller names one (GRPH-718/719). A credential
    #: spanning several projects resolves to its DEFAULT project when a call names none, and
    #: that is not the project the seat was minted on — the supervisor then polls a roster
    #: its child never appears on, and the child reads a backlog that is not its own.
    #: Empty means today's behaviour: the server picks.
    project_id: str = ""
    #: Seconds inside `call`, the RPC only. A refused tool (`NotPermitted`) is not a server
    #: call and does not count. A `--line` cycle reports this before its first delegation
    #: (GRPH-2639).
    server_s: float = 0.0
    #: Renew this key from the machine's gban session when the box refuses it as idled out
    #: (GRPH-P137), then retry the call once. Off unless the holder opts in: `until.run`
    #: does, for its planner and supervisor. A key that cannot be renewed raises `KeyDead`.
    renew_on_idle: bool = False
    #: Ask for the cheap form of the two reads a supervisor repeats (GRPH-2791): no brief on
    #: `get_item_details`, `view=roster` on `fleet_status`. Each skips the whole measured
    #: matrix on the server. A caller that reads the brief passes `include_brief=True`, and
    #: one that reads `measured` passes a `view`. `gbagent` turns this off: its reads are
    #: the model's own, and the brief is what the model is asking for.
    light_reads: bool = True
    #: What the current `until` tick has already read. Inactive outside `until`.
    reads: TickReads = field(default_factory=TickReads, repr=False, compare=False)
    #: Set, on this thread only, while a read must reach the server whatever is held
    #: (`_now`). Per thread: another thread's call must not take this one's fresh read.
    _fresh: threading.local = field(default_factory=threading.local, init=False, repr=False,
                                    compare=False)
    _ids: Iterator[int] = field(default_factory=lambda: itertools.count(1), repr=False)
    _http: httpx.Client | None = field(default=None, repr=False)

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/api/mcp"

    @property
    def item_cache(self) -> "item_cache_mod.ItemCache":
        """Shared by every client in this process on this server and key (GRPH-2795)."""
        return item_cache_mod.shared(self.base_url, self.api_key, self.transport)

    def _client(self) -> httpx.Client:
        # One connection pool for the life of the supervisor. It polls; opening a new
        # pool per poll is the kind of waste that only shows up as latency.
        # GRPH-1235: `_post_within`'s watchdog closes the client at the deadline, and it can
        # fire after the reply was read and returned. A closed client raises RuntimeError, not
        # an httpx error, so every caller would leak it — replace it here, once, for all.
        if self._http is None or self._http.is_closed:
            # GRPH-1244: keepalive so a vanished peer is noticed even between calls. Only for
            # the real transport; a caller-supplied one (tests) is used as given.
            transport = self.transport or httpx.HTTPTransport(socket_options=_keepalive_options())
            self._http = httpx.Client(
                timeout=self.timeout,
                transport=transport,
                headers={"X-API-Key": self.api_key},
            )
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def call(self, tool: str, /, **arguments: Any) -> dict:
        """The single outbound call site. Every Graphban call in this package goes through here.

        `test_client.py` asserts that structurally, because an allowlist with a second door
        is decoration. The package has exactly one other module that opens a socket —
        `gbagent/llm.py`, which talks to a model endpoint and holds no authority over
        anything — and the same test pins that list so a third door fails rather than passes
        review.
        """
        if tool not in self.allowed:
            raise NotPermitted(
                f"this credential may not call {tool!r}. Permitted: {sorted(self.allowed)}. "
                "Widening is a deliberate edit to whichever set this holder was given: "
                "`ALLOWED_TOOLS` for the supervisor — PRD-22 §4, it decides how many "
                "children of an already-authorised kind to run and nothing else — or "
                "`gbagent.coord.WORKER_TOOLS` for the agent. Say why in the same commit."
            )

        return self._ask(tool, arguments, fresh=bool(getattr(self._fresh, "on", False)))

    @contextmanager
    def _now(self) -> Iterator[None]:
        """Inside, this thread's `call` asks the server whatever this pass or an earlier one
        holds (GRPH-3202). Still `call`: the allowlist is checked as for any other."""
        self._fresh.on = True
        try:
            yield
        finally:
            self._fresh.on = False

    def _ask(self, tool: str, arguments: dict, *, fresh: bool = False) -> dict:
        """`call`, after the allowlist. `fresh` asks the server whatever this pass or an
        earlier one holds; the answer is still kept for whoever asks next."""
        if self.light_reads:
            if tool == ITEM_READ:
                arguments.setdefault("include_brief", False)
            elif tool == ROSTER_READ:
                arguments.setdefault("view", "roster")
        if self.project_id and "project_id" not in arguments:
            arguments = {**arguments, "project_id": self.project_id}
        cache = self.item_cache
        shared_listing = False
        reason = "decision" if fresh else ""
        if not fresh:
            known = self.reads.get(tool, arguments)
            if known is not None:
                return known
            # Across ticks (GRPH-2795): the answer held from an earlier one, while a list
            # row read since says the item's version has not moved.
            if tool == item_cache_mod.DETAILS:
                held, reason = cache.answer(arguments)
                if held is None and self.reads.active:
                    # GRPH-3509. A look at what changed vouches for every unchanged
                    # ticket at once, where a read answers for one.
                    listing = item_cache_mod.listing_arguments(arguments)
                    if cache.worth_looking(_question(listing), arguments):
                        self._pass_rows(listing)
                        held, reason = cache.answer(arguments)
                if held is not None:
                    self.reads.put(tool, arguments, held, self.reads.stamp)
                    return held
            elif tool == item_cache_mod.LIST and self.reads.active \
                    and item_cache_mod.servable(arguments):
                # GRPH-3202. A pass's status and tag listings are one listing of open items.
                page = self._from_pass_listing(arguments)
                if page is not None:
                    return page
            elif _decides(tool, arguments) and arguments.get("id") \
                    and self.moved_since_listed(str(arguments["id"])):
                # GRPH-3202. Decided from a row of the shared listing, and the item is not
                # that row any more: somebody else wrote it in between. Nothing is sent.
                raise Moved(
                    tool, code="moved",
                    message=(f"{arguments['id']} changed on the server after this pass "
                             "listed it, so the decision taken from that listing was not "
                             "sent"),
                    hint="the next pass lists it again and decides on what it says then")
        if tool == item_cache_mod.LIST:
            shared_listing = _question({
                k: v for k, v in arguments.items() if k not in ("changed_since", "watch")
            }) == _question(item_cache_mod.listing_arguments(arguments))
        stamp = self.reads.stamp

        CALLS.add(tool, reason)
        # Per thread, for `item_heard`: whether this thread's last read reached the server.
        self._fresh.sent = getattr(self._fresh, "sent", 0) + 1
        started = time.perf_counter()
        try:
            began = cache.begin()
            try:
                result = self._rpc("tools/call", {"name": tool, "arguments": arguments},
                                   label=tool)
            finally:
                # Whatever came back: a write that timed out may still have landed.
                if item_cache_mod.writes(tool):
                    cache.wrote(tool, arguments)

            if result.get("isError"):
                err = (result.get("structuredContent") or {}).get("error") or {}
                raise ToolFailed(
                    tool,
                    code=str(err.get("code") or "error"),
                    message=str(err.get("message") or _text_of(result)),
                    hint=str(err.get("hint") or ""),
                )

            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                self.reads.put(tool, arguments, structured, stamp)
                own = _own_fields(tool, arguments)
                if own and str(structured.get("id") or "") == str(arguments.get("id")):
                    self.reads.own_write(str(arguments["id"]), own, structured)
                if tool == item_cache_mod.DETAILS:
                    cache.store(arguments, structured)
                elif tool == item_cache_mod.LIST and arguments.get("claims") \
                        and "version" not in (structured.get("fields") or []):
                    # GRPH-3628. A claims row carries no version and not the whole item:
                    # it neither vouches nor takes a vouching away, and settles nothing.
                    pass
                elif tool == item_cache_mod.LIST:
                    cache.listed(structured, began)
                    if not shared_listing:
                        # The caller holds the server's own rows for these, as it did
                        # before there was a shared listing.
                        self.reads.settle(
                            r["id"] for r in structured.get("results") or []
                            if isinstance(r, dict) and r.get("id"))
                elif structured.get("requeued"):
                    # A roster read whose sweep freed claims: a read that wrote (GRPH-2675).
                    cache.distrust(write=True)
                return structured
            raise ProtocolError(f"{tool}: reply carried no structuredContent")
        finally:
            # Dropped on a failure too: a write that timed out may still have landed.
            self.reads.wrote(tool, arguments)
            self.server_s += time.perf_counter() - started

    def _from_pass_listing(self, arguments: dict) -> dict | None:
        """The answer to a status/tag `search_items` from this pass's one open listing, or
        None to ask the server the question itself (the listing failed, or was not whole)."""
        rows = self._pass_rows(item_cache_mod.listing_arguments(arguments))
        if rows is None:
            return None
        page = item_cache_mod.from_listing(rows, arguments)
        named = {r.get("id") for r in page["results"]}
        self.reads.hand(r for r in rows if r.get("id") in named)
        return page

    def _pass_rows(self, asked: dict) -> list[dict] | None:
        """The pass's one listing of open items, asked when it is not held. None when the
        listing failed or was not whole."""
        cache = self.item_cache
        question = _question(asked)
        epoch, now = cache.epoch, cache.now()
        held, rows = self.reads.listing(question, epoch, now)
        if held:
            return rows
        try:
            rows = self._look(asked, question)
        except (ToolFailed, ProtocolError):
            # Not the caller's question: theirs is asked as it always was.
            return None
        self.reads.put_listing(question, epoch, now, rows)
        return rows

    def _look(self, asked: dict, question: str) -> list[dict] | None:
        """The listing as `changed_since` gives it (GRPH-3509), or whole from a server
        without it."""
        cache = self.item_cache
        delta = cache.delta(question)
        if delta is not None:
            extra, before = delta
            began = cache.begin()
            try:
                reply = self.call(item_cache_mod.LIST, **asked, **extra)
            except ToolFailed as exc:
                if exc.code != "validation" or "changed_since" not in str(exc):
                    raise
                cache.no_delta()
            else:
                if "marker" in reply:
                    return cache.looked(question, before, reply, began)
                # A server that ignored the argument answered with the whole board.
                return item_cache_mod.complete(reply)
        return item_cache_mod.complete(self.call(item_cache_mod.LIST, **asked))

    def listed_row_now(self, row: dict) -> dict | None:
        """`row` as a site may re-decide on it. The row itself when the server answered it
        directly. When the shared listing handed it out: the item as the server holds it
        NOW (an item read carries every field a full list row does), or None when that
        read failed and nothing is known."""
        item = str(row.get("id") or "")
        listed = self.reads.handed(item) if item else None
        if listed is None:
            return row
        try:
            with self._now():
                now = self.call(ITEM_READ, id=item)
        except (ToolFailed, ServerUnreachable, ProtocolError, NotPermitted):
            return None
        if _as_listed(now) == listed:
            self.reads.settle([item])
        else:
            self.item_cache.distrust(item)
        return now

    def item_heard(self, item: str) -> tuple[dict, bool]:
        """`get_item_details`, and whether the server was asked for it in this call."""
        sent = getattr(self._fresh, "sent", 0)
        got = self.call(ITEM_READ, id=item) or {}
        return got, getattr(self._fresh, "sent", 0) != sent

    def moved_since_listed(self, item: str) -> bool:
        """Whether a decision on `item` must not be taken from the row this pass was handed.

        False when no row of the shared listing was handed out for it (the caller's row is
        the server's own answer, as before GRPH-3202), or when an item read made NOW says
        `MOVED_FIELDS` still stand. True when they do not, or when that read failed: what
        the item is now is not known, so nothing is decided from the listing. The shared
        listing is then dropped, and whoever asks next lists again."""
        listed = self.reads.handed(item)
        if listed is None:
            return False
        try:
            with self._now():
                now = self.call(ITEM_READ, id=item)
        except (ToolFailed, ServerUnreachable, ProtocolError, NotPermitted):
            return True
        if _as_listed(now) == listed:
            self.reads.settle([item])
            return False
        self.item_cache.distrust(item)
        return True

    def post_attempt(self, **payload: Any) -> dict | None:
        """Telemetry, on the ONE REST path this client may reach (PRD-38 D3).

        `ALLOWED_TOOLS` governs `/api/mcp`; a REST route is a second surface on the same
        credential, so it gets a pinned allowlist of its own rather than being ungoverned by
        virtue of not being a tool.

        **Never raises, and never blocks anything.** The supervisor calls this twice per
        child — once before it starts one, once after it exits — and a measurement that could
        fail a spawn would be a worse bargain than having no measurement. A post that does not
        land returns None, and the server then reads `sampled` as `unknown`, which is a value
        the page shows rather than a gap it hides.
        """
        try:
            return self._post(ATTEMPTS_PATH, payload, timeout=ATTEMPT_TIMEOUT)
        finally:
            # The attempt is in the item's brief (its session), and the payload names a
            # seat, not the item.
            self.reads.forget_briefs()

    def post_seat_launch(self, code: str, launched: dict) -> dict | None:
        """Record the vendor, model, tier and host about to run on this seat (GRPH-3117).

        Never raises, as `post_attempt` does not: a server without the route, or a seat this
        key did not mint, leaves the child's own declaration as it was before.

        GRPH-3348: this process is the program starting the child, so it knows the machine
        and records it here — every launch post carries this host, whatever the caller knew
        about the child. A hostname that cannot be read is left out, not guessed.
        """
        try:
            host = socket.gethostname().strip().replace("\n", "").replace("\r", "")[:128]
        except OSError:
            host = ""
        payload = {"enrolment_code": code, **launched}
        if host and "host" not in payload:
            payload["host"] = host
        return self._post(SEAT_LAUNCHES_PATH, payload, timeout=ATTEMPT_TIMEOUT)

    def post_surface(self, **payload: Any) -> dict | None:
        """The skill and MCP names a child on this machine would load.

        Same bargain as `post_attempt`: a report that cannot land returns None and never
        raises. `gbfleet doctor` prints UNKNOWN when that happens; it does not refuse to
        start a wave because the Harness page is a report behind.
        """
        return self._post(SURFACE_PATH, payload, timeout=10.0)

    def get_grid(self, project_id: str, *, timeout: float = 20.0) -> dict:
        """The Harness grid's cells, read with the agent key (`gbfleet harness grid`).

        A read of one fixed path; raises ObservationRefused on any failure so the CLI can
        name it. Not a door for other reads: the path is not a parameter.
        """
        url = self.base_url.rstrip("/") + GRID_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{GRID_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{GRID_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{GRID_PATH}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{GRID_PATH}: reply was not an object")
        return parsed

    def get_tier_map(self, project_id: str, *, timeout: float = 20.0) -> dict:
        """The Fleet tier map with each cell's `availability` (GRPH-2280). A read of one fixed path.

        Raises ObservationRefused on any failure so a caller can carry on without it.
        """
        url = self.base_url.rstrip("/") + TIER_MAP_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{TIER_MAP_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{TIER_MAP_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{TIER_MAP_PATH}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{TIER_MAP_PATH}: reply was not an object")
        return parsed

    def get_watcher_attempts(self, since, wave_prefix: str, *,
                             timeout: float = 20.0) -> list[dict]:
        """Finished attempts of the children ONE watcher started since `since`: seats whose
        wave starts with `wave_prefix`, minted on this credential (GRPH-2288). A GET of one
        fixed path. Raises ObservationRefused on any failure: an unreadable spend is not zero."""
        url = self.base_url.rstrip("/") + WATCHER_ATTEMPTS_PATH
        try:
            reply = self._client().get(
                url, params={"since": since.isoformat(), "wave_prefix": wave_prefix},
                timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{WATCHER_ATTEMPTS_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{WATCHER_ATTEMPTS_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{WATCHER_ATTEMPTS_PATH}: reply was not JSON")
        rows = parsed.get("attempts") if isinstance(parsed, dict) else None
        if not isinstance(rows, list):
            raise ObservationRefused(f"{WATCHER_ATTEMPTS_PATH}: reply had no attempts list")
        return rows

    def get_spend_limits(self, *, timeout: float = 20.0) -> dict:
        """The deployment and org ceilings for this project, one GET (GRPH-2746).

        `{deployment, org, org_basis, project_id}`. Null is "looked, and none is stated",
        never "not read". A reply that omits `deployment` or `org` is a refusal: a missing
        field would otherwise read as no ceiling. Raises ObservationRefused on any failure.
        """
        url = self.base_url.rstrip("/") + SPEND_LIMITS_PATH
        params = {"project_id": self.project_id} if self.project_id else None
        try:
            reply = self._client().get(url, params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{SPEND_LIMITS_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{SPEND_LIMITS_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{SPEND_LIMITS_PATH}: reply was not JSON")
        if not isinstance(parsed, dict) or "deployment" not in parsed or "org" not in parsed:
            raise ObservationRefused(
                f"{SPEND_LIMITS_PATH}: reply did not say deployment and org")
        return parsed

    def get_unreported_qwen_attempts(self, since, *, timeout: float = 20.0) -> list[dict]:
        """qwen-code attempts on this project whose tokens are still null, reported at or
        after `since` (GRPH-2715). A GET of one fixed path. Raises ObservationRefused on
        any failure: an unreadable list is not an empty ledger."""
        url = self.base_url.rstrip("/") + QWEN_UNREPORTED_PATH
        stamp = since.isoformat() if hasattr(since, "isoformat") else str(since)
        try:
            reply = self._client().get(url, params={"since": stamp}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{QWEN_UNREPORTED_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{QWEN_UNREPORTED_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{QWEN_UNREPORTED_PATH}: reply was not JSON")
        rows = parsed.get("attempts") if isinstance(parsed, dict) else None
        if not isinstance(rows, list):
            raise ObservationRefused(f"{QWEN_UNREPORTED_PATH}: reply had no attempts list")
        return rows

    def get_cap_notice(self, watcher: str, *, timeout: float = 10.0) -> dict:
        """ONE watcher's latest cap notice on the server (GRPH-2289): `{condition, posted_at,
        started_since}`, `condition` None when it never posted one. A GET of one fixed path.
        Raises ObservationRefused on any failure."""
        path = DRAIN_NOTICES_PATH + "/latest"
        params = {"watcher": watcher}
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path, params=params,
                                       timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{path}: reply was not an object")
        return parsed

    def get_paused_watchers(self, *, timeout: float = 10.0) -> list[str]:
        """The wave tags of watchers a person has paused (GRPH-2292). A GET of one fixed path.
        Raises ObservationRefused on any failure."""
        path = "/api/fleet/watchers/paused"
        params = {"project_id": self.project_id} if self.project_id else None
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path, params=params,
                                       timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        got = parsed.get("paused") if isinstance(parsed, dict) else None
        if not isinstance(got, list):
            raise ObservationRefused(f"{path}: reply carried no paused list")
        return [str(x) for x in got]

    def get_suite(self, project_id: str, *, timeout: float = 20.0) -> dict:
        """The project's repo suite: `{version, tasks}`. A read of one fixed path."""
        url = self.base_url.rstrip("/") + SUITE_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{SUITE_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{SUITE_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{SUITE_PATH}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{SUITE_PATH}: reply was not an object")
        return parsed

    def list_sendback_pairs(self, project_id: str, *, limit: int = 50, timeout: float = 30.0) -> list[dict]:
        """Pairs of a reviewer's send-back and the later sign-off commit, newest first."""
        url = self.base_url.rstrip("/") + SENDBACK_PAIRS_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id, "limit": limit},
                                       timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{SENDBACK_PAIRS_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{SENDBACK_PAIRS_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            pairs = reply.json().get("pairs")
        except (ValueError, AttributeError) as exc:
            raise ObservationRefused(f"{SENDBACK_PAIRS_PATH}: not JSON") from exc
        if not isinstance(pairs, list):
            raise ObservationRefused(f"{SENDBACK_PAIRS_PATH}: reply carried no pairs list")
        return [p for p in pairs if isinstance(p, dict)]

    def list_bench_results(self, project_id: str, *, timeout: float = 20.0) -> list[dict]:
        """The project's baseline records, newest first."""
        url = self.base_url.rstrip("/") + BENCH_RESULTS_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{BENCH_RESULTS_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{BENCH_RESULTS_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            return list(reply.json().get("results") or [])
        except (ValueError, AttributeError) as exc:
            raise ObservationRefused(f"{BENCH_RESULTS_PATH}: not JSON") from exc

    def read_bench_request(self, project_id: str, *, timeout: float = 10.0) -> dict | None:
        """The project's open bench request, else its latest, else None (GRPH-2263).

        A read only: it claims nothing. Raises ObservationRefused."""
        url = self.base_url.rstrip("/") + BENCH_REQUESTS_PATH
        try:
            reply = self._client().get(url, params={"project_id": project_id}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{BENCH_REQUESTS_PATH}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{BENCH_REQUESTS_PATH}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            got = reply.json().get("request")
        except (ValueError, AttributeError) as exc:
            raise ObservationRefused(f"{BENCH_REQUESTS_PATH}: not JSON") from exc
        return got if isinstance(got, dict) else None

    def adopt_suite(self, *, expected_version: int, tasks: list[dict],
                    timeout: float = 30.0) -> dict:
        """Adopt tasks into the repo suite. Raises ObservationRefused; a 409 has status 409
        and the server's body (with `current_version`)."""
        got = self._post(SUITE_ADOPT_PATH, {"expected_version": expected_version, "tasks": tasks},
                         timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{SUITE_ADOPT_PATH}: empty reply")
        return got

    def open_bench_run(self, body: dict, *, timeout: float = 60.0) -> dict:
        """Open a baseline run: `{id, project_id, seats[]}`. Raises ObservationRefused."""
        got = self._post(BENCH_RUNS_PATH, body, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{BENCH_RUNS_PATH}: empty reply")
        return got

    def bench_task_seat(self, run_id: str, task_id: str, *, timeout: float = 30.0) -> dict:
        """A fresh seat for one task of an open run (GRPH-1888). Raises ObservationRefused."""
        got = self._post(BENCH_SEAT_PATH, {"run_id": run_id, "task_id": task_id},
                         timeout=timeout, strict=True)
        if not isinstance(got, dict) or not got.get("enrolment_code"):
            raise ObservationRefused(f"{BENCH_SEAT_PATH}: no seat in the reply")
        return got

    def claim_bench_request(self, agent_id: str, *, line_id: str = "",
                            lease_seconds: int = 300, timeout: float = 30.0) -> dict | None:
        """Take the queued bench request as a lease (GRPH-2090). None when there is none.

        `line_id` is the maintenance line this drain drives (GRPH-2227): `until --line`
        registers as a seatless planner, so naming its line is how the server tells it from
        a `--prd` drain. A 409 (another drain holds it) is `ObservationRefused` with status
        409; the caller carries on with its own cycle.
        """
        got = self._post(BENCH_REQUESTS_PATH + "/claim",
                         {"agent_id": agent_id, "line_id": line_id or None,
                          "lease_seconds": lease_seconds},
                         timeout=timeout, strict=True)
        if not isinstance(got, dict) or not got.get("claimed"):
            return None
        return got.get("request")

    def claim_bench_task(self, agent_id: str, *, line_id: str = "", lease_seconds: int = 300,
                         timeout: float = 30.0) -> dict:
        """Take the next pending task, across all pairs, as a lease (GRPH-2248).

        `{claimed, request, pair, task}`; `claimed` is false when nothing is pending, and
        `request` is then the open request (None when there is none).
        """
        got = self._post(BENCH_REQUESTS_PATH + "/claim-task",
                         {"agent_id": agent_id, "line_id": line_id or None,
                          "lease_seconds": lease_seconds}, timeout=timeout, strict=True)
        return got if isinstance(got, dict) else {"claimed": False, "request": None}

    def bench_task_heartbeat(self, request_id: str, agent_id: str, vendor: str, model: str,
                             task_id: str, *, lease_seconds: int = 300,
                             timeout: float = 30.0) -> dict:
        path = f"{BENCH_REQUESTS_PATH}/{request_id}/task-heartbeat"
        return self._post(path, {"agent_id": agent_id, "vendor": vendor, "model": model,
                                 "task_id": task_id, "lease_seconds": lease_seconds},
                          timeout=timeout, strict=True) or {}

    def bench_task_outcome(self, request_id: str, agent_id: str, vendor: str, model: str,
                           task_id: str, outcome: str, *, detail: str = "",
                           binary_version: str = "", baseline_id: str = "",
                           timeout: float = 30.0) -> dict:
        """Post one task's outcome. A late post after another drain claimed it is refused (409).

        `baseline_id` names the record the task posted into; omitted when empty, so a run that
        posted nothing leaves the pair's baseline as it was (GRPH-2269).
        """
        path = f"{BENCH_REQUESTS_PATH}/{request_id}/outcome"
        body = {"agent_id": agent_id, "vendor": vendor, "model": model, "task_id": task_id,
                "outcome": outcome, "detail": detail, "binary_version": binary_version}
        if baseline_id:
            body["baseline_id"] = baseline_id
        return self._post(path, body, timeout=timeout, strict=True) or {}

    def bench_request_heartbeat(self, request_id: str, agent_id: str, *,
                                lease_seconds: int = 300, timeout: float = 30.0) -> dict:
        path = f"{BENCH_REQUESTS_PATH}/{request_id}/heartbeat"
        return self._post(path, {"agent_id": agent_id, "lease_seconds": lease_seconds},
                          timeout=timeout, strict=True) or {}

    def bench_request_progress(self, request_id: str, agent_id: str, pairs: list[dict],
                               *, failure: str = "", line_id: str = "",
                               timeout: float = 30.0) -> dict:
        """Record pairs by (vendor, model); `failure` ends the request as failed.

        `line_id` names the line a seatless `until --line` drain drives: the server's line
        gate refuses a progress post on a queued or shared request without it (GRPH-2264).
        """
        path = f"{BENCH_REQUESTS_PATH}/{request_id}/progress"
        return self._post(path, {"agent_id": agent_id, "pairs": pairs,
                                 "failure": failure or None, "line_id": line_id or None},
                          timeout=timeout, strict=True) or {}

    def post_bench_result(self, body: dict, *, timeout: float = 30.0) -> dict:
        """Store one baseline record. Raises ObservationRefused."""
        got = self._post(BENCH_RESULTS_PATH, body, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{BENCH_RESULTS_PATH}: empty reply")
        return got

    def post_observation(self, *, timeout: float = 10.0, **payload: Any) -> dict:
        """One fact about a tree this supervisor cut (GRPH-975).

        Raises on a refusal. `post_attempt` returns None because a lost measurement must
        not stop a child; a lost base is the defect that made `sign_off` waive every item
        by hand. The wave catches this and logs the reason. It does not fall back to a
        tool call — that tool is not in `ALLOWED_TOOLS`, and a fallback would hide the
        refusal the route exists to make visible.

        Goes through `_post` (strict). A second method that called `.post` itself would
        be a third door, which `test_client.py` pins shut.
        """
        try:
            got = self._post(OBSERVATIONS_PATH, payload, timeout=timeout, strict=True)
        finally:
            if payload.get("item_id"):
                self.reads.wrote("post_observation", payload)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{OBSERVATIONS_PATH}: empty reply")
        return got

    def post_drain_notice(self, *, timeout: float = 10.0, **payload: Any) -> dict:
        """One drain outcome (GRPH-1912). Raises ObservationRefused when it did not land."""
        got = self._post(DRAIN_NOTICES_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{DRAIN_NOTICES_PATH}: empty reply")
        return got

    def post_unstick(self, *, timeout: float = 10.0, **payload: Any) -> dict:
        """One stuck-watcher act on a drain and reason (GRPH-2286): `state`, `mint`, `alert`
        or `clear`. Raises ObservationRefused when it did not land (409 on a second mint)."""
        got = self._post(UNSTICK_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{UNSTICK_PATH}: empty reply")
        return got

    def post_merger_lease(self, *, agent_id: str, drain: str = "", scope: str = "",
                          release: bool = False, timeout: float = 10.0) -> dict:
        """Take, renew or give back a drain's merger lease (GRPH-2398). Names the drain, or the
        scope this Merger runs on. `held` in the reply is whether this agent may merge now.
        Raises ObservationRefused when it did not land — and an unread lease is not a held one."""
        payload = {"agent_id": agent_id, "drain": drain or None, "scope": scope or None,
                   "release": release, "project_id": self.project_id or None}
        got = self._post(MERGER_LEASE_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{MERGER_LEASE_PATH}: empty reply")
        return got

    def post_cluster_lease(self, *, agent_id: str, drain: str, items: list[str],
                           host: str = "", takeover: bool = False, release: bool = False,
                           hold: bool = False, reason: str = "", branch: str = "",
                           scopes: list[str] | None = None,
                           timeout: float = 10.0) -> dict:
        """Lease a cluster of this host's drain whole, take a lapsed one, hold one for a
        person, or give one back (GRPH-2411). `granted` in the reply is whether this host may
        seat it. Raises ObservationRefused when it did not land — an unread lease is not held.

        `branch` names the moved branch on a hold, so the server holds only the items whose
        lease names it (GRPH-2677). Omitted holds the whole cluster, as an older caller does.
        `scopes` (GRPH-2594) limits this ask to those scope keys. Omitted seats any scope
        the host's declaration allows."""
        payload = {"agent_id": agent_id, "drain": drain, "items": list(items), "host": host,
                   "takeover": takeover, "release": release, "hold": hold, "reason": reason,
                   "project_id": self.project_id or None}
        if branch:
            payload["branch"] = branch
        if scopes:
            payload["scopes"] = list(scopes)
        got = self._post(CLUSTER_LEASE_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{CLUSTER_LEASE_PATH}: empty reply")
        return got

    def post_drain_host(self, *, agent_id: str, drain: str = "", host: str,
                        capacity: int | None, adapters: list[str], seats: int,
                        keep: list[dict], capabilities: list[str] | None = None,
                        scope: str = "", renew_leases: bool | None = None,
                        update_offer: bool | None = None,
                        host_id: str | None = None, host_proof: str | None = None,
                        scopes: list[str] | None = None,
                        reservation_waits: dict | None = None,
                        github_rate_limits: dict | None = None,
                        timeout: float = 10.0) -> dict:
        """One host's cycle on its drain (GRPH-2411): its capacity, adapters and seats, and
        the leased items it still builds; every other lease it holds there is given back.

        `capabilities` is what this cycle measured (adapter names plus `gh` / `push`).
        None omits the field, so the server leaves the stored list alone. `renew_leases`
        false and `update_offer` false are sent as false: they are values, not absences.
        `scope` names the PRD or line when this host cannot name the drain.
        `host_id` (GRPH-2596) is the id this machine saved. None is an older caller and is
        not sent. `host_proof` is the secret the last accepted declaration returned; a
        restart sends it so the saved id is kept. None is not sent.
        `scopes` (GRPH-2594) is the scope keys this host may seat, replaced every cycle.
        Omitted seats the whole record.
        `reservation_waits` is this host's measurement (GRPH-2612). Omitted when this process
        has not looked, so an older post does not wipe a summary already stored.
        `github_rate_limits` is this host's GitHub budget (GRPH-2633): the last rate-limit
        event per identity its gate holds. Omitted on the same rule — an older post must
        not wipe a budget already stored.
        Raises ObservationRefused when it did not land.
        """
        payload = {"agent_id": agent_id, "drain": drain or None, "host": host,
                   "capacity": capacity, "adapters": list(adapters), "seats": seats,
                   "keep": list(keep), "project_id": self.project_id or None,
                   "scope": scope or None, "host_id": host_id,
                   "capabilities": (
                       list(capabilities) if capabilities is not None else None),
                   "renew_leases": renew_leases, "update_offer": update_offer}
        if host_proof:
            payload["host_proof"] = host_proof
        if scopes:
            payload["scopes"] = list(scopes)
        if reservation_waits is not None:
            payload["reservation_waits"] = reservation_waits
        if github_rate_limits is not None:
            payload["github_rate_limits"] = github_rate_limits
        got = self._post(DRAIN_HOST_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{DRAIN_HOST_PATH}: empty reply")
        return got

    def post_drain_cycle(self, *, agent_id: str, drain: str, host: str, stalled: bool,
                         channel: str, fleet_version: str = "", box_version: str = "",
                         cli_version: str = "", host_id: str | None = None,
                         timeout: float = 10.0) -> dict:
        """One finished cycle on this host (GRPH-2627): versions, channel, and whether it stalled.

        `stalled` is sent even when false. An omitted stall would read as a clean cycle.
        `channel` is `beta`, `stable`, or empty when the box has not been set. Raises
        ObservationRefused when it did not land — an unread cycle is not a recorded one.
        """
        payload = {"agent_id": agent_id, "drain": drain, "host": host, "stalled": stalled,
                   "channel": channel, "fleet_version": fleet_version,
                   "box_version": box_version, "cli_version": cli_version,
                   "host_id": host_id, "project_id": self.project_id or None}
        got = self._post(DRAIN_CYCLE_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{DRAIN_CYCLE_PATH}: empty reply")
        return got

    def post_github_token(self, *, agent_id: str, drain: str = "", scope: str = "",
                          host: str, host_id: str | None = None,
                          timeout: float = 15.0) -> dict:
        """A drain host's ask for a GitHub installation token (GRPH-2632, P134).

        The box mints one scoped to the drain's repository, valid at most an hour, on the
        drain credential this client already holds — the supervisor's coordination with
        the box, like `post_drain_host`, not an agent's act. `drain` names the record, or
        `scope` the PRD or line when this host cannot name it. Raises ObservationRefused
        when the ask did not land: a 422 is the box's refusal (no App, a repository the
        App does not reach) and its `body` carries the reason; the caller falls back to
        the person's gh login and says why. The reply's `token` is a credential: it goes
        to the calls that need it and nowhere else — never logged, never posted back.
        """
        payload = {"agent_id": agent_id, "drain": drain or None, "scope": scope or None,
                   "host": host, "host_id": host_id,
                   "project_id": self.project_id or None}
        got = self._post(GITHUB_TOKEN_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{GITHUB_TOKEN_PATH}: empty reply")
        return got

    def mint_review_seat_key(self, *, seat: str, item: str, wave: str,
                             project_id: str = "", label: str = "",
                             timeout: float = 20.0) -> str:
        """Mint the key an outside reviewer's container reaches Graphban with (GRPH-3053):
        one bound to the review-only seat `seat` (its id, not its code) and to `item`, so
        it registers on that seat and makes a reviewer's calls on that item and no others
        (GRPH-3087). Asked on the credential whose agent minted the seat — the watcher's.

        Returns the key. It is a credential: it goes to the container's environment by
        name and nowhere else — never logged, never on a command line. Raises
        ObservationRefused when the server refused, and ALSO when the reply is not bound
        to this seat and item: a server from before GRPH-3087 ignores the two fields and
        answers with an ordinary wave key, which must never reach the container.
        """
        project = project_id or self.project_id
        if not (seat and item and project):
            raise ObservationRefused(
                f"{FLEET_KEYS_PATH}: a review-seat key needs its seat, its item and the "
                "project; nothing was asked")
        payload = {"project_id": project, "role": "worker", "wave": wave,
                   "label": label or f"outside review of {item}",
                   "review_seat": seat, "item": item}
        got = self._post(FLEET_KEYS_PATH, payload, timeout=timeout, strict=True)
        key = str((got or {}).get("plaintext") or "")
        bound = (isinstance(got, dict) and got.get("review_seat") == seat
                 and got.get("item") == item and got.get("role") == "worker"
                 and set(got.get("roles") or []) <= {"worker"})
        if not key or not bound:
            raise ReviewSeatKeyUnsupported(
                f"{FLEET_KEYS_PATH}: the reply is not a key bound to seat {seat} — this "
                "server does not mint review-seat keys (GRPH-3087); the key it returned "
                "is not used")
        return key

    def mint_arbiter_key(self, *, seat: str, question: str, wave: str,
                         project_id: str = "", timeout: float = 20.0) -> str:
        """Mint the key one arbiter child holds (GRPH-3110): bound to the review-only seat
        `seat` (its id) and to the decision wait `question` (GRPH-3109), so it registers on that
        seat, reads in the question's project and recommends on that question only. Asked on
        the credential whose agent minted the seat — the watcher's.

        Returns the key: it goes to the child's environment and its MCP config, never a log or
        a command line. Raises ObservationRefused when the server refused, and
        ArbiterKeyUnsupported when the reply is not bound to this seat and question."""
        project = project_id or self.project_id
        if not (seat and question and project):
            raise ObservationRefused(
                f"{FLEET_KEYS_PATH}: an arbiter key needs its seat, its question and the "
                "project; nothing was asked")
        payload = {"project_id": project, "role": "worker", "wave": wave,
                   "label": f"arbiter for {question}", "arbiter_seat": seat,
                   "question": question}
        got = self._post(FLEET_KEYS_PATH, payload, timeout=timeout, strict=True)
        key = str((got or {}).get("plaintext") or "")
        bound = (isinstance(got, dict) and got.get("arbiter_seat") == seat
                 and got.get("role") == "worker"
                 and set(got.get("roles") or []) <= {"worker"})
        if not key or not bound:
            raise ArbiterKeyUnsupported(
                f"{FLEET_KEYS_PATH}: the reply is not a key bound to seat {seat} and its "
                "question — this server does not mint arbiter keys (GRPH-3109); the key it "
                "returned is not used")
        return key

    def mint_spec_review_key(self, *, seat: str, slug: str, wave: str,
                             project_id: str = "", timeout: float = 20.0) -> str:
        """Mint the key one spec reviewer holds (GRPH-3467): bound to the review-only seat
        `seat` (its id) and to the one system spec `slug`. Asked on the credential whose
        agent minted the seat — the watcher's. Returns the key; it goes to the child's
        environment and MCP config only. Raises ObservationRefused when the server refused,
        and ArbiterKeyUnsupported when the reply is not bound to this seat and spec."""
        project = project_id or self.project_id
        if not (seat and slug and project):
            raise ObservationRefused(
                f"{FLEET_KEYS_PATH}: a spec-review key needs its seat, its spec and the "
                "project; nothing was asked")
        payload = {"project_id": project, "role": "worker", "wave": wave,
                   "label": f"spec review of {slug}", "spec_review_seat": seat,
                   "spec_slug": slug}
        got = self._post(FLEET_KEYS_PATH, payload, timeout=timeout, strict=True)
        key = str((got or {}).get("plaintext") or "")
        bound = (isinstance(got, dict) and got.get("spec_review_seat") == seat
                 and got.get("role") == "worker"
                 and set(got.get("roles") or []) <= {"worker"})
        if not key or not bound:
            raise ArbiterKeyUnsupported(
                f"{FLEET_KEYS_PATH}: the reply is not a key bound to seat {seat} and spec "
                f"{slug} — this server does not mint spec-review keys (GRPH-3467); the key "
                "it returned is not used")
        return key

    def get_spec_reviews_waiting(self, project_id: str = "", *, timeout: float = 20.0) -> dict:
        """`{wanted: [{slug, spec_version}]}`: the specs waiting for a security review
        (GRPH-3468). Raises ObservationRefused on any failure; `status` 404 or 405 is a box
        without the route."""
        project = project_id or self.project_id
        path = SPEC_REVIEWS_WAITING_PATH
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path,
                                       params={"project_id": project}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{path}: reply was not an object")
        return parsed

    def mint_build_key(self, *, wave: str, project_id: str = "", label: str = "",
                       timeout: float = 20.0) -> str:
        """Mint the key one builder holds (GRPH-3503): a worker key that can build and
        cannot claim a review or sign off. Asked on the drain's own credential.

        Returns the key. It goes to the child's environment and nowhere else. Raises
        ObservationRefused when the server refused, and BuildKeyUnsupported when the
        reply is not a build-only key: an older server ignores `build_only` and answers
        with an ordinary wave key, which must not be treated as a builder key.
        """
        project = project_id or self.project_id
        if not (wave and project):
            raise ObservationRefused(
                f"{FLEET_KEYS_PATH}: a build-only key needs its wave and the project; "
                "nothing was asked")
        payload = {"project_id": project, "role": "worker", "wave": wave,
                   "label": label or "builder", "build_only": True}
        got = self._post(FLEET_KEYS_PATH, payload, timeout=timeout, strict=True)
        key = str((got or {}).get("plaintext") or "")
        bound = (isinstance(got, dict) and got.get("build_only") is True
                 and got.get("role") == "worker"
                 and set(got.get("roles") or []) <= {"worker"})
        if not key or not bound:
            raise BuildKeyUnsupported(
                f"{FLEET_KEYS_PATH}: the reply is not a build-only key — this server "
                "does not mint builder keys (GRPH-3503); the key it returned is not used")
        return key

    def get_arbiter(self, project_id: str = "", *, timeout: float = 20.0) -> dict:
        """The project's arbiter switch and the questions an arbiter may start for (GRPH-3110).
        Raises ObservationRefused on any failure; `status` 404 or 405 is a box without it."""
        project = project_id or self.project_id
        path = ARBITER_PATH.format(project=project)
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{path}: reply was not an object")
        return parsed

    def post_arbiter_try(self, *, wait: str, model: str, ended: str, detail: str = "",
                         question_version: str = "", project_id: str = "", timeout: float = 20.0,
                         strict: bool = False, harness: str = "", seat: str = "") -> dict | None:
        """Record one arbiter child on its question (GRPH-3110), with the watcher's own key.
        None when it did not land, or with `strict` an ObservationRefused naming the status:
        the watcher keeps the record and posts it next cycle unless the server refused it.
        `harness` is the adapter the watcher launched (GRPH-3347), "" when not known.
        `seat` is the id of the seat minted for that child (GRPH-3351), never its code: it is
        how the server tells this child's "writing" from another attempt's."""
        project = project_id or self.project_id
        return self._post(ARBITER_TRIES_PATH.format(project=project),
                          {"wait": wait, "model": model, "harness": harness, "ended": ended,
                           "detail": detail, "question_version": question_version, "seat": seat},
                          timeout=timeout, strict=strict)

    def _arbiter_server_call(self, method: str, path: str, body: dict | None = None, *,
                             timeout: float = 20.0) -> dict:
        """One call on the whole-server arbiter routes with the watcher's own key. Raises
        ObservationRefused naming the status (404: a server without `/api/arbiter`; 409: not
        now) and carrying the reply body."""
        try:
            reply = self._client().request(
                method, self.base_url.rstrip("/") + path, timeout=timeout,
                **({"json": {k: v for k, v in body.items() if v is not None}}
                   if body is not None else {}))
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}", restarting=_connection_lost(exc),
                                     timed_out=_timed_out(exc)) from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{path}: reply was not an object")
        return parsed

    def get_arbiter_wanted(self) -> dict:
        """`{max_running, model, wanted: [...]}` across every project (GRPH-3427)."""
        return self._arbiter_server_call("GET", ARBITER_WANTED_PATH)

    def post_arbiter_start(self, *, question: str, question_version: str, machine: str = "",
                           model: str = "", harness: str = "") -> dict:
        """Ask to start one arbiter child: the server records the start and makes the seat and
        the child's key in one transaction (GRPH-3427). A 409 is "not now"."""
        return self._arbiter_server_call("POST", ARBITER_STARTS_PATH, {
            "question": question, "question_version": question_version,
            "machine": machine or None, "model": model or None, "harness": harness or None})

    def post_arbiter_server_try(self, *, wait: str, model: str, ended: str, detail: str = "",
                                question_version: str = "", harness: str = "",
                                seat: str = "", reset_at: str = "") -> dict:
        """What `post_arbiter_try` does, by question id and not by project. `reset_at` is
        sent only when the harness gave one (for `out_of_quota` and `signed_out`)."""
        body = {"wait": wait, "model": model, "harness": harness, "ended": ended,
                "detail": detail, "question_version": question_version, "seat": seat}
        if reset_at:
            body["reset_at"] = reset_at
        return self._arbiter_server_call("POST", ARBITER_SERVER_TRIES_PATH, body)

    def get_arbiter_turns(self) -> dict:
        """`{max_running, model, turns: [...]}`: negotiation turns with no agent (GRPH-3675)."""
        return self._arbiter_server_call("GET", ARBITER_TURNS_PATH)

    def post_arbiter_turn_start(self, *, negotiation: str, side: str, round: int,
                                machine: str = "", model: str = "", harness: str = "") -> dict:
        """Ask to start one agent on a negotiation turn: the server records the start and makes
        the seat and the side's negotiation key in one transaction. A 409 is "not now"."""
        return self._arbiter_server_call("POST", ARBITER_TURN_STARTS_PATH, {
            "negotiation": negotiation, "side": side, "round": round,
            "machine": machine or None, "model": model or None, "harness": harness or None})

    def post_arbiter_turn_try(self, *, start_id: str, ended: str, detail: str = "",
                              reset_at: str = "") -> dict:
        """How a negotiation agent ended (`exited`, `timed_out`, `failed_to_start`,
        `out_of_quota`, `signed_out`)."""
        body = {"start_id": start_id, "ended": ended, "detail": detail}
        if reset_at:
            body["reset_at"] = reset_at
        return self._arbiter_server_call("POST", ARBITER_TURN_TRIES_PATH, body)

    def put_arbiter_watcher(self, *, machine: str, model: str = "",
                            check_every_seconds: int = 0) -> dict:
        """The watcher reports it is running: machine, model and interval."""
        return self._arbiter_server_call("PUT", ARBITER_WATCHER_PATH, {
            "machine": machine, "model": model or None,
            "check_every_seconds": check_every_seconds or None})

    def post_gitlab_token(self, *, agent_id: str, drain: str = "", scope: str = "",
                          host: str, host_id: str | None = None,
                          timeout: float = 15.0) -> dict:
        """A drain host's ask for the installation holder's GitLab token (GRPH-2862).

        Same credential and body as `post_github_token`. Raises ObservationRefused when the
        ask did not land: a 422 is the box's refusal, naming the holder and its reason
        (`gitlab_token_missing`, `gitlab_token_unavailable`, no installation); there is no
        fallback to `gh`. The reply's `token` is a credential and goes nowhere else.
        """
        payload = {"agent_id": agent_id, "drain": drain or None, "scope": scope or None,
                   "host": host, "host_id": host_id,
                   "project_id": self.project_id or None}
        got = self._post(GITLAB_TOKEN_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{GITLAB_TOKEN_PATH}: empty reply")
        return got

    def post_watcher_report(self, *, watcher: str, event: str, every: int,
                            timeout: float = 10.0) -> dict:
        """One watcher cycle (GRPH-2342): tag, event and interval, in the client's project.
        Raises ObservationRefused when it did not land."""
        payload = {"watcher": watcher, "event": event, "every": every,
                   "project_id": self.project_id or None}
        got = self._post(WATCHER_REPORT_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{WATCHER_REPORT_PATH}: empty reply")
        return got

    def get_contributions(self, project_id: str = "", *, repo: str | None = None,
                          timeout: float = 20.0) -> dict:
        """A project repository's contribution setting (GRPH-3556, P170), read with the
        watcher's own key. Raises ObservationRefused on any failure."""
        project = project_id or self.project_id
        path = CONTRIBUTIONS_PATH.format(project=project)
        params = {"repo": repo} if repo else None
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path, params=params,
                                       timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict):
            raise ObservationRefused(f"{path}: reply was not an object")
        return parsed

    def get_contribution_requests(self, project_id: str = "", *, repo: str | None = None,
                                  status: str | None = None, timeout: float = 20.0) -> dict:
        """Contribution requests, optionally narrowed by repository and status (GRPH-3566,
        P170). The watcher asks for `status=requested`; raises ObservationRefused on failure."""
        project = project_id or self.project_id
        path = CONTRIBUTION_REQUESTS_PATH.format(project=project)
        params: dict[str, str] = {}
        if repo:
            params["repo"] = repo
        if status:
            params["status"] = status
        try:
            reply = self._client().get(self.base_url.rstrip("/") + path,
                                       params=params or None, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                                     status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("requests"), list):
            raise ObservationRefused(f"{path}: reply has no requests list")
        return parsed

    def post_contribution_preview(
        self, *, request_id: str, repo: str, branch: str, commit: str,
        target_commit: str, target_repo: str = "", target_branch: str = "",
        files: list[dict], size: int, title: str, description: str,
        dependencies: list[dict] | None = None,
        file_versions: dict[str, str] | None = None,
        project_id: str = "", timeout: float = 10.0,
    ) -> dict:
        """Report the branch and preview the watcher prepared for a request (GRPH-3566,
        P170), including the target repository and branch it actually built from. Raises
        ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = (CONTRIBUTION_REQUESTS_PATH.format(project=project)
                + f"/{request_id}/preview")
        payload: dict[str, Any] = {
            "repo": repo, "branch": branch, "commit": commit,
            "target_commit": target_commit,
            "files": list(files), "size": int(size),
            "title": title, "description": description,
        }
        if target_repo:
            payload["target_repo"] = target_repo
        if target_branch:
            payload["target_branch"] = target_branch
        if dependencies is not None:
            payload["dependencies"] = list(dependencies)
        if file_versions is not None:
            payload["file_versions"] = dict(file_versions)
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_contribution_failure(
        self, *, request_id: str, repo: str, reason: str,
        project_id: str = "", timeout: float = 10.0,
    ) -> dict:
        """Report that a contribution could not be prepared, with a plain reason
        (GRPH-3566, P170). Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = (CONTRIBUTION_REQUESTS_PATH.format(project=project)
                + f"/{request_id}/failure")
        payload: dict[str, Any] = {"repo": repo, "reason": reason}
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_contribution_opened(
        self, *, request_id: str, repo: str, preview_id: str, pr_number: int, pr_url: str,
        project_id: str = "", timeout: float = 10.0,
    ) -> dict:
        """Confirm the target pull request opened for an approved preview (GRPH-3567,
        P170). Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = (CONTRIBUTION_REQUESTS_PATH.format(project=project)
                + f"/{request_id}/opened")
        payload: dict[str, Any] = {
            "repo": repo, "preview_id": preview_id, "pr_number": int(pr_number), "pr_url": pr_url,
        }
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_contribution_opening_problem(
        self, *, request_id: str, repo: str, problem: str,
        project_id: str = "", timeout: float = 10.0,
    ) -> dict:
        """Report why an approved contribution's target PR did not open (GRPH-3567,
        P170). Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = (CONTRIBUTION_REQUESTS_PATH.format(project=project)
                + f"/{request_id}/opening-problem")
        payload: dict[str, Any] = {"repo": repo, "problem": problem}
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_target_report(self, *, repo: str, target_repo: str, readable: bool,
                           checked_at: str, can_open_pr: bool | None = None,
                           branches: list[dict] | None = None,
                           project_id: str = "", timeout: float = 10.0) -> dict:
        """Report what the local GitHub login read of `target_repo` and when
        (GRPH-3556, GRPH-3717, P170). The body names the target, its readability, the
        optional PR answer and branch counts, never the login or GitHub's reply text.
        Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = CONTRIBUTION_TARGET_REPORT_PATH.format(project=project)
        payload = {"repo": repo, "target_repo": target_repo,
                   "readable": bool(readable), "checked_at": checked_at}
        if can_open_pr is not None:
            payload["can_open_pr"] = bool(can_open_pr)
        if branches is not None:
            payload["branches"] = branches
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_look_report(self, *, repo: str, target_repo: str, target_branch: str,
                         looked_at: str, failed: bool, behind: int | None = None,
                         conflict: bool | None = None,
                         conflict_count: int | None = None,
                         target_commit: str = "", reason: str = "",
                         project_id: str = "", timeout: float = 10.0) -> dict:
        """Report the watcher's last look at `target_repo`'s branch (GRPH-3720, P170).

        Carries only the fixed fields the server stores: when it looked, whether it failed,
        commits behind, whether a trial merge conflicts and how many files, the target
        commit and a short fixed failure phrase. Git output, file contents and the login
        never leave this machine. Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = CONTRIBUTION_LOOK_REPORT_PATH.format(project=project)
        payload = {
            "repo": repo, "target_repo": target_repo, "target_branch": target_branch,
            "looked_at": looked_at, "failed": bool(failed), "behind": behind,
            "conflict": conflict, "conflict_count": conflict_count,
            "target_commit": target_commit, "reason": reason,
        }
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def get_sent_files(self, *, repo: str, project_id: str = "",
                       timeout: float = 20.0) -> dict:
        """The versions of files sent for one repository (GRPH-3563, P170).

        Returns `{path: file_version}`; a repository with no sent rows returns `{}`.
        Raises ObservationRefused on any failure."""
        project = project_id or self.project_id
        path = CONTRIBUTION_SENT_FILES_PATH.format(project=project)
        try:
            reply = self._client().get(
                self.base_url.rstrip("/") + path, params={"repo": repo}, timeout=timeout)
        except httpx.HTTPError as exc:
            raise ObservationRefused(f"{path}: {exc}") from exc
        if reply.status_code >= 400:
            raise ObservationRefused(
                f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                status=reply.status_code, body=reply.text)
        try:
            parsed = reply.json()
        except ValueError:
            raise ObservationRefused(f"{path}: reply was not JSON")
        if not isinstance(parsed, dict) or not isinstance(parsed.get("files"), dict):
            raise ObservationRefused(f"{path}: reply has no files mapping")
        out: dict[str, list[str]] = {}
        for key, value in parsed["files"].items():
            path_key = str(key or "")
            if not path_key:
                continue
            if isinstance(value, list):
                versions = [str(v) for v in value if str(v)]
            elif isinstance(value, str) and value:
                versions = [value]
            else:
                versions = []
            if versions:
                out[_sent_file_path(path_key)] = versions
        return out

    def post_update_problem(self, *, repo: str, target_repo: str, target_branch: str,
                            target_commit: str, conflict_files: list[str] | None = None,
                            failing_tests: list[str] | None = None,
                            project_id: str = "", timeout: float = 10.0) -> dict:
        """File or update one maintenance ticket for an update that needs work
        (GRPH-3563, P170). Raises ObservationRefused when it did not land."""
        project = project_id or self.project_id
        path = CONTRIBUTION_UPDATE_PROBLEM_PATH.format(project=project)
        payload = {
            "repo": repo, "target_repo": target_repo, "target_branch": target_branch,
            "target_commit": target_commit,
            "conflict_files": list(conflict_files or []),
            "failing_tests": list(failing_tests or []),
        }
        got = self._post(path, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{path}: empty reply")
        return got

    def post_model_inventory(self, *, timeout: float = 10.0, **payload: Any) -> dict:
        """One harness's model listing on this machine (GRPH-2279).

        `models=None` is "cannot be asked" and is sent as absent; `[]` is "listed none" and is
        sent as an empty list. Raises ObservationRefused when it did not land.
        """
        got = self._post(MODEL_INVENTORY_PATH, payload, timeout=timeout, strict=True)
        if not isinstance(got, dict):
            raise ObservationRefused(f"{MODEL_INVENTORY_PATH}: empty reply")
        return got

    def _post(self, path: str, payload: dict, *, timeout: float,
              strict: bool = False) -> dict | None:
        if (path not in ALLOWED_PATHS and not _is_bench_request_act(path)
                and not _is_review_seat_key_mint(path, payload)
                and not _is_arbiter_key_mint(path, payload)
                and not _is_spec_review_key_mint(path, payload)
                and not _is_build_key_mint(path, payload) and not _is_arbiter_try(path)
                and not _is_contribution_target_report(path)
                and not _is_contribution_look_report(path)
                and not _is_contribution_update_problem(path)
                and not _is_contribution_preview(path)
                and not _is_contribution_failure(path)
                and not _is_contribution_opened(path)
                and not _is_contribution_opening_problem(path)
                and path not in (ARBITER_STARTS_PATH, ARBITER_SERVER_TRIES_PATH)):
            raise NotPermitted(
                f"this client may not POST {path!r}. Permitted: {sorted(ALLOWED_PATHS)}. "
                "A REST surface on a credential with authority is widened deliberately or "
                "not at all."
            )
        url = self.base_url.rstrip("/") + path
        body = {k: v for k, v in payload.items() if v is not None}
        try:
            # The same bound as MCP. `.post` on this thread is a recv the caller
            # cannot leave; a server that accepts and never answers held the drain
            # there with no log line (GRPH-1786).
            reply = _post_within(self._client(), url, body, timeout)
        except _Abandoned as exc:
            self._http = None
            if strict:
                raise ObservationRefused(
                    f"{path}: no complete reply within {timeout:g}s", timed_out=True,
                ) from exc
            return None
        except httpx.HTTPError as exc:
            if strict:
                raise ObservationRefused(
                    f"{path}: {exc}", restarting=_connection_lost(exc),
                    timed_out=_timed_out(exc)) from exc
            return None
        finally:
            if path in item_cache_mod.ITEM_POSTS:
                self.item_cache.distrust(write=True)
        if reply.status_code >= 400:
            if strict:
                raise ObservationRefused(
                    f"{path}: HTTP {reply.status_code}: {reply.text[:300]}",
                    status=reply.status_code, body=reply.text,
                )
            return None
        try:
            parsed = reply.json()
        except ValueError:
            if strict:
                raise ObservationRefused(f"{path}: reply was not JSON")
            return None
        if not isinstance(parsed, dict):
            if strict:
                raise ObservationRefused(f"{path}: reply was not an object")
            return None
        return parsed

    def list_tools(self) -> list[dict]:
        """The server's own tool manifest — name, description and input schema.

        **Listing is not calling**, which is why this does not consult `allowed`. The
        allowlist governs what this credential may DO; the manifest is the same document
        every MCP client fetches at connect, before it has a role at all (PRD-17 D-b: the
        manifest is not trimmed by role, the call gate refuses instead).

        `gbagent` fetches it so the orientation tools it advertises to a model carry the
        SERVER's schemas rather than a second copy that goes stale. A declared duplicate of
        eight tool schemas is a thing that drifts silently and is discovered as a model
        calling with arguments nobody accepts.
        """
        tools = self._rpc("tools/list", {}, label="tools/list").get("tools")
        return list(tools) if isinstance(tools, list) else []

    def server_info(self) -> dict:
        """The box's `serverInfo` from an MCP `initialize` — its name and CalVer (GRPH-2522).

        Not a tool call, so like `list_tools` it does not consult `allowed`: every MCP client
        sends `initialize` before it has a role at all. `server_compat` judges the version;
        this only fetches it. `{}` when the reply carries no `serverInfo` object (an older
        box), which the judge reads as unknown, not as compatible.
        """
        result = self._rpc("initialize", {
            "protocolVersion": SHARED_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "gbfleet", "version": __version__},
        }, label="initialize")
        info = result.get("serverInfo")
        return dict(info) if isinstance(info, dict) else {}

    def _rpc(self, method: str, params: dict, *, label: str, renew: bool = True) -> dict:
        """The single outbound request. `call` checks the allowlist before reaching here.

        `renew` is whether an idled-out key may still be renewed on this call: once, then the
        retry with the new key runs with it off, so a box that keeps refusing is not looped on.
        """
        request_id = next(self._ids)
        body = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        try:
            response = _post_within(self._client(), self.endpoint, body, self.deadline)
        except httpx.HTTPError as exc:
            if isinstance(exc, _Abandoned):
                # The abandoned client is being closed on a background thread. Drop it here, in
                # the caller's thread, so the next call cannot pick it up before that close
                # lands and get httpx's RuntimeError mid-request (the GRPH-1235 hazard).
                self._http = None
            raise ServerUnreachable(f"{self.endpoint}: {exc!r}", tool=label,
                                    restarting=_connection_lost(exc),
                                    timed_out=_timed_out(exc)) from exc

        if response.status_code >= 500:
            # A 5xx is the server failing to answer, which for D-i's purposes is the
            # same situation as not reaching it: retrying is the right move and
            # spawning is not. A 4xx is an answer — a bad credential does not become
            # true by waiting — so it stays a ProtocolError below.
            raise ServerUnreachable(f"{self.endpoint}: HTTP {response.status_code}", tool=label,
                                    restarting=response.status_code in RESTART_HTTP)
        if response.status_code == 401 and _revoked_act(response) == "idle":
            if self.renew_on_idle and renew:
                self.api_key = renew_idle_key(self.base_url, self.api_key,
                                              transport=self.transport)
                self.close()  # the pooled client carries the old key in its default headers
                return self._rpc(method, params, label=label, renew=False)
            raise KeyIdled(
                f"{self.endpoint}: HTTP 401: the agent key idled out ({response.text[:200]})")
        if response.status_code != 200:
            raise ProtocolError(
                f"{self.endpoint}: HTTP {response.status_code}: {response.text[:200]}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise ProtocolError(f"{self.endpoint}: reply was not JSON") from exc

        if payload.get("id") != request_id:
            raise ProtocolError(
                f"reply id {payload.get('id')!r} does not match request {request_id!r}"
            )
        if "error" in payload:
            err = payload["error"]
            raise ProtocolError(f"{label}: {err.get('code')}: {err.get('message')}")

        result = payload.get("result")
        if not isinstance(result, dict):
            raise ProtocolError(f"{label}: reply had no result object")
        return result

    # Named conveniences. Each is one line through `call` — they exist so call sites
    # read well, and must never grow a request of their own.
    def fleet_status(self, **arguments: Any) -> dict:
        return self.call("fleet_status", **arguments)

    def propose_allocation(self, **arguments: Any) -> dict:
        return self.call("propose_allocation", **arguments)

    # GRPH-1977, the scripting surface. Two reads the CLI wraps, held by the CLI's own
    # `SCRIPTING_READS` set and not by `ALLOWED_TOOLS`.
    def prd_coverage(self, prd_id: str) -> dict:
        return self.call("prd_coverage", prd_id=prd_id)

    def decompose_preview(self, prd_id: str) -> dict:
        # `create` is spelled here and nowhere a caller can reach: there is no parameter
        # for it, so no scripting form of `decompose` files anything.
        return self.call("decompose_prd", prd_id=prd_id, create=False)


def _keepalive_options() -> list[tuple[int, int, int]]:
    """SO_KEEPALIVE plus a short idle/interval/count where the platform names them."""
    import socket

    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    for name, value in ((idle, 30), (getattr(socket, "TCP_KEEPINTVL", None), 10),
                        (getattr(socket, "TCP_KEEPCNT", None), 3)):
        if name is not None:
            options.append((socket.IPPROTO_TCP, name, value))
    return options


class _Abandoned(httpx.ReadTimeout):
    """The deadline passed with the exchange still running: `client` is being closed behind it."""


def _wait_bounded(done: threading.Event, deadline: float) -> bool:
    """Whether `done` was set before `deadline` seconds.

    `Event.wait` takes the condition lock. On 2026-11-20 the drain's main thread
    sat in that acquire for 50 minutes while its worker stayed in `poll` (GRPH-1786).
    `is_set` reads the flag without that lock, and `time.sleep` returns whether or
    not the condition does, so this wait ends when the clock says it ends.

    The pause between looks starts at 1ms and doubles to 50ms (GRPH-2462). At a flat
    50ms, every reply that was not already there on the first look cost the caller a
    whole 50ms, however soon after it landed: a drain makes hundreds of calls a pass,
    and against the test suite's in-process server that sleep was half the run time of
    every test that drives the loop. A reply that takes seconds is still polled at 50ms.
    """
    if deadline < 0:
        deadline = 0.0
    end = time.monotonic() + deadline
    pause = 0.001
    while True:
        if done.is_set():
            return True
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(pause, remaining))
        pause = min(pause * 2, 0.05)


def _shutdown_pooled_sockets(client: httpx.Client) -> None:
    """`SHUT_RDWR` on every pooled socket so a blocked `poll` returns.

    `close()` from another thread does not interrupt `recv` on macOS (GRPH-1244).
    Shutdown does, once the connection exists. Best effort: a connect that has not
    reached a socket yet is left to the caller's deadline, which does not wait on it.
    """
    import socket

    transport = getattr(client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return
    found: list[Any] = []
    for attr in ("_connections", "_requests"):
        bag = getattr(pool, attr, None)
        if not bag:
            continue
        try:
            items = list(bag)
        except TypeError:
            continue
        for item in items:
            found.append(item)
            inner = getattr(item, "_connection", None)
            if inner is not None:
                found.append(inner)
    for obj in found:
        stream = getattr(obj, "_network_stream", None)
        sock = None
        if stream is not None and hasattr(stream, "get_extra_info"):
            try:
                sock = stream.get_extra_info("socket")
            except Exception:  # noqa: BLE001 - a socket we cannot see is skipped
                sock = None
        if sock is None and stream is not None:
            sock = getattr(stream, "_sock", None)
        if sock is None:
            continue
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _post_within(client: httpx.Client, url: str, body: dict, deadline: float) -> httpx.Response:
    """POST `body`, giving up after `deadline` seconds in TOTAL (GRPH-1179).

    httpx's timeouts bound each connect/read/write, not the exchange: a response that trickles
    a byte every few seconds never trips them. Streaming lets the clock be checked between
    chunks. Raises `httpx.ReadTimeout`, so callers treat it as any other transport failure.
    """
    start = time.monotonic()
    # A call that is still inside its own deadline is the loop working, not a silence.
    observe.touch_loop()
    # GRPH-1235: waiting for the HEADERS happens inside `stream().__enter__`, where the chunk
    # check below cannot reach. Cap every httpx phase at the deadline so that wait is bounded
    # too (the client's own 30s per-read timeout is the looser bound it replaces). No phase is
    # left at None: httpcore treats a missing read timeout as a blocking recv, which is the
    # `poll` the 2026-11-20 sample was stuck in.
    limit = min(deadline, getattr(client.timeout, "read", None) or deadline)
    # GRPH-1244: a peer that vanished without FIN/RST (half-open, e.g. over Tailscale) leaves the
    # request blocked in recv(), and `client.close()` from another thread does not interrupt that
    # on macOS. The exchange runs on a worker. The caller sleeps on the monotonic clock and
    # returns at the deadline even if that worker never sets `done` — `done.set` lives in
    # `finally`, which does not run while `poll` is still inside the `with`. Shutdown is attempted
    # so the worker can leave; the caller does not join it.
    timeout = httpx.Timeout(connect=limit, read=limit, write=limit, pool=limit)
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def _exchange() -> None:
        try:
            with client.stream("POST", url, json=body, timeout=timeout) as streamed:
                chunks: list[bytes] = []
                for chunk in streamed.iter_bytes():
                    chunks.append(chunk)
                    if time.monotonic() - start > deadline:
                        raise httpx.ReadTimeout(f"no complete reply within {deadline:g}s")
                headers = [(k, v) for k, v in streamed.headers.multi_items()
                           if k.lower() not in ("content-encoding", "content-length",
                                                "transfer-encoding")]
                outcome["response"] = httpx.Response(
                    streamed.status_code, headers=headers, content=b"".join(chunks),
                    request=streamed.request)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            outcome["error"] = exc
        finally:
            done.set()

    threading.Thread(target=_exchange, name="gbfleet-post", daemon=True).start()
    if not _wait_bounded(done, deadline):
        _shutdown_pooled_sockets(client)
        # Closing can itself block on the stuck connection; never let it hold the caller.
        threading.Thread(target=_close_quietly, args=(client,), daemon=True).start()
        observe.emit("call_timeout", url=url, deadline=deadline,
                     waited=round(time.monotonic() - start, 1))
        raise _Abandoned(f"no complete reply within {deadline:g}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["response"]


def _close_quietly(client: httpx.Client) -> None:
    try:
        client.close()
    except Exception:  # noqa: BLE001 - best effort on a connection already given up on
        logging.getLogger(__name__).debug("closing an abandoned client failed", exc_info=True)


def _text_of(result: dict) -> str:
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            return str(block.get("text") or "")
    return "the server reported a tool error with no message"


# --- a build server the seat grants --------------------------------------------------


#: The protocol version named in the handshake. The same string `gbfleet.mcp` answers with,
#: pinned equal by a test rather than imported from there: `mcp.py` imports THIS module, so
#: sharing the constant the other way round would be a cycle.
SHARED_PROTOCOL_VERSION = "2025-06-18"

#: One request to a granted server. `Graphban`'s own default, and short enough that a
#: browser tool that hangs costs a turn rather than the run.
SHARED_TIMEOUT = 30.0


@dataclass
class McpServer:
    """One MCP server the seat grants, spoken to as streamable HTTP (GRPH-997).

    **Transport only.** What gets advertised to a model, and turning every failure into a
    result it can read, is `gbagent.buildtools`; this class raises and knows nothing about
    models.

    **No allowlist here, and that is not an oversight.** `Graphban.allowed` exists because
    the supervisor holds a credential with authority over the ledger and PRD-22 §4 limits
    what it may do with it. A granted build server carries no ledger authority at all: it is
    a docs server or a browser, reached with the OPERATOR's own credential for it, and the
    grant is the exact name somebody typed at `--mcp-server` (`mcpshare.select` refuses a
    pattern and refuses the ledger's own names). The boundary is the seat file, and it is
    enforced where the file is written rather than again where it is read.

    **Not `Graphban` with a different URL, either.** That class appends `/api/mcp`, injects
    `project_id` into every call, and answers `structuredContent` only. A third-party server
    has its own endpoint, has never heard of a project, and answers `content` blocks — so
    reusing it would have meant un-pinning the tests that hold its shape.
    """

    name: str
    url: str
    #: The stanza's own headers, sent as given. These are the operator's credential for that
    #: server; nothing here logs them, and the reason a server failed is reported without them.
    headers: dict = field(default_factory=dict)
    timeout: float = SHARED_TIMEOUT
    #: Injected by tests via `httpx.MockTransport`, exactly as on `Graphban`: one code path.
    transport: httpx.BaseTransport | None = None
    _ids: Iterator[int] = field(default_factory=lambda: itertools.count(1), repr=False)
    _http: httpx.Client | None = field(default=None, repr=False)
    #: What the server issued at `initialize`, echoed on every later request.
    _session: str = field(default="", repr=False)

    def _client(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(
                timeout=self.timeout,
                transport=self.transport,
                # Both shapes are named because a streamable-HTTP server refuses (406) a
                # request that does not say it can take either — and which one it ANSWERS in
                # is its choice, not ours.
                headers={"Accept": "application/json, text/event-stream", **(self.headers or {})},
            )
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def initialize(self) -> None:
        """The handshake, best-effort.

        A server that keeps session state issues `Mcp-Session-Id` here and expects it back on
        every later request; Graphban's own does (`backend/app/mcp_server.py` sets it on the
        `initialize` reply and reads it on `tools/call`).

        Best-effort rather than fatal on purpose. A server that wants no handshake answers
        this with a JSON-RPC error, and the request that actually matters is the next one —
        so refusing to continue here would turn "this server is stateless" into "this grant
        is broken", which is the absence reading as a failure instead of as what it is.
        """
        try:
            self._rpc("initialize", {
                "protocolVersion": SHARED_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "gbagent", "version": __version__},
            }, label="initialize")
            self._notify("notifications/initialized")
        except (ServerUnreachable, ProtocolError):
            pass

    def list_tools(self) -> list[dict]:
        """The server's own manifest — name, description, inputSchema.

        Fetched rather than declared, for the reason `orient.build` gives: a copy of somebody
        else's tool contract goes stale quietly and is discovered as a model calling with
        arguments nobody accepts, at thirty seconds a turn.
        """
        tools = self._rpc("tools/list", {}, label="tools/list").get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool(self, tool: str, arguments: dict) -> dict:
        """The raw MCP result: `content` blocks, and `isError` when the server refused.

        **`isError` is returned, not raised.** A refusal here is an answer from a server with
        no authority over anything, and the caller hands it to a model that can read it and do
        something else. `Graphban.call` raises `ToolFailed` on the same flag because there a
        refusal means the ledger declined a change of state, which the caller must not treat
        as data.
        """
        return self._rpc("tools/call", {"name": tool, "arguments": arguments}, label=tool)

    def _send(self, body: dict, *, label: str) -> httpx.Response:
        """The single outbound request. There is no second one, for the reason `Graphban`
        gives: a door with two hinges is not a door."""
        headers = {"Mcp-Session-Id": self._session} if self._session else {}
        try:
            response = self._client().post(self.url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"{self.name}: {self.url}: {exc}") from exc
        if response.status_code >= 500:
            # Same split as `Graphban._rpc`: a 5xx is a server failing to answer, a 4xx is an
            # answer.
            raise ServerUnreachable(f"{self.name}: {self.url}: HTTP {response.status_code}")
        session = response.headers.get("mcp-session-id")
        if session:
            self._session = session
        return response

    def _rpc(self, method: str, params: dict, *, label: str) -> dict:
        request_id = next(self._ids)
        response = self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
            label=label,
        )
        if response.status_code not in (200, 202):
            raise ProtocolError(
                f"{self.name}: {label}: HTTP {response.status_code}: {response.text[:200]}"
            )
        payload = _json_reply(response)
        if payload is None:
            raise ProtocolError(f"{self.name}: {label}: reply was not JSON")
        if payload.get("id") != request_id:
            raise ProtocolError(
                f"{self.name}: reply id {payload.get('id')!r} does not match request "
                f"{request_id!r}"
            )
        if "error" in payload:
            err = payload["error"] or {}
            raise ProtocolError(f"{self.name}: {label}: {err.get('code')}: {err.get('message')}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ProtocolError(f"{self.name}: {label}: reply had no result object")
        return result

    def _notify(self, method: str) -> None:
        """A JSON-RPC notification: no id, no reply body, and a 2xx is the whole contract."""
        response = self._send({"jsonrpc": "2.0", "method": method}, label=method)
        if response.status_code >= 400:
            raise ProtocolError(f"{self.name}: {method}: HTTP {response.status_code}")


def _json_reply(response: httpx.Response) -> dict | None:
    """The JSON-RPC reply out of a response that may be in either of the two shapes.

    Graphban's server answers `application/json` and says so in its own docstring ("Single
    JSON responses (no SSE)"), but a granted server is somebody else's, and streamable HTTP
    lets it answer `text/event-stream` — where the reply is the last `data:` frame. Reading
    only `response.json()` would report a working server as unreadable, and the model would
    be told the grant was broken.
    """
    text = response.text or ""
    if "text/event-stream" in (response.headers.get("content-type") or ""):
        frames = [line[len("data:"):].strip() for line in text.splitlines()
                  if line.startswith("data:")]
        text = frames[-1] if frames else ""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None



# ---- the person's `gban` session (GRPH-1974) ---------------------------------------------------
#
# `gbfleet drain create` mints a drain's key AS THE PERSON, the way `gban setup` does, because a
# PRD-limited key (GRPH-1973) is minted by a human with write on the PRD's project. The
# supervisor's own credential (`Graphban` above) is an agent key and must not be able to mint
# one, so this is a second, separate holder with two fixed paths of its own and nothing else.
#
# `gban` is a separate distribution (cli/) and fleet cannot import it (PRD-22 D-e), so the two
# facts it keeps are read here directly: `$GRAPHBAN_HOME/session.json` (`refresh_token`) and
# `gban.json` (`url`). Read, never written — `gban login` owns both files.

#: Exchanges the stored refresh token for an access token. The presented token stays valid
#: (the server keys on `token_version`), so nothing is written back.
SESSION_REFRESH_PATH = "/api/auth/refresh"
#: Mints a key. Called once per `drain create`.
SESSION_API_KEYS_PATH = "/api/api-keys"
#: Adoption of a key minted before owners (GRPH-2722): the session mints a successor for the
#: key the machine holds, and records why a swap failed. Both POSTs, both about a key the
#: caller proves it holds by sending it.
SESSION_ADOPT_PATH = "/api/api-keys/adopt"
SESSION_ADOPT_FAILED_PATH = "/api/api-keys/adopt/failed"
#: Renews an idled-out agent key from the session (GRPH-P137). The box refuses a live key,
#: so this cannot rotate a key something is using.
SESSION_RENEW_PATH = "/api/api-keys/renew"
SESSION_PATHS: frozenset[str] = frozenset({
    SESSION_REFRESH_PATH, SESSION_API_KEYS_PATH, SESSION_ADOPT_PATH,
    SESSION_ADOPT_FAILED_PATH, SESSION_RENEW_PATH})
#: The successor's first call, made WITH the successor key (not the session). Once answered,
#: the server revokes the adopted key when nothing has used it for the idle window (GRPH-2812).
ADOPT_CONFIRM_PATH = "/api/api-keys/adopt/confirm"
#: The one READ the session makes: a PRD's coverage (status and `shaped`), which
#: `drain create` checks before it mints (GRPH-1975). A GET, so it cannot write.
SESSION_COVERAGE_PATH = "/api/prds/{prd}/coverage"
#: `drain remove` / `drain rekey` (GRPH-1976): the key list (ids, prefixes, `last_used`, the
#: first-call signal) is a GET on `SESSION_API_KEYS_PATH`; a revoke is a DELETE on one key.
#: No other DELETE is possible through the session.
SESSION_REVOKE_PATH = "/api/api-keys/{id}"

GBAN_HOME_ENV = "GRAPHBAN_HOME"
#: The tiers `gban setup` mints with. The server adds `fleet` to a PRD-limited key anyway.
DRAIN_KEY_TIERS = ["fleet", "prd"]


class NoSession(RuntimeError):
    """No stored `gban` session, or one the server will not renew. Nothing was minted."""


def gban_home() -> Path:
    return Path(os.environ.get(GBAN_HOME_ENV) or (Path.home() / ".graphban"))


def _gban_file(name: str) -> dict:
    try:
        loaded = json.loads((gban_home() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def gban_url() -> str:
    """The server `gban login` recorded, or "". A default, never an override of `--server`."""
    return str(_gban_file("gban.json").get("url") or "").strip()


@dataclass
class LedgerSession:
    """The person's session on one server: an access token held in memory, nothing on disk."""

    base_url: str
    #: Empty until `open` has exchanged the refresh token. `default_factory`, not a literal:
    #: bandit reads `token=""` as a hard-coded password (B105/B106).
    token: str = field(default_factory=str, repr=False)
    transport: httpx.BaseTransport | None = None
    timeout: float = 30.0

    @classmethod
    def open(cls, base_url: str, *,
             transport: httpx.BaseTransport | None = None) -> "LedgerSession":
        """One refresh exchange. Raises `NoSession` before any network when nothing is stored."""
        stored = str(_gban_file("session.json").get("refresh_token") or "")
        if not stored:
            raise NoSession("no stored gban session")
        session = cls(base_url=base_url.rstrip("/"), transport=transport)
        try:
            pair = session._post(SESSION_REFRESH_PATH, {"refresh_token": stored}, auth=False)
        except ToolFailed as exc:
            if exc.code in ("401", "403"):
                raise NoSession(f"the server would not renew the gban session ({exc})") \
                    from exc
            raise
        token = str(pair.get("access_token") or "")
        if not token:
            raise NoSession("the server returned no access token")
        session.token = token
        return session

    def mint_prd_key(self, prd: str, label: str, *, project: str = "") -> dict:
        """A key limited to `prd` (GRPH-1973). Returns the server's reply, `plaintext` included.

        The caller must write `plaintext` to an owner-only file and print only `id`.
        """
        body: dict[str, Any] = {"name": label, "prd_id": prd, "expires_in_days": None,
                                "tool_tiers": list(DRAIN_KEY_TIERS), "origin": "fleet"}
        if project:
            body["project_id"] = project
        return self._post(SESSION_API_KEYS_PATH, body)

    def prd_coverage(self, prd: str) -> dict:
        """The PRD's `prd_coverage` reply: `status`, `shaped` and the rest. Writes nothing."""
        payload = self._request("GET", SESSION_COVERAGE_PATH.format(prd=quote(prd, safe="")))
        return payload if isinstance(payload, dict) else {}

    def list_keys(self) -> list[dict]:
        """The person's keys as the registry shows them: id, prefix, `last_used`, `revoked`.
        Never a plaintext — the server stores only a hash."""
        payload = self._request("GET", SESSION_API_KEYS_PATH)
        return [row for row in payload if isinstance(row, dict)] \
            if isinstance(payload, list) else []

    def adopt_key(self, key: str) -> dict:
        """Ask for a session-owned successor of `key` (GRPH-2722). `{state: owned}` or
        `{state: minted, id, adopts_key_id, plaintext}`; the old key stays live."""
        return self._post(SESSION_ADOPT_PATH, {"key": key})

    def report_adoption_failure(self, key: str, error: str) -> dict:
        """Mark `key` 'adoption failing' with `error` on the keys page. Nothing retries."""
        return self._post(SESSION_ADOPT_FAILED_PATH, {"key": key, "error": error[:2000]})

    def revoke_key(self, key_id: str) -> None:
        """`DELETE /api/api-keys/{id}`: soft and idempotent on the server (GRPH-788)."""
        self._request("DELETE", SESSION_REVOKE_PATH.format(id=quote(key_id, safe="")))

    def _request(self, method: str, path: str) -> Any:
        """A GET or a DELETE with the access token. The JSON reply, or None for an empty one."""
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as http:
                response = http.request(method, self.base_url + path,
                                        headers={"Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"could not reach {self.base_url}: {exc}") from exc
        if not response.content:
            payload: Any = None
        else:
            try:
                payload = response.json()
            except ValueError:
                payload = {"detail": response.text[:400]}
        if response.status_code >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            raise ToolFailed(path, code=str(response.status_code),
                             message=str(detail or f"HTTP {response.status_code}"))
        return payload

    def _post(self, path: str, body: dict, *, auth: bool = True) -> dict:
        if path not in SESSION_PATHS:
            raise NotPermitted(f"the gban session may not POST {path!r}")
        headers = {"Authorization": f"Bearer {self.token}"} if auth else {}
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as http:
                response = http.post(self.base_url + path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ServerUnreachable(f"could not reach {self.base_url}: {exc}") from exc
        try:
            payload = response.json()
        except ValueError:
            payload = {"detail": response.text[:400]}
        if response.status_code >= 400:
            detail = payload.get("detail") if isinstance(payload, dict) else payload
            if isinstance(detail, dict):
                detail = detail.get("message") or json.dumps(detail)
            raise ToolFailed(path, code=str(response.status_code),
                             message=str(detail or f"HTTP {response.status_code}"))
        return payload if isinstance(payload, dict) else {}


# ---- adoption of keys minted before owners (GRPH-2722) ----------------------------------------


@dataclass
class Adoption:
    """What one adoption attempt did. `key` is the key this run should use from here on.

    `state`:
    - `adopted` — the successor answered its first call and was written where the old one was.
    - `unsaved` — the successor answered but writing it failed, so the file keeps the old key;
      `key` is the successor, good for this run, and `detail` says what to do.
    - `failed` — the successor did not answer, or the server refused; the old key is still
      live and in use, and the failure was recorded on it where the server could be told.
    - `owned` — the key already has an owner: nothing to adopt.
    - `dead` — the server holds no live key by that value: nothing to adopt.
    - `skipped` — no session here, or no server reachable: nothing was tried.
    """

    state: str
    key: str
    detail: str = ""


def _confirm_successor(base_url: str, key: str, *, transport: httpx.BaseTransport | None,
                       timeout: float) -> str:
    """The successor's first call. "" on success, else why it failed."""
    try:
        with httpx.Client(timeout=timeout, transport=transport) as http:
            response = http.post(base_url.rstrip("/") + ADOPT_CONFIRM_PATH,
                                 headers={"X-API-Key": key})
    except httpx.HTTPError as exc:
        return f"the new key's first call did not reach {base_url}: {exc}"
    if response.status_code != 200:
        return (f"the new key's first call was refused: HTTP {response.status_code} "
                f"{response.text[:200]}")
    return ""


def adopt_in_place(base_url: str, key: str, write, *,
                   transport: httpx.BaseTransport | None = None,
                   open_session=None, timeout: float = 15.0) -> Adoption:
    """Swap `key`, if it was minted before owners, for one owned by this machine's session.

    The order is the owner decision (2026-12-21): mint the successor, make its first call
    (after which the server revokes the old key once it has gone unused for the idle window,
    so another machine holding it keeps working — GRPH-2812), and only then `write(new_key)`
    into the key file — so until the swap is proven every call uses the old key. A failure is never a
    retry loop and never blocks: the run keeps the old key, the server is told why, and the
    next run tries again (owner decision 2026-12-22). Never raises for a network problem.
    """
    key = (key or "").strip()
    if not key.startswith("gb_sk_"):
        return Adoption("skipped", key, "not a minted agent key")
    opener = open_session or LedgerSession.open
    try:
        session = opener(base_url, transport=transport)
    except NoSession as exc:
        return Adoption("skipped", key, f"no gban session on this machine ({exc})")
    except (ServerUnreachable, ToolFailed) as exc:
        return Adoption("skipped", key, str(exc))
    try:
        out = session.adopt_key(key)
    except ServerUnreachable as exc:
        return Adoption("skipped", key, str(exc))
    except ToolFailed as exc:
        if exc.code in ("404", "410"):
            return Adoption("dead", key, str(exc))
        # 401/422 were recorded on the old key by the server itself.
        return Adoption("failed", key, str(exc))
    if out.get("state") != "minted" or not out.get("plaintext"):
        return Adoption("owned", key)
    successor = str(out["plaintext"])
    error = _confirm_successor(base_url, successor, transport=transport, timeout=timeout)
    if error:
        try:
            session.report_adoption_failure(key, error)
        except (ServerUnreachable, ToolFailed):
            pass  # the run carries on regardless; the next run tries again
        return Adoption("failed", key, error)
    try:
        write(successor)
    except OSError as exc:
        return Adoption("unsaved", successor,
                        f"the new key could not be written ({exc}); this run uses it, the next "
                        "start tries again, and `gban setup` mints a fresh one")
    return Adoption("adopted", successor, str(out.get("id") or ""))


# ---- Idle expiry and renewal (GRPH-P137, GRPH-2721) ------------------------------------------
#
# An agent key a session owns is revoked once nothing has used it for the box's idle window
# (12 or 24 hours). The box says so in a field (`detail.revoked_act == "idle"`), and the holder
# renews it from this machine's gban session: one refresh, one `POST /api/api-keys/renew`, the
# new key written where the old one was. A live key is never rotated — the box refuses — so a
# process cannot be caught holding a key that changed under it.

#: old key -> its successor, for this process. The planner and the supervisor share one key;
#: whichever is refused first renews it, and the other reads the successor from here rather
#: than asking the box to renew a key that already has one.
_renewed: dict[str, str] = {}
_renew_lock = threading.Lock()

#: `gbfleet service install` writes the key to `<name>.env`, which a unit names this way.
_SERVICE_NAME_ENV = "GBFLEET_SERVICE_NAME"
_SERVICE_CREDENTIAL_ENV = "GBFLEET_SERVICE_CREDENTIAL"
_FLEET_KEY_ENV = "GBFLEET_API_KEY"


def _revoked_act(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return str(detail.get("revoked_act") or "") if isinstance(detail, dict) else ""


def current_key(key: str) -> str:
    """The key to hand on now: `key`, or what it was renewed to in this process (followed
    along the chain). A child spawned after a renewal must not be given the dead key."""
    seen = set()
    while key in _renewed and key not in seen:
        seen.add(key)
        key = _renewed[key]
    return key


def _session_sid() -> str:
    stored = str(_gban_file("session.json").get("refresh_token") or "")
    try:
        part = stored.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return ""
    return str(claims.get("sid") or "") if isinstance(claims, dict) else ""


def renew_idle_key(base_url: str, old_key: str, *,
                   transport: httpx.BaseTransport | None = None) -> str:
    """The successor of an idled-out key, minted from this machine's gban session.

    Raises `KeyDead` with one line naming why and `gban login` when it cannot be renewed.
    """
    with _renew_lock:
        if old_key in _renewed:
            return current_key(old_key)
        sid = _session_sid()
        named = f"gban session {sid}" if sid else "gban session"
        try:
            session = LedgerSession.open(base_url, transport=transport)
        except NoSession as exc:
            if not _gban_file("session.json").get("refresh_token"):
                raise KeyDead("gbfleet: the agent key idled out and this machine has no gban "
                              "session to renew it from; run `gban login` on this machine") \
                    from exc
            raise KeyDead(f"gbfleet: the agent key idled out and the {named} on this machine "
                          "is signed out; run `gban login` on this machine") from exc
        except ToolFailed as exc:
            raise KeyDead(f"gbfleet: the agent key idled out and the {named} could not be "
                          f"refreshed ({exc}); run `gban login` on this machine") from exc
        try:
            got = session._post(SESSION_RENEW_PATH, {"key": old_key})
        except ToolFailed as exc:
            raise KeyDead(f"gbfleet: the agent key idled out and the {named} could not renew "
                          f"it ({exc}); run `gban login` on this machine") from exc
        new_key = str(got.get("plaintext") or "")
        if not new_key:
            raise KeyDead(f"gbfleet: the agent key idled out and the {named} returned no key; "
                          "run `gban login` on this machine")
        _renewed[old_key] = new_key
        write_renewed_key(old_key, new_key)
        logging.getLogger(__name__).warning(
            "gbfleet: the agent key idled out and was renewed from the %s", named)
        return new_key


def write_renewed_key(old_key: str, new_key: str) -> list[str]:
    """Put the new key where the old one was. Returns the places written.

    - this process's `$GBFLEET_API_KEY`, which every child it spawns inherits;
    - the service's `<name>.env` (or the one it borrows) when it holds the old key;
    - `$GRAPHBAN_HOME/supervisor.json`, for every project `gban setup` stored it under.
    A place that does not hold the old key is left alone.
    """
    written: list[str] = []
    if os.environ.get(_FLEET_KEY_ENV) == old_key:
        os.environ[_FLEET_KEY_ENV] = new_key
        written.append(f"${_FLEET_KEY_ENV}")
    name = os.environ.get(_SERVICE_CREDENTIAL_ENV) or os.environ.get(_SERVICE_NAME_ENV) or ""
    if name and not any(c in name for c in "/\\") and not name.startswith("."):
        from . import service as service_mod

        env_path = service_mod.env_path_for(name)
        try:
            held = env_path.read_text(encoding="utf-8")
        except OSError:
            held = ""
        if f"{_FLEET_KEY_ENV}={old_key}" in held.splitlines():
            from types import SimpleNamespace

            service_mod.write_env(SimpleNamespace(env_path=env_path), new_key)  # type: ignore[arg-type]
            written.append(str(env_path))
    path = gban_home() / "supervisor.json"
    blob = _gban_file("supervisor.json")
    keys = blob.get("keys") if isinstance(blob.get("keys"), dict) else {}
    hit = [project for project, value in keys.items() if value == old_key]
    if hit:
        for project in hit:
            keys[project] = new_key
        _write_private_json(path, {**blob, "keys": keys})
        written.append(str(path))
    return written


def _write_private_json(path: Path, payload: dict) -> None:
    """Atomic and owner-only, the way `gban` writes this file (fleet cannot import gban)."""
    from .hostos import restrict_to_owner

    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=1, sort_keys=True)
            fh.write("\n")
        restrict_to_owner(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    restrict_to_owner(path)
