"""The parallel scheduler of a multi-scope drain (GRPH-2396, P122 "Parallel scheduler").

Each cycle the drain fills seats with ready work across ALL its scopes:

- **Work units are the server's collision clusters, computed across the whole project.** One
  unscoped `collision_clusters` call, not one per scope: `prd_id` filters the pool BEFORE the
  partition, so two PRDs editing one file each read as a free cluster of their own and two
  seats would build that file at once. Partitioned project-wide they are one cluster, and one
  cluster is one seat. Members outside the drain's scopes are then dropped from each cluster.
  What is left of one cluster still collides with nothing left of another (the partition is a
  transitive closure), so restricting afterwards only ever serializes MORE, never less.
- **Seat count = min(ready non-colliding clusters, host capacity, drain `max_workers`,
  per-scope ceilings).** Every free seat goes to ready work, whichever scope it belongs to.
- **Order when clusters outnumber seats:** a line fix that unblocks other work first (the shape
  a red-CI repair takes), then each scope's explicit priority (lower number first; a scope with
  none after every numbered one), then the oldest ready item. The server annotates the first
  and last of those on every cluster (`blocking_line_fix`, `oldest_ready`); priority is the
  drain record's.

**A drain's own seat on a file holds that file for the drain.** The server lets a SOFT overlap
through (GRPH-1389: a plain source file git can merge is claimable, and said, so two separate
drains do not block each other). Inside one drain that is exactly the acceptance's failure:
seat 1 claims PRD A's item, it leaves the pool, and PRD B's item on the same file is a free
cluster again. A cluster whose `soft_overlap` names one of this drain's live seats is
therefore held here. When the caller cannot say which agents are its seats, every soft overlap
holds — "not known to be ours" is not "known to be someone else's".

Pure apart from `owners` and `cycle`, which read the ledger: the decision itself is a function
of what the server said, so it is tested without a server.

**The owner map is read at most once per cycle (GRPH-2410).** `owners` is four full-row sweeps
of every open item in the project. One `until` cycle asks for the divvy up to three times (the
seat count, its re-read before a mint, the delegation), so the loop holds a `CycleOwners` for
the cycle and every `arrange` in it uses that one read. It is made fresh each cycle and never
outlives one: an item that changed PRD, or a scope added to the record, is seen next cycle.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

#: The statuses a cluster member can be in (the server's pool: claimable plus review).
CLUSTER_STATUSES = ("next", "backlog", "in_progress", "review")

#: What `held_by` says for a cluster this drain holds because one of its own seats is on it.
OWN_SEAT = "drain-seat"


@dataclass(frozen=True)
class Scope:
    """One scope of a drain record: a PRD or a line, with its scheduling settings."""

    key: str
    kind: str = "prd"
    priority: int | None = None
    max_seats: int | None = None

    @classmethod
    def from_record(cls, row: dict) -> "Scope":
        """A scope as `fleet_status.drains[].scopes[]` returns it (GRPH-2394)."""
        priority = row.get("priority")
        ceiling = row.get("max_seats")
        return cls(
            key=str(row.get("scope") or ""),
            kind="line" if row.get("kind") == "line" else "prd",
            priority=priority if isinstance(priority, int) and not isinstance(priority, bool)
            else None,
            max_seats=ceiling if isinstance(ceiling, int) and not isinstance(ceiling, bool)
            else None,
        )

    def rank(self) -> tuple[int, int]:
        """Lower sorts first. No priority sorts after every number (the record's rule)."""
        return (0, self.priority) if self.priority is not None else (1, 0)


@dataclass
class Plan:
    """What one cycle decided: the clusters that get a seat, in order, and what bound it.

    `bound` names the limit that stopped the walk — `work` when every free cluster got a seat,
    else `max_workers`, `host` or `ceiling`. `capped` lists the scopes whose ceiling turned a
    ready cluster away this cycle, so an idle scope says why."""

    chosen: list[dict] = field(default_factory=list)
    free: int = 0
    slots: int = 0
    bound: str = "work"
    capped: list[str] = field(default_factory=list)


def owners(planner, scopes: Iterable[Scope],
           ready: dict[str, set[str]] | None = None) -> dict[str, list[str]]:
    """Item key -> the drain's scope keys it belongs to. One sweep for every scope.

    A sweep per STATUS, not per scope, so the cost does not grow with the drain. An item on a
    PRD and a line in the same drain belongs to both.

    `ready` is filled with each LINE scope's unheld, unblocked `next` items (GRPH-2816). A
    PRD scope's are read by its own scope pass; a line scope has none."""
    prds = {s.key for s in scopes if s.kind == "prd"}
    lines = {s.key for s in scopes if s.kind == "line"}
    out: dict[str, list[str]] = {}
    if ready is not None:
        ready.update({s.key: set() for s in scopes})
    if not prds and not lines:
        return out
    for status in CLUSTER_STATUSES:
        got = planner.call("search_items", status=status, fields="full", limit=10_000)
        for row in (got or {}).get("results") or []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            mine = []
            if row.get("prd_id") in prds:
                mine.append(str(row["prd_id"]))
            if row.get("line_id") in lines:
                mine.append(str(row["line_id"]))
            if mine and ready is not None and _ready_row(row):
                # GRPH-3798. Every scope's ready items are noted, not only a line's: the
                # cycle ledger can then name a ready ticket in scope that was not started
                # and the ticket or seat holding it.
                for key in mine:
                    ready[key].add(str(row["id"]))
            if mine:
                out[str(row["id"])] = mine
    return out


def _ready_row(row: dict) -> bool:
    """A `next` row nobody holds and nothing it carries blocks."""
    return (row.get("status") == "next" and not row.get("claimed_by")
            and not row.get("blocker") and not row.get("blocked_by"))


class CycleOwners:
    """`owners` for ONE cycle: read on first use, then the same map for the rest of the cycle.

    A read that fails raises and caches nothing, so the caller fails the cycle exactly as an
    uncached read would — no seat is ever placed on a stale or empty map. Never reuse one
    across cycles: build a new one, with that cycle's scopes, at the top of each."""

    def __init__(self, scopes: Iterable[Scope]):
        self.scopes = list(scopes)
        self.reads = 0
        self._map: dict[str, list[str]] | None = None
        #: Line scope key -> its ready `next` items, once the map is read.
        self.ready: dict[str, set[str]] = {}

    def get(self, planner) -> dict[str, list[str]]:
        if self._map is None:
            ready: dict[str, set[str]] = {}
            self._map = owners(planner, self.scopes, ready)
            self.ready = ready
            self.reads += 1
        return self._map


def scoped(clusters: Iterable[dict], scopes: Iterable[Scope],
           owner: dict[str, list[str]]) -> list[dict]:
    """The project-wide clusters restricted to the drain's members, each tagged with the
    scopes it serves (`scopes`, best priority first). A cluster with no member in the drain
    is dropped; a held cluster stays held, so the drain can still say who holds it."""
    by_key = {s.key: s for s in scopes}
    out: list[dict] = []
    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        members = [i for i in cluster.get("items") or [] if isinstance(i, str) and i in owner]
        if not members:
            continue
        serving = sorted({k for i in members for k in owner[i] if k in by_key},
                         key=lambda k: (by_key[k].rank(), k))
        out.append({**cluster, "items": members, "scopes": serving})
    return out


def hold_own_seats(clusters: list[dict], ours: set[str] | None) -> list[dict]:
    """Hold a cluster one of this drain's live seats already overlaps (module docstring).

    `ours is None` means the caller cannot say which agents are its seats: every soft overlap
    then holds."""
    out = []
    for cluster in clusters:
        soft = [o for o in cluster.get("soft_overlap") or [] if isinstance(o, dict)]
        # GRPH-2841. A `review` row names an ITEM in review, not a seat: no seat is building
        # that file, so it never holds — even when the caller cannot say which seats are ours.
        mine = [o for o in soft if not o.get("review")
                and (ours is None or o.get("by") in ours)]
        if not mine or cluster.get("held_by"):
            out.append(cluster)
            continue
        out.append({
            **cluster,
            "held_by": [OWN_SEAT],
            "held_because": list(cluster.get("held_because") or []) + [
                {"area": o.get("area"), "reserved": o.get("reserved"), "by": o.get("by"),
                 "rule": f"this drain's seat {o.get('by')} holds {o.get('reserved')}"}
                for o in mine
            ],
        })
    return out


def hold_leased(clusters: list[dict], leased: dict[str, dict] | None) -> list[dict]:
    """Hold a cluster another host attached to this drain has leased (GRPH-2411, "Outposts").

    `leased` is item -> `{"host", "free_in"}` for every item another host holds live, read
    from the drain record this cycle. Such a cluster is not this host's to seat, so it is held
    and counted as nobody's free work here. The server's grant is still the arbiter: a lease
    taken since the read is refused at `cluster_lease`, never seated twice."""
    if not leased:
        return clusters
    out = []
    for cluster in clusters:
        hits = [leased[i] for i in cluster.get("items") or [] if i in leased]
        if not hits or cluster.get("held_by"):
            out.append(cluster)
            continue
        hosts = sorted({str(h.get("host") or "another host") for h in hits})
        waits = [h["free_in"] for h in hits if isinstance(h.get("free_in"), int)]
        out.append({**cluster, "held_by": [f"host {h}" for h in hosts],
                    **({"free_in": min(waits)} if waits else {})})
    return out


def rank(cluster: dict, by_key: dict[str, Scope]) -> tuple:
    """Blocking line fix, then the best scope priority, then the oldest ready item.

    A cluster with no `oldest_ready` (nothing ready, or a server that does not annotate)
    sorts last within its priority: an unknown age is not the oldest."""
    priorities = [by_key[k].rank() for k in cluster.get("scopes") or [] if k in by_key]
    best = min(priorities) if priorities else (2, 0)
    age = cluster.get("oldest_ready")
    return (not bool(cluster.get("blocking_line_fix")), best,
            (0, str(age)) if age else (1, ""))


def order(clusters: list[dict], scopes: Iterable[Scope]) -> list[dict]:
    """Stable, so the server's own order breaks a full tie."""
    by_key = {s.key: s for s in scopes}
    return sorted(clusters, key=lambda c: rank(c, by_key))


def base_branch(ref: str) -> str:
    """The branch a wave base ref names: "origin/main" is "main".

    `supervisor.resolve_wave_base` only ever answers `<remote>/<branch>`, or "" for a
    repository with no remote. One leading segment is the remote; the rest is the branch,
    slashes kept ("origin/release/1.2" is "release/1.2"). A ref with no slash is already
    a branch."""
    remote, slash, branch = (ref or "").partition("/")
    return branch if slash else remote


def natural(key: str) -> tuple:
    """Order item keys by their numbers: G-999 before G-1000. A tie-break, never an age."""
    return tuple((0, int(part), "") if part.isdigit() else (1, 0, part)
                 for part in re.split(r"(\d+)", str(key)) if part)


def same_commit(a, b) -> bool:
    """Git abbreviates. A prefix of seven or more names the same commit."""
    x, y = str(a or "").strip().lower(), str(b or "").strip().lower()
    if len(x) < 7 or len(y) < 7:
        return bool(x) and x == y
    return x.startswith(y) or y.startswith(x)


@dataclass
class Verification:
    """A read-only replay of one project's verification queue (GRPH-2955).

    Opt a project in by listing its exact --project ID in GB_VERIFY_OBSERVE_PROJECTS
    (comma separated). Nothing here claims a lease, pushes, or starts a job.
    The optional state/verification-capacity.json is a measured snapshot, e.g.
    {"core":{"github.com/org/repo":{"main":{"expires_at":1798143000,"free_runners":2,
      "heads":{"<sha>":{"demand":1,"pending_updates":0}}}}}}.
    The keys are the project ID, then the repository exactly as the roster's drain record
    spells it (`fleet_status` `drains[].repo`: host, owner and name, "github.com/org/repo",
    not "org/repo"), then the base BRANCH ("main", "release/1.2"). The loop holds the base
    as the ref it cuts from ("origin/main"); `start` drops the remote once, so a sample
    keyed by the branch matches. Expiry is Unix seconds. An unmeasured head or pool has no
    capacity verdict.
    """

    project: str
    agent: str
    base: str
    rows: dict[str, dict]
    checked: dict[str, tuple[str, str]]
    drains: list[dict] = field(default_factory=list)
    capacity: dict = field(default_factory=dict)
    withheld: dict[str, str] = field(default_factory=dict)
    delegated: set[str] = field(default_factory=set)
    spend: dict = field(default_factory=dict)

    @classmethod
    def start(cls, project: str, agent: str, base: str, rows: list[dict]) -> Verification | None:
        if not rows or not project:
            return None
        enabled = {p.strip() for p in os.environ.get("GB_VERIFY_OBSERVE_PROJECTS", "").split(",")}
        if project not in enabled:
            return None
        # Called BEFORE review.staff_every_row may widen the usual P143 pass.
        found = {r["id"]: r for r in rows if r.get("id") and r.get("project_id") == project}
        if not found:
            return None
        return cls(project, agent, base_branch(base), found,
                   dict.fromkeys(found, ("unread", "")))

    def read_capacity(self, state: Path | None) -> None:
        self.capacity = {}
        if state is None:
            return
        try:
            data = json.loads((state / "verification-capacity.json").read_text())
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and isinstance(data.get(self.project), dict):
            self.capacity = data[self.project]

    def _measurement(self, repo: str, head: str, now: float):
        """A missing, expired or malformed sample cannot create runner slots."""
        def obj(value):
            return value if isinstance(value, dict) else {}

        def count(value, minimum=0):
            return value if type(value) is int and value >= minimum else None

        pool = obj(obj(self.capacity.get(repo)).get(self.base))
        expires = pool.get("expires_at")
        if (not repo or not self.base or type(expires) not in (int, float)
                or not now < expires < float("inf")):
            return None, None, None
        estimate = obj(obj(pool.get("heads")).get(head)) if head else {}
        return (count(pool.get("free_runners")), count(estimate.get("demand"), 1),
                count(estimate.get("pending_updates")))

    def decisions(self, scopes: list[Scope], now: float) -> list[dict]:
        """Prefer unblocking work, then ready updates, lower demand and longer in review.

        A review claim is distinct from the builder named by claimed_by. Only the
        live ledger merger for this scope may be the prospective submitter. The
        next cycle reconstructs the plan from scratch, including lease expiry.

        AGE is the row's `review_since`: when its stay in review began, which the review
        listing carries from the server's stage record. `claimed_at` is the build lease
        stamp and is not an age: a heartbeat moves it and a row in review has it empty.
        A row without `review_since` (a server that does not send it, or a row that
        entered review before the record existed) has an unknown age. It is not ranked
        as the youngest, and not as the oldest either: unless every candidate has an age,
        age orders nothing this cycle, `age_order` says `unknown`, and the tie falls to
        the item number.

        A LAPSED lease never holds a row by itself. The server keeps an expired lease
        row until another host takes it, and no host takes a lease for a row already in
        review, so "wait for the takeover" would wait forever. The lease is reported
        (`lease`, `lease_head`, `lease_branch`). It holds only where the dead host may
        have left work the remote does not have: the head the lease recorded is not the
        head just checked, and the checked head is not a commit gbfleet recorded on the
        item (the GRPH-2990 rule), or the lease has a branch and recorded no head.
        """
        from .spend import drain_verdict
        from .supervisor import _pushed_heads

        allowed = {(s.kind, s.key) for s in scopes}
        records, leased = {}, {}
        for record in self.drains:
            if record.get("project_id") != self.project:
                continue
            # A joined drain supplies its own latest verdict (including a failed
            # read). Single-scope runs use the same verdict from the cached record.
            spend = self.spend or drain_verdict(record.get("spend"))
            for scope in record.get("scopes") or []:
                scope_id = (scope.get("kind"), scope.get("scope"))
                if scope_id in allowed:
                    records[scope_id] = (record, spend)
            for lease in record.get("leases") or []:
                if lease.get("item") in self.rows:
                    leased[lease["item"]] = lease

        def scope_of(row):
            return ("line", row["line_id"]) if row.get("line_id") else ("prd", row.get("prd_id"))

        scoped = [row for row in self.rows.values() if scope_of(row) in allowed]
        unblocks = Counter()
        for row in scoped:
            deps = row.get("blocked_by")
            # The normal review pass already read the dependency page. Its
            # memoized refusal names the blockers when full rows omit them.
            refusal = self.withheld.get(row["id"], "")
            prefix = "dependencies_open: depends on "
            if deps is None and refusal.startswith(prefix):
                deps = refusal[len(prefix):].partition(", which ")[0].split(", ")
            unblocks.update(deps or [])
        queue = []
        submitted = {}
        ages = {row["id"]: row.get("review_since") for row in scoped}
        ages = {key: age if type(age) in (int, float) and age > 0 else None
                for key, age in ages.items()}
        aged = bool(ages) and None not in ages.values()
        for row in scoped:
            key = row["id"]
            kind, scope = scope_of(row)
            record, spend = records.get((kind, scope), ({}, {}))
            repo = row.get("repo") or record.get("repo")
            ci, head = self.checked[key]
            lease = leased.get(key, {})
            # Expired, and its host left a branch behind. Information, not a hold.
            lapsed = lease.get("live") is False and bool(lease.get("branch"))
            merger = record.get("merger") or {}
            owner = merger.get("agent_id") if merger.get("live") is True else None
            reconsider = "next_cycle"
            free, demand, pending = self._measurement(repo, head, now)

            reason = spend.get("stop_all") or (spend.get("stopped") or {}).get(scope)
            if row.get("review_claimed_by"):
                owner, reason = row["review_claimed_by"], "review in progress"
            elif lease.get("live") is True:
                owner, reason = lease.get("agent_id"), "outstanding delegation"
                reconsider = lease.get("expires_at") or reconsider
            elif key in self.delegated:
                reason = "outstanding delegation"
                owner = self.agent
            elif not reason:
                reason = (self.withheld.get(key) or row.get("review_needs_person")
                          or row.get("blocker") or ("blocked dependency" if row.get("blocked_by") else ""))
            if not reason:
                if ci == "pending":
                    reason = "verification in progress"
                elif ci == "green":
                    reason = "already verified"
                elif ci != "unknown" or not head:
                    reason = f"P143 check: {ci}"
                elif lapsed and not lease.get("head"):
                    reason = (f"lapsed lease of {lease.get('host') or 'a host'} on "
                              f"{lease['branch']} recorded no head")
                elif (lapsed and not same_commit(lease["head"], head)
                      and not any(same_commit(known, head)
                                  for known in _pushed_heads(row.get("evidence")))):
                    reason = (f"head moved: lapsed lease of {lease.get('host') or 'a host'} "
                              f"recorded {str(lease['head'])[:12]}, and the checked head is "
                              "not a commit recorded on the item")
                elif record.get("repo") and record["repo"] != repo:
                    reason = "outside the drain repository"
                elif not owner:
                    reason = "no live merger lease"
                elif owner != self.agent:
                    reconsider = merger.get("expires_at") or reconsider
            # Two scoped items can share a PR. An already running head wins
            # even when its sibling sorts earlier or the runner data are stale.
            if head and ci in ("pending", "green"):
                submitted[repo, head] = owner
            repair = kind == "line" and row.get("kind") == "fix"
            priority = (not repair, -unblocks[key], bool(pending), demand or float("inf"),
                        ages[key] if aged else 0, natural(key))
            queue.append((priority, dict(item=key, project_id=self.project, repo=repo,
                                         base=self.base, head=head, ci=ci, owner=owner,
                                         lease=("live" if lease.get("live") is True
                                                else "lapsed" if lease else None),
                                         lease_head=lease.get("head"), lease_branch=lease.get("branch"),
                                         review_since=ages[key] or "unknown",
                                         age_order="measured" if aged else "unknown",
                                         reconsider=reconsider, reason=reason, demand=demand,
                                         pending_updates=pending, free_runners=free,
                                         capacity="unknown" if free is None else "measured")))
        # Compute the same queue on either host. A foreign owner's place in it
        # consumes the same measured demand even though this host would wait.
        left = {}
        result = []
        for _, candidate in sorted(queue, key=lambda entry: entry[0]):
            repo, head = candidate["repo"], candidate["head"]
            demand, free = candidate["demand"], candidate["free_runners"]
            if candidate["reason"]:
                decision = "hold"
            elif (repo, head) in submitted:
                candidate["owner"] = submitted[repo, head]
                decision, candidate["reason"] = "hold", "same head already queued"
            elif free is None or demand is None or candidate["pending_updates"] is None:
                decision, candidate["reason"] = "unknown", "capacity, demand or pending updates unknown"
            elif demand > left.setdefault(repo, free):
                decision, candidate["reason"] = "hold", "runner demand exceeds capacity"
            else:
                left[repo] -= demand
                submitted[repo, head] = candidate["owner"]
                if candidate["owner"] != self.agent:
                    decision, candidate["reason"] = "hold", "another merger"
                else:
                    decision = "admit"
                    candidate["reason"] = ("consolidate pending updates after P143 checks"
                                           if candidate["pending_updates"] else "capacity available")
            result.append({**candidate, "would": decision})
        return result


def scope_union(scopes: Iterable[Scope]) -> list[dict]:
    """The drain's scopes as the server's `collision_clusters.scopes` argument."""
    return [{"kind": s.kind, "scope": s.key} for s in scopes]


def scope_union_supported(planner) -> bool:
    """Whether this server's `collision_clusters` takes a `scopes` union (GRPH-3798).

    Read from the tool manifest rather than probed by calling it: an older server refuses
    an unknown argument by name on this filter read, so a fleet sending `scopes` to one
    would fail every cycle. Absent from the manifest is the older server's answer, and the
    fleet keeps its old unscoped call with its client-side scope restriction.
    """
    cached = getattr(planner, "_gb_scope_union", None)
    if isinstance(cached, bool):
        return cached
    lister = getattr(planner, "list_tools", None)
    if not callable(lister):
        return False
    try:
        tools = lister()
    except Exception:  # noqa: BLE001 — an unreadable manifest is not a capability
        return False
    supported = any(
        isinstance(t, dict) and t.get("name") == "collision_clusters"
        and "scopes" in (((t.get("inputSchema") or {}).get("properties") or {}))
        for t in (tools or ()))
    with contextlib.suppress(Exception):  # a planner that refuses attributes still answers
        setattr(planner, "_gb_scope_union", supported)
    return supported


def cycle(planner, scopes: list[Scope], *, ours: set[str] | None = None,
          leased: dict[str, dict] | None = None,
          verification: Verification | None = None, **kw) -> dict:
    """Plan seats normally or replay scoped verification without reading the ledger again."""
    if verification is not None:
        return {"verification": verification.decisions(scopes, time.time())}
    if scopes and scope_union_supported(planner):
        kw = {**kw, "scopes": scope_union(scopes)}
    return arrange(planner, planner.call("collision_clusters", **kw) or {}, scopes, ours=ours,
                   leased=leased)


def arrange(planner, got: dict, scopes: list[Scope], *, ours: set[str] | None = None,
            owner: CycleOwners | None = None,
            leased: dict[str, dict] | None = None) -> dict:
    """`cycle` on a divvy already read (the caller may have lifted stale holds first).

    `got` MUST be the unscoped reply: a reply filtered to one PRD was partitioned without the
    other scopes' items, and no restriction afterwards can put the collision back.

    `owner` is this cycle's owner map (GRPH-2410); without one the map is read here."""
    got = got if isinstance(got, dict) else {}
    owner_map = owner.get(planner) if owner is not None else owners(planner, scopes)
    clusters = hold_own_seats(scoped(got.get("clusters") or [], scopes, owner_map), ours)
    clusters = hold_leased(clusters, leased)
    clusters = order(clusters, scopes)
    # The cycle map covers the whole record. A joined host or a spend limit can
    # narrow the scopes for this pass, and framing tickets have no cluster.
    active = {scope.key for scope in scopes}
    framing = [key for key in got.get("framing_ready") or []
               if active.intersection(owner_map.get(key, ()))]
    return {**got, "clusters": clusters, "total": len(clusters), "framing_ready": framing}


def live_by_scope(held: Iterable[Iterable[str]], owner: dict[str, list[str]]) -> Counter:
    """Seats per scope from what each live seat holds: one count per seat per scope.

    A seat holding items of two scopes counts against both ceilings — it is a seat on each."""
    out: Counter = Counter()
    for items in held:
        for key in {k for i in items for k in owner.get(i, [])}:
            out[key] += 1
    return out


def plan(clusters: list[dict], scopes: Iterable[Scope], *, live_n: int, max_workers: int,
         capacity: int | None, live_scopes: Counter | dict | None = None) -> Plan:
    """Which of these ORDERED clusters get a seat this cycle.

    min(free clusters, host capacity, `max_workers` minus live seats, per-scope ceilings).
    `capacity` is the host's count of MORE seats (`headroom.host_capacity`); None means the
    host could not measure and does not bind. A cluster serving two scopes takes its seat
    under the first of them (best priority) whose ceiling has room; a cluster none of whose
    scopes has room is passed over and the next one is offered — a ceiling stops that scope,
    not the drain."""
    by_key = {s.key: s for s in scopes}
    used = Counter(live_scopes or {})
    free = [c for c in clusters if isinstance(c, dict) and not c.get("held_by")]
    slots = max(0, max_workers - live_n)
    room = slots if capacity is None else min(slots, max(0, capacity))
    out = Plan(free=len(free), slots=slots)
    for cluster in free:
        if len(out.chosen) >= room:
            break
        under = None
        for key in cluster.get("scopes") or []:
            scope = by_key.get(key)
            if scope is None:
                continue
            if scope.max_seats is not None and used[key] >= scope.max_seats:
                if key not in out.capped:
                    out.capped.append(key)
                continue
            under = key
            break
        if under is None:
            continue
        used[under] += 1
        out.chosen.append({**cluster, "seat_scope": under})
    if len(out.chosen) >= room and len(out.chosen) < len(free):
        out.bound = "max_workers" if room == slots else "host"
    elif len(out.chosen) < len(free):
        out.bound = "ceiling"
    return out


# ---------------------------------------------------------------------------------------------
# Grouped integration in shadow (GRPH-2957, P145 "Evaluate grouped integration without merging")
#
# Two or three independent PRs are replayed together on a pinned base, in isolation, and
# verified once. The result is EVIDENCE FOR A FUTURE GO/NO-GO and nothing else:
#
# - A+B passing cannot approve either PR. Each still needs its own green CI on its exact head
#   and an independent sign-off; the existing authorized merger decides under those rules.
# - A failing group is split. A member that fails alone is evidence against that member alone;
#   a failure reproduced only in combination belongs to the combination, and each PR goes on
#   to its individual checks.
# - No result approves, rejects or merges, satisfies a required check, or writes a ref. Every
#   result says so in fixed fields (`SHADOW_ONLY`), so a reader cannot take it for one.
# - A result whose inputs moved while it ran is discarded, not reported as a verdict.
# - The experiment spends only runner slots the required checks do not need, and a pool it
#   cannot measure gives it none.
# ---------------------------------------------------------------------------------------------

#: Paths a shadow group never carries: the migration path the fleet already treats as a hard
#: hold (one Alembic head per tree, decided by the merge gate). A project adds its own
#: `plan.exclusive_areas` through `hard_areas`.
SHADOW_HARD_AREAS: tuple[str, ...] = ("alembic/versions",)

#: Groups are pairs or triples. One is an individual run; four is past what a split can
#: isolate in a bounded number of extra runs.
SHADOW_GROUP_SIZES = (2, 3)

#: What every shadow result states, whatever its outcome.
SHADOW_ONLY = {"approves": False, "rejects": False, "merges": False,
               "satisfies_required_check": False, "attestation": None, "writes_refs": False}


@dataclass(frozen=True)
class ShadowInput:
    """One PR offered to the shadow experiment.

    `paths` None means the changed files are unknown; `depends_on` None means the
    dependencies are unknown. Unknown is ambiguous, and ambiguous is excluded.
    `minutes` is the measured runner-minutes of this PR's own run, None when unmeasured.
    `ready_since` is when it became ready to group (seconds), None when unknown."""

    item: str
    head: str
    paths: tuple[str, ...] | None = None
    depends_on: tuple[str, ...] | None = None
    coupled: bool = False
    minutes: float | None = None
    ready_since: float | None = None


def _under(path: str, area: str) -> bool:
    p, a = path.strip().lstrip("/"), area.strip().rstrip("*").rstrip("/").lstrip("/")
    return bool(a) and (p == a or p.startswith(a + "/") or f"/{a}/" in f"/{p}")


def shadow_exclusions(inputs: Iterable[ShadowInput], *,
                      hard_areas: Iterable[str] = SHADOW_HARD_AREAS,
                      allow_shared: bool = False) -> dict[str, str]:
    """Why each excluded input cannot join a group: hard-held paths, coupled changes and
    ambiguous dependencies. An input absent from the answer is eligible.

    `allow_shared` (GRPH-3612 trial) lets inputs that touch one file stay eligible: whether
    they merge cleanly is asked of git when the group is replayed."""
    rows = list(inputs)
    hards = tuple(hard_areas)
    keys = {r.item for r in rows}
    out: dict[str, str] = {}
    for r in rows:
        if not r.head:
            out[r.item] = "no head"
        elif r.paths is None:
            out[r.item] = "changed paths unknown"
        elif r.depends_on is None:
            out[r.item] = "dependencies unknown"
        elif r.coupled:
            out[r.item] = "coupled change"
        elif held := next((p for p in r.paths for a in hards if _under(p, a)), None):
            out[r.item] = f"hard-held path {held}"
        elif linked := sorted(set(r.depends_on) & keys - {r.item}):
            out[r.item] = f"depends on {linked[0]}"
    # A dependency in either direction couples both ends.
    for r in rows:
        for dep in r.depends_on or ():
            if dep in keys and dep not in out:
                out[dep] = f"{r.item} depends on it"
    # Two eligible inputs on one file are coupled: their combination is not independent.
    eligible = [r for r in rows if r.item not in out] if not allow_shared else []
    for i, r in enumerate(eligible):
        for other in eligible[:i]:
            shared = sorted(set(r.paths or ()) & set(other.paths or ()))
            if shared:
                out.setdefault(r.item, f"shares {shared[0]} with {other.item}")
                out.setdefault(other.item, f"shares {shared[0]} with {r.item}")
    return out


def shadow_groups(inputs: Iterable[ShadowInput], *, size: int = 2, max_groups: int | None = None,
                  hard_areas: Iterable[str] = SHADOW_HARD_AREAS
                  ) -> tuple[list[list[ShadowInput]], dict[str, str]]:
    """Independent inputs in item order, cut into groups of `size` (2 or 3).

    A remainder too small to be a group is left to its individual runs."""
    if size not in SHADOW_GROUP_SIZES:
        raise ValueError(f"a shadow group is {SHADOW_GROUP_SIZES}, not {size}")
    rows = list(inputs)
    excluded = shadow_exclusions(rows, hard_areas=hard_areas)
    eligible = sorted((r for r in rows if r.item not in excluded), key=lambda r: natural(r.item))
    groups = [eligible[i:i + size] for i in range(0, len(eligible) - size + 1, size)]
    if max_groups is not None:
        groups = groups[:max(0, max_groups)]
    return groups, excluded


def shadow_budget(free_runners, required_demand, *, max_runs: int) -> int:
    """Verification runs the experiment may spend now without starving required checks.

    Only slots left after the required demand count. An unmeasured pool or demand gives
    nothing: a guess must not take a runner a required check would have used."""
    if type(free_runners) is not int or type(required_demand) is not int:
        return 0
    return max(0, min(max_runs, free_runners - max(0, required_demand)))


def evaluate_group(repo, base: str, group: list[ShadowInput], *, verify, read_head,
                   budget: int, replay=None, clock=time.monotonic,
                   now: float | None = None, read_base=None) -> dict:
    """Replay `group` on `base`, verify it, split a failure, and report — in shadow only.

    `verify(commit)` runs the checks on a dangling commit: True passed, False failed, None
    could not run. `read_head(item)` is the PR's head NOW; a head that differs from the one
    replayed, before or after, makes the result stale and it is discarded. `budget` is the
    run allowance from `shadow_budget`; a split that would exceed it stops unfinished.
    """
    if replay is None:
        from .worktree import replay_group as replay
    runs = {"n": 0, "minutes": 0.0}

    def run(members: list[ShadowInput]) -> dict:
        replayed = replay(repo, base, [m.head for m in members])
        step = {"order": [m.item for m in members], "heads": list(replayed.heads),
                "base": replayed.base, "tree": replayed.tree, "outcome": None}
        if replayed.conflicted is True:
            step["outcome"] = "conflict"
        elif not replayed.ok:
            step.update(outcome="unknown", reason=replayed.reason)
        elif runs["n"] >= budget:
            step.update(outcome="unknown", reason="run budget spent")
        else:
            runs["n"] += 1
            began = clock()
            passed = verify(replayed.commit)
            runs["minutes"] += (clock() - began) / 60.0
            step["outcome"] = {True: "passed", False: "failed"}.get(passed, "unknown")
        return step

    def moved() -> list[str]:
        out = [m.item for m in group if not same_commit(read_head(m.item) or "", m.head)]
        # GRPH-3612: main moving under a run discards it just as a member moving does.
        if read_base is not None and not same_commit(read_base() or "", base):
            out.append("main")
        return out

    result = {"group": [m.item for m in group], **SHADOW_ONLY}
    if len(group) not in SHADOW_GROUP_SIZES:
        return {**result, "outcome": "not a group", "attribution": None}
    stale = moved()
    combined = run(group) if not stale else None
    members: list[dict] = []
    isolate = 0.0
    if combined and combined["outcome"] in ("failed", "conflict"):
        began = clock()
        members = [run([m]) for m in group]
        isolate = clock() - began
    stale = stale or moved()
    known = [s["outcome"] for s in members]
    if stale:
        outcome, attribution = "stale", None
    elif combined["outcome"] == "passed":
        outcome, attribution = "passed", None
    elif combined["outcome"] == "unknown":
        outcome, attribution = "unknown", None
    elif any(o in ("failed", "conflict") for o in known):
        outcome = combined["outcome"]
        attribution = {"members": [s["order"][0] for s in members
                                   if s["outcome"] in ("failed", "conflict")]}
    elif known and all(o == "passed" for o in known):
        outcome, attribution = combined["outcome"], {"combination": [m.item for m in group]}
    else:
        outcome, attribution = combined["outcome"], None  # the split did not finish
    individual = [m.minutes for m in group]
    readies = [m.ready_since for m in group]
    wait = (max(readies) - min(readies)) if None not in readies else None
    result.update(
        outcome=outcome, attribution=attribution, moved=stale,
        steps=[] if stale else [s for s in (combined, *members) if s],
        cost={"shadow_runs": runs["n"], "shadow_runner_minutes": round(runs["minutes"], 4),
              "individual_runner_minutes": (round(sum(individual), 4)
                                            if None not in individual else None),
              "wait_to_form_seconds": wait,
              "isolate_seconds": round(isolate, 4) if members else None},
        at=now,
    )
    if stale:
        result["reason"] = f"discarded: {', '.join(stale)} moved"
    return result


def shadow_report(results: Iterable[dict], excluded: dict[str, str] | None = None) -> dict:
    """The cost and safety evidence for a future go/no-go on grouped integration.

    A total over an unmeasured value is None, not a smaller number."""
    rows = list(results)
    counted = [r for r in rows if r.get("outcome") != "stale"]

    def total(key, *, only_where_run=False):
        vals = [r["cost"][key] for r in counted if r.get("cost")]
        if only_where_run:  # a group that needed no split has nothing to isolate
            vals = [v for v in vals if v is not None]
        return None if not vals or None in vals else round(sum(vals), 4)

    return {
        **SHADOW_ONLY,
        "groups": len(rows),
        "passed": sum(r.get("outcome") == "passed" for r in rows),
        "member_failures": sorted({m for r in rows for m in
                                   ((r.get("attribution") or {}).get("members") or [])}),
        "combination_failures": [r["group"] for r in rows
                                 if (r.get("attribution") or {}).get("combination")],
        "unknown": sum(r.get("outcome") == "unknown" for r in rows),
        "stale_discarded": sum(r.get("outcome") == "stale" for r in rows),
        "excluded": dict(sorted((excluded or {}).items())),
        "shadow_runner_minutes": total("shadow_runner_minutes"),
        "individual_runner_minutes": total("individual_runner_minutes"),
        "wait_to_form_seconds": total("wait_to_form_seconds"),
        "isolate_seconds": total("isolate_seconds", only_where_run=True),
    }


# ---------------------------------------------------------------------------------------------
# Grouped full runs on signed-off PRs (GRPH-3612, spec GRPH-P172 "Try grouped full runs
# without merging"). Reuses the replay above; still shadow only.
# ---------------------------------------------------------------------------------------------


def shadow_trial_plan(inputs: Iterable[ShadowInput], *, size: int = 2,
                      hard_areas: Iterable[str] = SHADOW_HARD_AREAS,
                      merges_cleanly=None) -> dict:
    """Group whatever is ready, never waiting for a partner (GRPH-3612).

    Inputs that share no file form `groups` exactly as `shadow_groups` does. Inputs that share
    a file are grouped separately, in `shared_groups`, and only when `merges_cleanly(heads)`
    says the combination merges; a False or unknown answer leaves them in `ungrouped` with the
    reason. `ungrouped` names every ready PR in no group, and why, so the report can count
    them. A remainder smaller than a group is ungrouped, not held for a partner."""
    if size not in SHADOW_GROUP_SIZES:
        raise ValueError(f"a shadow group is {SHADOW_GROUP_SIZES}, not {size}")
    rows = list(inputs)
    groups, strict_excluded = shadow_groups(rows, size=size, hard_areas=hard_areas)
    used = {m.item for g in groups for m in g}
    ungrouped = dict(strict_excluded)
    loose = shadow_exclusions(rows, hard_areas=hard_areas, allow_shared=True)
    # Inputs excluded only for sharing a file are the shared pool; the rest stay excluded.
    pool = sorted((r for r in rows if r.item in strict_excluded and r.item not in loose),
                  key=lambda r: natural(r.item))
    for r in rows:
        if r.item not in used and r.item not in ungrouped:
            ungrouped[r.item] = "no partner ready"
    shared_groups: list[list[ShadowInput]] = []
    pending = list(pool)
    while len(pending) >= size:
        group, pending = pending[:size], pending[size:]
        ok = merges_cleanly([m.head for m in group]) if merges_cleanly else None
        if ok is True:
            shared_groups.append(group)
            for m in group:
                ungrouped.pop(m.item, None)
        else:
            why = "conflicts on a shared file" if ok is False else "merge could not be asked"
            for m in group:
                ungrouped[m.item] = why
    for m in pending:
        ungrouped[m.item] = "shares a file, no partner ready"
    return {"groups": groups, "shared_groups": shared_groups,
            "ungrouped": dict(sorted(ungrouped.items(), key=lambda kv: natural(kv[0])))}


def trial_may_start(*, required_waiting, free_runners, required_demand=0,
                    max_runs: int = 1) -> int:
    """Runs the trial may start now. Only a measured "nothing required is waiting" allows any;
    a required check waiting, or an unmeasured answer, gives zero (GRPH-3612)."""
    if required_waiting is not False:
        return 0
    return shadow_budget(free_runners, required_demand, max_runs=max_runs)


def trial_report(results: Iterable[dict], plan: dict | None = None, *,
                 shared: Iterable[list[str]] = (), main_moved: int = 0, cycles: int = 0) -> dict:
    """What the trial records: group size, machine time, split time, failure rate, how often
    main moved, and ready PRs that could not be grouped, with the reason. Groups of shared-file
    PRs (`shared`, as item lists) are reported apart from the rest."""
    rows = list(results)
    shared_set = {tuple(g) for g in shared}
    own = [r for r in rows if tuple(r["group"]) not in shared_set]
    mixed = [r for r in rows if tuple(r["group"]) in shared_set]
    ungrouped = dict((plan or {}).get("ungrouped") or {})
    reasons: dict[str, int] = {}
    for why in ungrouped.values():
        reasons[why] = reasons.get(why, 0) + 1

    def block(part):
        ran = [r for r in part if r.get("outcome") != "stale"]
        failed = [r for r in ran if r.get("outcome") in ("failed", "conflict")]
        return {**shadow_report(part),
                "group_sizes": sorted(len(r["group"]) for r in part),
                "failure_rate": round(len(failed) / len(ran), 4) if ran else None}

    return {**SHADOW_ONLY, "independent": block(own), "shared_file": block(mixed),
            "main_moved": main_moved,
            "main_moved_rate": round(main_moved / cycles, 4) if cycles else None,
            "ungrouped": ungrouped, "ungrouped_count": len(ungrouped),
            "ungrouped_reasons": dict(sorted(reasons.items()))}
