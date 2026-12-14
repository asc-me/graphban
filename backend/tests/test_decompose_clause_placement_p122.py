"""A PRD-level acceptance clause goes to the section about its subject, not to one that
shares a single word with it (GRPH-2401).

Found decomposing GRPH-P122 (create=true, 2026-12-11). Its acceptance is one trailing
`## Acceptance` list. "Only one host merges a drain's PRs at a time." went to Outposts,
whose prose says "host" over and over, rather than to "Merge and review", which says "A
drain has one merger, even when several hosts serve it." And "Two hosts attached to one
drain never build the same cluster. When one host stops, its leased work becomes
available to the other after lease expiry." went to "Merge and review" for its "lease",
rather than to Outposts, which defines cluster leases and their lapse.
"""
from app.services import prds as prd_svc

# GRPH-P122 v1.0 (body_hash 40f98451b1026305), verbatim.
_P122_BODY = """\
## Problem

Today each `gbfleet until` drain takes a single scope (`--prd` or `--line`) and runs as its own launchd service. This machine has 50+ `dev.graphban.fleet.*` units, nearly one per PRD. Running drains side by side costs:

- **Keys and seats.** Each drain mints its seats under its own key. A supervisor on one key cannot record seats minted under another (404 or 403). Every drain needs its own key setup.
- **Repo lock.** The lock is per git common dir. Parallel drains on one repo each need their own clone.
- **No shared capacity.** Each drain has its own `--max-workers` and spend cap. One PRD's idle seats cannot go to another PRD's ready work. Two drains cannot see each other's children, so both can mint onto the same collision cluster.
- **Operator load.** Each drain needs its own install, its own done/stall watcher, and its own review coverage. GRPH-2378 had to patch the gap between drain scopes and the review watcher.
- **Outposts sit idle.** An outpost (a registered machine that runs fleet workers, docs/outposts.md) can only help when someone installs a drain on it by hand, scoped to one PRD.

## Goals

- One drain per repo covers any number of scopes (PRDs and lines). Adding a PRD to it is a ledger write an agent can make, with no service reinstall and no new key.
- The drain runs as much work in parallel as the hosts and touchpoints allow. The number of seats grows and shrinks with ready, non-colliding work, bounded only by host capacity and the drain's caps.
- Several outposts can serve the same drain. Each takes work up to its own capacity, and the server arbitrates so no two hosts build the same cluster.
- One supervisor key mints and records every seat of a drain.

## Non-goals

- No change to how an item is built, reviewed, or signed off. Independent review, attestation, and the sign-off gates stay exactly as they are.
- No cross-repo drains. A drain covers the scopes of one repo.
- No new scheduling of a single item across machines. An item, or a collision cluster, is built by one seat on one host.
- No automatic decomposition. A PRD joins a drain only once it has tasks; decompose stays a separate step.

## Drain record

A drain is a ledger record, not a set of command-line flags: `drain(id, project, repo, scopes[], max_workers, spend_cap, merge, tiers, allows)`. Each scope is a PRD or a line, with optional per-scope settings: priority, tier overrides, `allow` (for example `psql`), and a per-scope seat ceiling.

MCP tools: `add_to_drain(drain, scope, settings?)`, `remove_from_drain(drain, scope)`, and a read through `fleet_status`. Only a planner may add or remove a scope. `add_to_drain` refuses a PRD that is not approved, or that `prd_coverage` reports with gaps or `shaped: false`, and says why. The same PRD cannot be in two drains.

The drain record pins one repo. `add_to_drain` refuses a PRD or line from another repo and names the mismatch.

## Service reads the record

`gbfleet until --drain <id>` (and `gbfleet service install --drain <id>`) reads the drain record at the start of every cycle. Scope changes take effect on the next cycle, with no restart. The service holds one supervisor key. That key mints every seat for every scope and records every seat.

`--prd X` and `--line L` keep working: each creates or reuses a one-scope drain record, so existing installs carry on unchanged. Migrating an existing single-PRD service into a shared drain is one `add_to_drain` call plus removing the old unit.

## Parallel scheduler

Each cycle, the drain fills seats with ready work across all its scopes:

- Work units are the server's collision clusters, computed across the whole project. Two scopes that touch the same files are serialized by the server, not by the operator.
- Seat count = min(ready non-colliding clusters, host capacity, drain `max_workers`, per-scope ceilings). Every free seat goes to ready work, whichever scope it belongs to.
- Host capacity comes from the existing memory gate plus adapter availability (an adapter that is out of quota, or not installed on this host, offers no seats).

When there are more ready clusters than seats, line fixes that unblock red CI always go first. After those, clusters are ordered by each scope's explicit priority, and ties go to the oldest ready item.

## Outposts

Any outpost with `gbfleet` and the repo can attach to a drain (`gbfleet until --drain <id>` on that machine). Each attached host:

- declares its capacity and its available adapters at every cycle;
- leases clusters from the server, which grants each cluster to one host only;
- builds in its own worktrees and pushes branches like any drain does today.

The Outposts page shows, for each host, the drains it serves and how many seats it holds now.

A host's cluster leases lapse on the existing agent presence timeout of 150s without a heartbeat, and a drain may override that window. Before another host takes a lapsed cluster, it checks whether the dead host's branch moved after the lease lapsed. If the branch moved, the cluster is held for a person instead of being built twice.

## Merge and review

A drain has one merger, even when several hosts serve it. The merger is elected by a server lease, so any attached host can take over merging when the merging host dies, and two hosts never land the same PR or race on main.

Review coverage comes from the drain record: the review watcher reads the drain's scopes directly, with no separate list to keep in sync.

## Completion and notices

When a scope has nothing ready, nothing unsigned and no live lease, it leaves the drain on its own and a notice says so, the same as a single-PRD drain ending today. The drain service stays up while any scope remains. A drain with no scopes idles; it does not exit or uninstall. One watcher per drain reports each scope's completion and any stall.

## Spend

The drain has one spend cap shared across its scopes, plus an optional hard ceiling per scope. The spend cap defers to the deployment and org spend settings: the lowest limit among the deployment, the org, the drain and the scope applies. When a cap is reached, every scope it covers stops minting new seats and running seats finish. The drain reports which scope used what.

A scope's spend counts against the drain's shared cap. When the shared cap is reached, every scope stops minting, including scopes still under their own ceiling. A scope ceiling only ever stops that one scope earlier.

Running seats finish and their spend still counts, so a drain can end slightly over its cap. The drain reports by how much, and mints nothing more until the window resets.

Spend is counted in tokens over a rolling 24 hours, the same unit as the `gbfleet --cap` flag and the org entitlement `token_budget`. The drain reads the deployment and org limits from the server once per cycle, in the same call that reads the drain record. If that read fails, the drain keeps the last value it read and mints nothing new until a read succeeds.

## Acceptance

- A planner adds a second approved PRD to a running drain with `add_to_drain`. Within one cycle, the drain mints seats for that PRD's ready items, with no restart and no new key.
- `add_to_drain` refuses an unapproved PRD, a PRD with coverage gaps, and a PRD already in another drain, and names the reason.
- With two PRDs whose items touch the same file, the drain never runs two seats on that file at once. With two PRDs that touch no common files, seats run for both at the same time, up to the caps.
- Every seat of a multi-scope drain is minted and recorded under the one supervisor key, with no 403 or 404 on record.
- Two hosts attached to one drain never build the same cluster. When one host stops, its leased work becomes available to the other after lease expiry.
- Only one host merges a drain's PRs at a time.
- A scope that finishes leaves the drain and sends a notice, while the drain keeps running for the other scopes.
- An existing `--prd` or `--line` service install keeps working unchanged.
- When the shared spend cap is reached, the drain mints nothing more and reports spend per scope.

## Open questions

None remain. Ordering across scopes is decided in Parallel scheduler, the spend cap in Spend, and the merging host in Merge and review.
"""

_MERGE = "Only one host merges a drain's PRs at a time."
_LEASE = ("Two hosts attached to one drain never build the same cluster. When one host "
          "stops, its leased work becomes available to the other after lease expiry.")


def _titles(bodies: dict[str, str]) -> list[str]:
    return [t for t, b in bodies.items() if prd_svc.is_implementable_section(t, b)]


def test_p122_merge_clause_goes_to_merge_and_review():
    bodies = prd_svc.section_bodies(_P122_BODY)
    by, _unassigned = prd_svc.assign_acceptance(_P122_BODY, _titles(bodies), bodies)
    assert _MERGE in by.get("Merge and review", []), by
    assert _MERGE not in by.get("Outposts", []), by


def test_p122_cluster_lease_clause_goes_to_outposts():
    bodies = prd_svc.section_bodies(_P122_BODY)
    by, _unassigned = prd_svc.assign_acceptance(_P122_BODY, _titles(bodies), bodies)
    assert _LEASE in by.get("Outposts", []), by
    assert _LEASE not in by.get("Merge and review", []), by


def test_a_plural_and_its_singular_stem_alike():
    """The merge clause says "merges" where the heading says "Merge"; the lease clause
    says "lease" where Outposts says "leases". A plural that does not stem to its singular
    is a word the clause and its section never share."""
    for plural, singular in (("merges", "merge"), ("leases", "lease"), ("cases", "case"),
                             ("refuses", "refuse"), ("sizes", "size"), ("hosts", "host"),
                             ("expresses", "express"), ("boxes", "box"),
                             ("branches", "branch"), ("pushes", "push")):
        assert prd_svc._stem(plural) == prd_svc._stem(singular) == singular, plural
