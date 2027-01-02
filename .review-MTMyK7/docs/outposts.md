# Outposts

**Outposts** lists the machines your agents run on, what each has installed, and how to set up another.

## What the page is for

Hosts are grouped from each agent's declared host, or the label after `@`. Each shows build info
as the agent declared it at register/heartbeat: vendor, model, tier, OS if given, worktree and
branch. "Unspecified" is a real group; it is not localhost.

## Drains a host serves

A host attached to a drain (`gbfleet until --drain <id>` on that machine, GRPH-2411) shows each
drain it serves and how many seats it holds for it now, with the room it last offered and its
adapters. These come from the drain record's `hosts`, which each host writes every cycle. A host
that stopped declaring stays listed as "not declaring" with the seats it last held; its cluster
leases lapse after the presence timeout (150s, or the drain's `lease_seconds`), and another
attached host takes the work. Before it does, it checks whether the stopped host's branch moved
after the lease lapsed; if it moved with work that has not landed, the items that own that
branch are held for a person (blocked with the reason) instead of being built twice — a move
whose PR is merged with a tree identical to the merge commit's already landed, and is taken
(GRPH-2677). A host serving a drain appears here even when none of its agents is on the roster
at the moment.

## Main actions

- **Set up a host**: the guide shows three tools for one machine: `gban` (the CLI; log in once,
  issue seats, read why an agent is stuck, register the machine as an outpost), `gbfleet` (the
  supervisor, only for machines that run waves; it cuts a worktree and branch per seat and runs
  claude, cursor-agent, grok or gbagent adapters) and `gbagent` (a local-model agent for
  machines with a GPU or a local model server).
- Install, add the supervisor, and **check the machine** (`gban doctor` runs the local half;
  it confirms git, adapters on PATH and that the server accepts the key).
- Name the machine when you register: Outposts groups by the `register_agent` label.

## Reading an empty result

"No host has checked in" is not a list of zero machines. Nothing has registered yet. A host
appears the first time an agent on it calls `register_agent`.

## Related

[fleet.md](fleet.md), [fleet-remote.md](fleet-remote.md), [stack.md](stack.md).
