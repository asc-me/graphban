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

import json
import math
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
        ready.update({key: set() for key in lines})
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
                if ready is not None and _ready_row(row):
                    ready[str(row["line_id"])].add(str(row["id"]))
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
        # An optional end to a controlled capture. A bad deadline cannot enable
        # observation indefinitely. Existing opt-ins without a deadline still work.
        deadline = os.environ.get("GB_VERIFY_OBSERVE_UNTIL")
        if deadline is not None:
            try:
                if not time.time() < float(deadline) < math.inf:
                    return None
            except ValueError:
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

    def _measurement(self, repo: str, head: str, now: float, row: dict):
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
        if "measured_at" in pool:
            at = pool["measured_at"]
            if type(at) not in (int, float) or not 0 < at <= now:
                return None, None, None
        estimate = obj(obj(pool.get("heads")).get(head)) if head else {}
        if estimate.get("pr"):
            from .propose import pr_selector

            # A revision can be shared by multiple PRs. A contradictory ledger
            # receipt must never lend this PR somebody else's pending base updates.
            selector = pr_selector(row)
            if "/pull/" in selector and selector.rstrip("/") != f"https://{repo}/pull/{estimate['pr']}":
                return None, None, None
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
            free, demand, pending = self._measurement(repo, head, now, row)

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
                                         capacity=("unknown" if None in (free, demand, pending)
                                                   else "measured"))))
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
            # All additions stay on this side of the gate. Preserve the exact
            # pending set witnessed by the owner, before a newer sample replaces it.
            observation = {**candidate, "would": decision, "observed_at": now,
                           "observer": self.agent}
            if candidate["capacity"] == "measured":
                pool = self.capacity[repo][self.base]
                estimate = pool["heads"][head]
                observation.update(measured_at=pool.get("measured_at"),
                                   expires_at=pool["expires_at"], pr=estimate.get("pr"),
                                   pending_base_updates=estimate.get("pending_base_updates"),
                                   demand_run=estimate.get("demand_run"))
            result.append(observation)
        return result


def cycle(planner, scopes: list[Scope], *, ours: set[str] | None = None,
          leased: dict[str, dict] | None = None,
          verification: Verification | None = None, **kw) -> dict:
    """Plan seats normally or replay scoped verification without reading the ledger again."""
    if verification is not None:
        return {"verification": verification.decisions(scopes, time.time())}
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
                      hard_areas: Iterable[str] = SHADOW_HARD_AREAS) -> dict[str, str]:
    """Why each excluded input cannot join a group: hard-held paths, coupled changes and
    ambiguous dependencies. An input absent from the answer is eligible."""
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
    eligible = [r for r in rows if r.item not in out]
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
                   now: float | None = None) -> dict:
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
        return [m.item for m in group if not same_commit(read_head(m.item) or "", m.head)]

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


# GRPH-3043. These commands consume exports, never a live client. In particular
# a drain cannot trigger a runner listing, a jobs call or another ledger read.
def _in_capture(capture: dict, run: dict) -> bool:
    repo = run.get("repository")
    if isinstance(repo, dict):
        repo = repo.get("full_name")
    return (run.get("project_id", capture["project_id"]) == capture["project_id"]
            and repo == capture["repo"].removeprefix("github.com/")
            and run.get("base") == capture["base"] and run.get("event") == "pull_request"
            and type(run.get("pr")) is int and run["pr"] > 0
            and type(run.get("id")) is int and run["id"] > 0
            and type(run.get("run_attempt")) is int and run["run_attempt"] > 0
            and isinstance(run.get("head_sha"), str) and bool(run["head_sha"]))


def _linux_demand(run: dict, at: float) -> int | None:
    """Peak concurrent general Linux jobs of a completed exact-head reference run."""
    from .drain_outcome import _epoch

    jobs = run.get("jobs") or []
    if (run.get("conclusion") != "success" or run.get("error")
            or type(run.get("job_count")) is not int
            or len(jobs) != run.get("job_count") or len({j.get("id") for j in jobs}) != len(jobs)):
        return None
    changes = []
    for job in jobs:
        if job.get("conclusion") == "skipped":
            continue
        if (not job.get("id") or not job.get("labels")
                or job.get("run_attempt", run["run_attempt"]) != run["run_attempt"]):
            return None
        start, end = _epoch(job.get("started_at")), _epoch(job.get("completed_at"))
        if start is None or end is None or not start <= end <= at:
            return None
        if "graphban-ci" in job["labels"] and end > start:
            changes.extend([(start, 1), (end, -1)])
    running = peak = 0
    for _, delta in sorted(changes):  # an ending job frees its slot before the next begins
        running += delta
        peak = max(peak, running)
    return peak or None


def verification_sample(capture: dict) -> dict:
    """Build one expiring P145 snapshot from a runner census, CI jobs and pending base updates."""
    from .drain_outcome import _epoch

    at, expiry = _epoch(capture.get("measured_at")), _epoch(capture.get("expires_at"))
    if at is None or expiry is None or not 0 < at < expiry:
        raise ValueError("a measured_at and a later expires_at are required")
    inventory = capture.get("runners") or []
    runners = {}
    free = None
    for runner in inventory:
        labels = [label.get("name") if isinstance(label, dict) else label
                  for label in runner.get("labels") or []]
        identity = runner.get("id")
        if (not identity or identity in runners or not labels
                or not all(isinstance(label, str) and label for label in labels)
                or runner.get("status") not in {"online", "offline"}
                or type(runner.get("busy")) is not bool):
            break
        runners[identity] = ("graphban-ci" in labels, runner["status"] == "online"
                             and not runner["busy"])
    else:
        if (type(capture.get("runner_count")) is int and len(runners) == capture["runner_count"]
                and any(eligible for eligible, _ in runners.values())):
            free = sum(eligible and idle for eligible, idle in runners.values())

    # Validate IDs across the entire request set, before grouping by head. A
    # duplicate ID on another PR is still an ambiguous link to a submission.
    pending = capture.get("pending")
    grouped, ids, sources = {}, set(), {}
    pending_complete = False
    if (isinstance(pending, list) and type(capture.get("pending_count")) is int
            and len(pending) == capture["pending_count"]):
        for req in pending:
            key, requested = req.get("id"), _epoch(req.get("requested_at"))
            if (not isinstance(key, str) or not key or key in ids or not req.get("base_sha")
                    or not req.get("source_head") or type(req.get("pr")) is not int
                    or requested is None or requested > at
                    or any(req.get(k, capture[k]) != capture[k] for k in ("project_id", "repo", "base"))
                    or sources.setdefault(req["pr"], req["source_head"]) != req["source_head"]):
                break
            ids.add(key)
            grouped.setdefault(req["source_head"], []).append({
                "pr": req["pr"], "id": key, "base_sha": req["base_sha"], "requested_at": requested})
        else:
            pending_complete = True
    heads = {}
    for run in capture["runs"]:
        if not _in_capture(capture, run):
            continue
        head = run["head_sha"]
        if head in heads:
            # No guessing between PRs sharing a revision or possible reference attempts.
            heads[head] = {}
            continue
        updates = grouped.get(head, [])
        valid = (pending_complete and sources.get(run["pr"], head) == head
                 and all(r["pr"] == run["pr"] for r in updates))
        heads[head] = {
            "pr": run["pr"], "demand": _linux_demand(run, at), "demand_run": run["id"],
            "pending_updates": len(updates) if valid else None,
            "pending_base_updates": updates if valid else None,
        }
    pool = {"measured_at": at, "expires_at": expiry, "free_runners": free,
            "heads": heads}
    return {capture["project_id"]: {capture["repo"]: {capture["base"]: pool}}}


def _submission_cost(run: dict, charged: dict) -> dict | None:
    """Use P145's accounting for skipped jobs, duplicate IDs and carried retry jobs."""
    from .drain_outcome import _epoch, _measure_attempt

    created = _epoch(run.get("created_at"))
    if created is None or type(run.get("job_count")) is not int or not run["job_count"]:
        return None
    # Occupancy needs no workflow DAG. Raw Actions jobs don't carry needs.
    jobs = [{"needs": [], **job} for job in run.get("jobs") or []]
    repo = run["repository"]
    if isinstance(repo, dict):
        repo = repo["full_name"]
    measured = _measure_attempt({**run, "repository": repo,
                                 "created_at": created, "jobs": jobs}, 0, math.inf, charged)
    if measured["errors"] or not measured["timed"]:
        return None
    return {pool: seconds / 60 for pool, seconds in measured["occupied"].items()}


def _safe_pair(event: dict, runs: list[dict]) -> bool:
    """Two submissions from the witnessed pending set, the newer covering both bases.

    Tree equality is the recorded result of replaying that source alone onto each
    base. A message saying 'merge main' cannot stand in for that evidence.
    """
    from .drain_outcome import _epoch

    if (len(runs) != 2 or event.get("pending_updates") != 2 or event.get("would") != "admit"
            or not event.get("owner") or event["owner"] != event.get("observer")):
        return False
    updates = {r["id"]: r for r in event["pending_base_updates"]}
    if len(updates) != 2 or set(updates) != {r.get("request_id") for r in runs}:
        return False
    a, b = runs
    for run in runs:
        update = updates[run["request_id"]]
        submitted = _epoch(run.get("submitted_at"))
        created = _epoch(run.get("created_at"))
        requested = _epoch(update.get("requested_at"))
        if (submitted is None or created is None or requested is None
                or update.get("pr") != run["pr"]
                or not requested <= event["measured_at"] <= event["observed_at"] < submitted <= created
                or submitted >= event["expires_at"] or run.get("owner") != event["owner"]
                or run.get("reason") != "base_refresh" or run.get("run_attempt") != 1
                or not run.get("base_sha") or run["base_sha"] != update.get("base_sha")
                or run.get("source_head") != event["head"] or run.get("head_sha") == event["head"]
                or not run.get("tree_sha") or run["tree_sha"] != run.get("clean_replay_tree")
                or not all(run.get(key) is True for key in (
                    "lease_live", "reservations_clear", "worktree_idle", "conflict_free"))):
            return False
    return (a["id"] != b["id"] and a["head_sha"] != b["head_sha"]
            and _epoch(a["submitted_at"]) < _epoch(b["submitted_at"])
            and a["base_sha"] != b["base_sha"] and isinstance(b.get("base_ancestors"), list)
            and a["base_sha"] in b["base_ancestors"])


def verification_replay(capture: dict, events: Iterable[dict]) -> dict:
    """Join observations to actual submissions, never giving ambiguous work a saving."""
    from .drain_outcome import _epoch

    unique = {}
    for run in capture["runs"]:
        if _in_capture(capture, run):
            key = run["id"], run["run_attempt"]
            if key in unique and unique[key] != run:
                unique[key] = {**run, "error": "inconsistent attempt"}
            else:
                unique[key] = run
    runs = sorted(unique.values(), key=lambda r: (r["id"], r["run_attempt"]))
    complete = (capture.get("complete") is True and type(capture.get("run_count")) is int
                and len(runs) == capture["run_count"])
    submissions = Counter(r.get("request_id") for r in runs)
    charged, costs, avoidable, comparisons = {}, {}, set(), []
    for run in runs:
        costs[run["id"], run["run_attempt"]] = _submission_cost(run, charged)

    for event in events:
        if (event.get("event") != "verification_observation"
                or any(event.get(k) != capture[k] for k in ("project_id", "repo", "base"))):
            continue
        at, measured, expires = (_epoch(event.get(k))
                                 for k in ("observed_at", "measured_at", "expires_at"))
        updates = event.get("pending_base_updates")
        known = (event.get("capacity") == "measured" and event.get("pr") and event.get("head")
                 and None not in (at, measured, expires) and measured <= at < expires
                 and isinstance(updates, list) and len(updates) == event.get("pending_updates")
                 and all(isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]
                         and submissions[r["id"]] <= 1 for r in updates)
                 and len({r["id"] for r in updates}) == len(updates))
        matched = []
        certain = known and complete
        if known:
            # A third submission at the same PR can invalidate a pair, including
            # a source edit that would disappear if we grouped by source first.
            for run in runs:
                if run["pr"] != event["pr"]:
                    continue
                submitted = _epoch(run.get("submitted_at"))
                if submitted is None or run.get("error"):
                    certain = False
                elif at < submitted < expires:
                    if (run.get("source_head") or run["head_sha"]) != event["head"]:
                        certain = False
                    matched.append(run)
            matched.sort(key=lambda r: _epoch(r["submitted_at"]))
        expected = {"admit": 1, "hold": 0}.get(event.get("would")) if known else None
        revisions = sorted({r["head_sha"] for r in matched})
        comparisons.append({"item": event.get("item"), "pr": event.get("pr"),
                            "observed_at": at, "source_head": event.get("head"),
                            "predicted": expected, "submitted": revisions if certain else None,
                            "comparison": ("unknown" if not certain or expected is None else
                                           "match" if len(revisions) == expected else "different")})
        if (certain and all(costs[r["id"], r["run_attempt"]] is not None for r in matched)
                and _safe_pair({**event, "measured_at": measured, "observed_at": at,
                                "expires_at": expires}, matched)):
            avoidable.add((matched[0]["id"], matched[0]["run_attempt"]))

    results, minutes = [], 0.0
    for run in runs:
        key = run["id"], run["run_attempt"]
        reason = run.get("reason")
        if key in avoidable:
            reason = "repeated_base_refresh"
            minutes += sum(costs[key].values())
        elif run.get("error") or reason not in {
                "source_edit", "conflict_resolution", "infrastructure_retry"}:
            reason = "unknown"
        results.append({"pr": run["pr"], "run": run["id"], "attempt": run["run_attempt"],
                        "head": run["head_sha"], "runner_minutes": costs[key],
                        "reason": reason, "avoidable": key in avoidable})
    return {"comparisons": comparisons, "runs": results, "avoidable_runner_minutes": minutes,
            "coverage": {"attempts": len(results), "timed": sum(c is not None for c in costs.values()),
                         "submissions_complete": complete, "observations": len(comparisons),
                         "unknown": sum(c["comparison"] == "unknown" for c in comparisons)}}


def _main():
    import argparse

    parser = argparse.ArgumentParser(description="Offline verification measurement. See docs/fleet.md.")
    parser.add_argument("mode", choices=("sample", "replay"))
    parser.add_argument("capture", type=Path)
    parser.add_argument("logs", nargs="*", type=Path)
    args = parser.parse_args()
    capture = json.loads(args.capture.read_text(encoding="utf-8"))
    if args.mode == "sample":
        result = verification_sample(capture)
    else:
        events = (json.loads(line) for path in args.logs
                  for line in path.read_text(encoding="utf-8").splitlines()
                  if '"verification_observation"' in line)
        result = verification_replay(capture, events)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    _main()
