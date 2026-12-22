---
name: graphban-delegation
description: >
  Hand one Graphban item to one child on a cheaper model, and enable
  delegation on a project that does not have it yet. Use when asked to
  delegate one item, spawn one worker, mint seats, or retire a wave.
  A whole PRD is /graphban-wave.
---

# Delegating a Graphban item

You hand **one item to one child** and keep working. The outcome arrives as the item changing
state in the ledger — never as a reply in your context. Three calls do it: `register_agent`,
then `delegate`, then `spawn`.

Do not restate this procedure to the user. Run it.

## 1. Check whether you can delegate at all

Call `get_context`.

- `delegate` is in your tools and `missing_tiers` does not list `fleet` → go to step 3.
- otherwise → your credential does not **advertise** the delegation tools. Go to step 2.

A missing tool tier is not a refusal. It decides what is *listed*, never what may be called,
so the symptom is a tool that appears not to exist. Read `missing_tiers` rather than concluding
the feature is absent.

## 2. Enabling it — you do all of it except the two lines a person must type

**First, check whether the repo is adopted.** A repo moved on with `gban adopt --apply` has a
manifest under `.graphban/adopt/<UTC time>/manifest.json` (one with no `undone_at`). The adopt
ran `gban setup` inside that manifest, so setup is already done and `gban adopt --undo`
reverses it. Do **not** run `gban setup` on top: its changes would land outside the manifest,
where `--undo` cannot reach them. The tools are missing because MCP servers are read at
startup — ask for a restart of this session and stop, as at the end of this step. Everything
below is for a repo that is **not** adopted.

**Run this yourself:**

```bash
gban whoami
```

**If it reports a session**, keep going without asking. From inside the repository the work
belongs to, run:

```bash
gban setup
```

`setup` works out the project from **the directory you are in**, matched against the projects
the deployment says the person can read. It does not fall back to the default `gban login`
stored — logging in once inside one project must not silently mint a credential for it while
you stand in another repository. If it says `unable to resolve a project`, it lists what it
could have matched: pick from that list and re-run with `--project <id>`. Do not guess, and do
not pass the stored default just because the error mentions it — the error mentions it to
explain why it was refused.

That mints a project-scoped credential that does not expire, writes the `graphban` and
`gbfleet` MCP entries into every parent harness that would actually read them — Claude Code
(`~/.claude.json`, JSON `mcpServers`) and Grok (`~/.grok/config.toml`, TOML `mcp_servers`,
with `--workspace` under `~/.grok/gbfleet-wt/` so spawn can write worktrees inside Grok's
sandbox) — gitignores the credential paths those writes (and gbfleet seats) put in the
checkout, installs the delegation skill, and verifies the result against a key those files
hold, not against a different harness's key. Read its output: every line is `PASS`, `FAIL`
or `UNKNOWN`, and `UNKNOWN` means a check could not run, not that it passed. A working key
with no `gbfleet` server, or a Grok gbfleet missing `--workspace`, is repaired, not left
alone.

**If it reports no session**, that is the one thing you cannot do. Give the person the command
to run, in exactly this form, and stop:

> Run this and tell me when it is done:
>
>     ! gban login

The `!` prefix runs it in this session, so the output comes back to you and you can carry on
from there. `gban login` needs a real terminal: without a tty the prompt cannot turn off echo,
so the CLI refuses rather than write a password into the scrollback. **Do not** try to work
around it — no piping a password in, no password in a command, no hunting for one in the
environment or a file. Wait, then resume at `gban setup` yourself.

`gban setup` installs the supervisor itself — typing the command is the consent, so it does
not stop to ask. If it reports `UNKNOWN supervisor`, read the reason it gives: **uv missing**
and **installed but not on PATH** are different problems with different fixes, and only the
first one needs a person:

> Only if setup said uv is missing:
>
>     ! uv tool install graphban-fleet

Delegation records perfectly well without a supervisor. It is what runs the child on this
machine, so a missing one is not a failed setup.

**Several projects at once.** If the person has more than one project and their repositories
sit side by side, `gban setup --auto` does all of them: it matches this directory, what is in
it, and its siblings against their projects — by git remote first (a project's `repo_url`),
then by directory name. It refuses every ambiguity rather than guessing, and names each
project it could not place. Read those lines out; they are the ones needing a decision.

**When setup passes, ask for a restart of the session that will call `delegate`/`spawn` and
stop.** That is Claude Code, or Grok, or both — MCP servers are read at startup, so the
tools cannot appear in the session that configured them, however correct the config is. Say
that plainly — do not call `get_context` again hoping it changed, and do not retry `gban
setup`. It succeeded.

## 3. Register this connection as an agent

```
register_agent(role_hint="planner", project_id="<the item's project>")
  → { agent_id, active_role, heartbeat_interval_seconds, tools_off_limits }
```

`delegate` and `mint_enrolment` need a registered agent, and an MCP connection is not one
until this runs on it. A session that just restarted after `gban setup` has the tools and
still has no identity — that is the state this step leaves behind, not a permission problem.
Pass the `agent_id` it returns on every later call.

**Pass `project_id` explicitly.** Omit it and the registration lands in the key's *default*
project, which on a credential spanning several is whichever project sorts first by name —
not necessarily the one holding the item. Nothing refuses that, so it reads as success while
the item you meant to delegate is not readable from the agent you just created.
`get_context` answers both halves: `project_id` is the resolved default, `readable_projects`
is the set to choose from. A refusal on `delegate` or `mint_enrolment` names the project the
work belongs to, so it can be copied rather than guessed.

Delegation is planner work, hence `role_hint="planner"`. Read back `active_role`: the hint is
a request, and a credential minted `--role worker` cannot be promoted from here — it has to
be restarted on a different credential (step 2).

## 4. Delegate

```
delegate(id="<item>", lane="frontend|backend|mixed", tier="cheap|frontier", seat=true)
  → { enrolment_code, brief, delegation_id }
```

`lane` and `tier` are required and have no default. `get_item_details` carries a `brief` that
suggests both with its basis — read it, then choose. The server will not guess what you are
willing to pay for.

`seat=true` mints a worker seat **bound to the item**, which is what makes the child claim it
at registration rather than racing for it.

`bound_only=true` (with `seat=true`) is the opt-in that stops the child taking anything else.
Once its bound item leaves `in_progress`, `claim_review`, `claim_next`, `claim_item`,
`claim_cluster` and `next_cluster` refuse and name the binding, and the child is told to
exit. Omit the flag and the child may review other items after it finishes — that is today's
behaviour, and `gban fleet until` does not set the flag, because a wave relies on finished bound
workers reviewing each other.

Delegate whole items, never fragments. If it has no title, touchpoints and acceptance, it is
not ready to hand over — the touchpoints become the area reservations that stop the child
colliding with other work. File it properly or do it inline.

Common refusals, none of which are bugs: the item is blocked; you are holding it yourself;
someone else has an open delegation on it; its areas are reserved by another agent, in which
case **nothing is written at all** and you should pick a different item.

## 5. Spawn

```
spawn(enrolment_code="…", tier="cheap", item="<item>", wave="<name>")
  → { agent_id }
```

Paste `brief.text` from step 4 into the child's instructions.

A problem you work around while building (tooling, config, credentials, drains, docs) that a user could also hit is filed as a bug, even after a hand fix, naming what failed, why nothing surfaced it, and what check would have; a problem in Graphban itself goes upstream with `report_graphban_issue`, one this project's users could hit is filed in this project.

### Brief → pstack template (PRD-44 D3)

When the child is a pstack `poteto-agent`, map `brief.text` fields to the pstack template so
the child is a Graphban worker rather than a freelance Cursor session:

| pstack field | Graphban source |
|---|---|
| GOAL | `brief.summary` / item title |
| SCOPE | `brief.touchpoints` — **whitelist** of predicted write areas (may write these; anything else is out) |
| ACCEPTANCE | item acceptance / checklist |
| VERIFY | the operating loop in `AGENTS.md` (both DB engines; real PRD) |
| STANDING | `AGENTS.md` invariants, pasted or pointed at |

Touchpoints are a **whitelist**, not a blacklist and not default-allow. Well outside them →
stop and flag. If the PRD or item description forbids a file listed in touchpoints, the **PRD
wins**: stop and flag. Touchpoints are not a must-write list.

No schema change to `brief` is needed — the mapping is in the prompt, not the server
(PRD-44 D7).

If the adapter is `gbagent`, `turns` and `window` are **required** — it refuses to guess them,
and a spawn without them exits before registering. That presents as a delegation that expired
with nothing claimed, not as an error on the spawn, so check these first when a child never
appears.

If a child exits 1 before registering and the spawn's stderr tail shows `EPERM` on a path under
the home directory (`~/.qwen`, `~/.cursor`), `sandbox initialization failed`, or `Not logged in`
from a machine that is logged in, the parent harness is sandboxed and the child inherited it
(Grok's `[sandbox] profile`). `gbfleet doctor --adapter <vendor>` names it and the remedy;
`docs/fleet-adapters.md` "A sandboxed parent is every child's sandbox" has the measurements.

## 6. Read the outcome from the ledger

Nothing is pushed back to you. Read the item, or `fleet_status`. `spawn` returns an agent id at
registration and nothing after it — that is the design, not a gap. Your context grows by two
tool results instead of by a child's transcript.

Do not wait for the user to ask how the wave is doing. After the first successful spawn,
attach a periodic watcher with the harness's scheduler/loop so status comes back on its
own. In Grok that is the `watch-wave` skill (`scheduler_create`). Going idle after spawn
is why they have to nudge. Attach `graphban-answer` in that same turn. A decision the
child cannot quote comes back as a `wait:decision`.

Three independent timers: the delegation lease (600s) decides open versus expired, the item
lease starts fresh at the claim, and the seat expires after 30 minutes. `expired, nothing
claimed` is a real state — it means the child never registered.

## 7. You may not sign off your own delegation

`sign_off` and `claim_review` refuse a reviewer who is the delegation's `delegated_by`. You
chose the item, wrote the brief and picked the tier; review exists to be a second opinion. A
**bounce is still allowed**, because rejecting is not approving.

So a delegated item needs a second agent to review it. Plan for that, or the work stops at
`review` with nobody entitled to clear it.

## Before a wave of seats

`delegate(seat=true)` is one item. Several seats is `mint_enrolment`.

- `propose_allocation` first. It names workers and which cluster each would take. Nothing is assigned until `assign_role`.
- `collision_clusters(holds=true)` before claiming. `predicted: true` means the grouping used inferred areas.
- `mint_enrolment(review_only=true)` when that seat may review and must not take build work. The child still registers as `worker`. One seat per agent: two agents on one seat cannot review each other.
- `retire_wave` revokes the seats you minted and releases what they hold. It does not stop the processes. `agents_still_running` are still building against dead seats.

## When not to use this

A whole PRD is `graphban-wave`. It runs `gban fleet until` for that PRD. Fanning the items out
from here keeps a frontier context polling for the wave's whole length.
