# graphban-fleet

The **fleet supervisor**: a thin local client that runs where the agents actually run.
It spawns vendor CLI processes holding seats the Graphban *server* issued, and it reaps
them. Ships as `graphban-fleet`, with a `gbfleet` entry point.

Specified by [PRD-22](https://github.com/asc-me/graphban/blob/main/docs/prd-22-fleet-supervisor.md).

## Two servers, and only one of them has authority

Arbitration is remote and authoritative; process control is local and unprivileged.
A planner attaches both:

```
planner (a terminal, or an in-session orchestrator)
 ├─ graphban   (remote HTTP)  → mint_enrolment, propose_allocation, assign_role, fleet_status
 └─ gbfleet    (local stdio)  → spawn, stop, ps, orphans
```

`gbfleet` runs on the developer's machine and the Graphban server never learns its calls
happened. There are **no HTTP routes on the local surface**. Authentication there is
process ownership — the planner speaks over a pipe to a child it launched — not a
credential.

**The supervisor holds no authority of its own.** It can only launch a process holding a
seat the server issued, to do work the server arbitrates. Delete it and every invariant
still holds; the fleet just needs a human to open terminals again. It is explicitly
**not a security boundary** (PRD-22 D-k): a compromised vendor binary has whatever the
user has, and the worktree is a blast-radius convention, not a sandbox.

## Why it is in this repository, and not inside `backend/`

**Not a second repository,** because the client↔server contract has no schema anywhere —
the enrolment code format and its TTL, `register_agent`'s return shape, `independent()`'s
seat semantics, the directive envelope. All of it is changeable in a single PR here, and
a cross-repo break would present as absence reading clean: the fleet still spawns,
nothing errors, review stops being independent.

**Not inside `backend/`,** because `graphban-api` pulls fastapi, sqlalchemy, pgvector,
psycopg, alembic, redis and cryptography, and a laptop running four vendor CLIs needs
none of them. `tests/test_packaging.py` derives its forbidden-dependency set from the
backend's own list, so that separation is checked rather than asserted.

## Licence — Apache-2.0, deliberately not the repository's FSL-1.1

The repository is [FSL-1.1-Apache-2.0](https://github.com/asc-me/graphban/blob/main/LICENSE.md). This directory is
[Apache-2.0](https://github.com/asc-me/graphban/blob/main/fleet/LICENSE), and the divergence is a decision (PRD-22 §8), not an oversight:

- **The supervisor is not the moat.** It is inert without a Graphban server and holds no
  authority. FSL's Competing Use clause protects the server; it protects nothing here.
- **Adapters are the contribution this component most wants**, and they come from people
  who use other vendors' tools. A non-OSI licence is friction aimed at exactly that
  audience.
- **It is a laptop-installed developer CLI**, which is precisely the kind of dependency
  that meets a corporate licence policy scanner.
- FSL-1.1-**Apache-2.0** already commits to Apache-2.0 on a two-year delay. This brings
  that grant forward for the one component least worth protecting.

If this component is ever extracted to its own repository — the stated trigger is outside
contributors who should not hold commit access to the server — extract **the adapter
interface only**, not the supervisor.

## Install

```bash
uv tool install graphban-fleet
```

That gives you `gbfleet` and `gbagent` — the coding agent is an entry point of this package
rather than one of its own, because the supervisor resolves it on PATH like any other vendor
binary. `uv tool update-shell` once if uv says its bin directory is not on your PATH, and
`uv tool install graphban-fleet@latest` to move it forward — `uv tool upgrade` is a
no-op on a pinned install and exits saying "Nothing to upgrade", which reads as
confirmation that you are current (GRPH-984).

[`gban`](https://github.com/asc-me/graphban/blob/main/cli/README.md), the client for a human
at a terminal, is `uv tool install graphban-cli` — a separate package because it installs on
laptops that never run a wave and pulls no dependencies at all.

To run an unreleased change:

```bash
uv tool install "git+https://github.com/asc-me/graphban.git#subdirectory=fleet"
```

Releasing is [docs/releasing.md](https://github.com/asc-me/graphban/blob/main/docs/releasing.md):
the tag names the package, and the workflow refuses a tag whose version disagrees with the
pyproject.

## Running it

One wave, deterministically — you mint the seats, it spawns and reaps:

```bash
GBFLEET_API_KEY=... gbfleet up \
    --server https://cloud.agentldgr.dev --seats-file seats.txt --adapter claude
```

A seats file is one enrolment code per line. A line may also bind the seat to an item
(`WORKER-7F3K item=GRPH-755` — the child gets the BOUND instruction and claims that item
at registration, PRD-36). Both are what `until` says when it mints a seat itself; here
you say them. A mistyped token refuses the whole file before any worktree is cut, and
`doctor --seats-file` refuses it the same way.

These are the two **supervision modes** PRD-39 D-e names, and the cheap one is the default.
`deterministic` — `gbfleet up` with the seats you minted, or `gbfleet until`, which mints just
in time and stops when there is no ready work, no unsigned review and no live lease — runs the
wave with **no LLM in the loop**. `driven` is the escalation: a planner holding this local
server beside the remote one, a frontier context polling and adjudicating bounces for the
length of the wave. `doctor` prints which one you are set up for.

`gbfleet surface` (and `doctor`, which runs the same check) reads the skills and MCP
server names each installed harness would hand a child, and prints where the lists
differ. With `--server`, `--project` and `$GBFLEET_API_KEY` it stores that report for
the Harness page. A harness that could not be read is "not checked", not an empty list.
`gban doctor` runs `gbfleet doctor`, so it posts the same report.

### Choosing what a wave works on

**`until` drains the project unless you scope it.** `--prd <id>` is the lever:

```bash
gbfleet until --repo . --server <url> --project <id> --adapter <vendor> --prd GRPH-P39
```

Without it, every ready item in the project is fair game — and **parking work in `backlog` is
not a defence**, because backlog is claimable by design so a crashed agent's item gets offered
again. There is no lever in the item shape either: `Item` has no type column, so an "epic" is a
convention in a title and invisible to the claim path. Scoping the wave is the only lever
there is (GRPH-797).

**`--prd` scopes the child's credential, not only this loop's choices.** The seat each child
registers on is minted for that PRD, and the server filters every self-claim path against it —
`claim_cluster`, `next_cluster`, `claim_next` and `claim_review` (GRPH-827). This paragraph
used to say that bound seats already achieved this. They did not, and a measured wave says how
much they did not: `--prd SA-P11` delegated three items, all inside the PRD, and the children
then self-claimed six more, none of them in it — including an ops item whose checklist mutates
production, which sits top of the queue on score. A worker declined that one on its own
judgment. Judgment is not a control, and a README claiming the containment does not create it.

Two consequences worth knowing before you use it:

- **`--prd` cannot be combined with `--seats`.** A pre-minted seat carries no scope, so the
  wave would report as scoped while those children could claim anything. Refused up front.
- **Work with no PRD is unreachable by a scoped wave**, for building and for review. Most bug
  reports have no PRD. Until a second scope axis exists (GRPH-828), the choice is a scoped
  wave or a reachable backlog, and it is yours to make knowingly.

**`--prd` refuses a server that does not support it.** An older Graphban does not reject an
unrecognised `prd_id` — it drops the property and answers the unfiltered question, so the flag
would drain the project *while reporting the wave as scoped*. Before the first spawn, `until`
asks for a PRD that cannot exist: a server that filters returns nothing, one that ignores the
argument returns the project, and the second refuses the run naming what it would otherwise
have done (GRPH-800). It then reads the tool manifest and refuses again if `delegate` takes no
`scope`, because a server can filter the divvy and still mint unscoped seats — those two halves
shipped in different releases, and passing only the first is the wave that reports as scoped
while its workers are not. Needs both server-side halves; upgrade if you see either refusal.

### The build servers a project grants

`--mcp-server NAME` copies one of your MCP servers from `~/.claude.json` into each child's seat,
by exact name (GRPH-816). A project can commit the same grant so a wave does not depend on
someone remembering the flag: `<repo>/.gbfleet/servers`, one exact name per line, `#` comments
and blank lines ignored (GRPH-998). It is read from the repository root and unions with the
flag, through the same rules — no patterns, `graphban`/`gbfleet` reserved, and a name missing
from `~/.claude.json` refuses the wave before spawn, naming the file it came from. An absent file
grants nothing beyond the seat; one that exists and cannot be read refuses. Names only — the
credentials stay in `~/.claude.json`. qwen-code's `--allowed-mcp-server-names` gets the same
names. `agy` writes them into the worktree seat (`.agents/mcp_config.json`) alongside
graphban; it has no allowlist flag, so the operator's global `mcp_config.json` still loads.
`dsh` writes them into a private `--patch` YAML overlay (no allowlist flag either;
`~/.dsh/profiles/headless/cordis.patch.yml` still loads). Grok still merges the
operator's servers; this adds the build ones to Claude and Qwen.
`gbfleet surface` does not read this file — it reports what a child loads with no wave grant.

### What a child can reach, and what it cannot

`--strict-mcp-config` bounds the child's **tool** surface (GRPH-802). It bounds nothing else:
the child runs headless with `--dangerously-skip-permissions` and a full shell, and whatever
CLIs are on the operator's `PATH` are authenticated to whatever the operator last logged into.

So the supervisor prepends a directory of **refusing stubs** to each child's `PATH`
(GRPH-818): `railway`, `vercel`, `fly`, `heroku`, `aws`, `gcloud`, `az`, `doctl`, `kubectl`,
`helm`, `terraform`, `op`, `gh`, `psql`, `mysql`, `mongosh`, `redis-cli`. Each prints why it
refused and exits 126.

```bash
gbfleet until … --allow psql          # keep local-container verification
gbfleet until … --deny ssh            # add your own
```

`docker` is deliberately **not** denied — children verifying migrations against throwaway
Postgres containers is the evidence worth having. `gh` is denied because the supervisor opens
PRs itself now, while `gh api` is an arbitrary authenticated write to the whole forge.

**This stops an agent that wandered, not one that is trying.** An absolute path walks straight
past it, and a model that wanted to would find that in one step. The honest claim is that a
child reaching for a deployment CLI *by name* gets a refusal, and you read it in a log instead
of an incident. A sandbox is what bounds a determined process; this is not one.

### The other half: an item's prose is an instruction channel

A description is free text written by whoever filed the item, and it reaches the child as
instructions. On 2026-09-08 one item's prose asked for production work and a cheap-tier worker
did it — rotated a key, deleted rows, set environment variables on a hosted platform,
redeployed — while its four declared touchpoints were ordinary repository files, none of which
it modified. Touchpoints are a claim about FILES; there was no way to say an item reaches
outside the repository at all, so that item was structurally identical to a docs change.

Three layers now, and they are worth telling apart because only the first is a boundary:

1. **An item can declare `reach = deploy`** (GRPH-832), and one that does is refused to every
   seat, on every path — `delegate`, `claim_cluster`, `claim_next`, the bound-seat claim. Only
   a signed-in person can set or clear it: the field rides on `PATCH /api/items/{id}`, which
   takes a bearer JWT, and an agent's `update_item` refuses it outright rather than ignoring
   it. **It depends on somebody setting it**, and every item that exists defaults to `repo`.
2. **Prose that reads like deployment work costs the delegator one deliberate argument.**
   `delegate` quotes the offending lines back and refuses until `acknowledge_reach=true`,
   which is recorded against the delegation. This is a heuristic and deliberately not a
   boundary — no reader of free text can tell "rotate the production key" from "a worker
   rotated the production key", and this file contains both.
3. **The child is told where the job ends** — its instruction says the worktree is the
   boundary and to block the item rather than act on a running system. Not a control at all. A
   worker on the reported wave did exactly this unprompted; asking every time beats hoping.

What remains open, stated plainly: an agent planner can acknowledge its way past layer 2, a
`repo` default is only as good as the person who reviewed the item, and layer 3 persuades
rather than prevents. Scope waves to PRDs you control.

### Seeing a wave before you run it

```bash
gbfleet until --repo . --server <url> --project <id> --adapter <vendor> --prd <id> --dry-run
```

Prints what would be delegated — the free clusters, the held ones with who holds them and when
they free, and whether `--max-workers` is capping the list — then exits. It takes no lock,
mints no seat and cuts no worktree, so it can be asked while a wave is already running.

It calls the same `collision_clusters` the loop calls and applies the same split, rather than
modelling the wave separately: a dry run that models it can reassure you about a plan the loop
does not have.

### When a wave ends because of the vendor, not the fleet

A child that exits before registering reads as a broken adapter, and that is right for almost
every case. It was wrong for one whole class. A measured wave ended
`{"ok": false, "reason": "cap", "spawned": 6, "minted": 0}` after three children died in under
a second each, reported as `adapter 'claude': child exited 1 before registering. stderr tail:`
— followed by nothing, because stderr was empty. The cause was 67 bytes in `stdout.log`:

```
You've hit your session limit · resets 12:20pm (America/New_York)
```

So the wave blamed the adapter, sent the operator to the vendor CLI, and ended on `cap`, which
means *you hit your own `--max-children`* and invites raising it.

`until` no longer ends there (GRPH-1247, GRPH-1372). The entitlement it launched — a record
from `gbfleet entitlement`, or the adapter's default login when none is registered — is marked
exhausted in the supervisor's memory, and the same seat is started again as a new process: on
one other record for that vendor, then, on the vendor's second limit, on the next vendor the
matrix resolves (ending at local `gbagent` when the profile allows it).

**A tier pinned with `--tier` fails over too** (GRPH-3357). The matrix does not choose for a
pinned tier, so the seat moves to your other configured lanes: the `--tier` lanes in tier-name
order, then `--adapter`, skipping any that is dead, out of quota, or forbidden by the
project's policy (`allowed_harnesses`, `local_only`). With `local_only`, a fallback needs a
local matrix row for the exact harness and model. A row for the harness default covers only
an unnamed model. Without a matrix, no fallback qualifies. Review children and later spawns in
the same run move the same way. This can land cheap work on a dearer model; a pin is not
strict, so do not configure a lane you would not want used. A block parent moves only to a
lane at `frontier` or above. The `failover` log line names the vendor and model left and
taken, and a spent vendor is not picked again in that run. When every remaining lane is
spent or forbidden, the wave ends `capacity` rather than launching a harness the policy
removed.

Nothing left ends the wave `reason: "capacity"` — not `cap`, and no longer `vendor_limit` —
with every exhausted record, the vendor's words verbatim including the reset time, any
configured lane not tried, and `vendors_launched` / `vendors_not_launched` in the JSON. You get
one notice naming the vendor, its reset text and the waiting items; it is not repeated while
those are unchanged. The mark is never written to disk, so the next wave may spend up to two
failed spawns on a vendor relearning it. Both streams are read, and both are printed when it really is a crash — a tail
of the wrong stream is indistinguishable from a child that said nothing at all. Only `claude`
carries a measured string today; the base adapter matches nothing on purpose, because a
matcher that fired on the word "limit" would relabel real crashes as billing problems.

### Work recovered from a killed wave

A wave opens by adopting what the last one stranded, and a tree with real work in it is
committed as `WIP: salvaged by gbfleet`. That commit used to stay **local**: one measured
takeover recovered 614 insertions across exactly one item's touchpoints, and the item was
re-delegated minutes later, branched from `main`, and rebuilt every line. The work was
recovered and lost in the same move.

Salvaged work now gets the same two steps a finished child's work gets — pushed, then a draft
PR naming the item it belongs to, with the receipt written on the item (GRPH-830). The item id
comes from the dead child's own record, so a record written by an older supervisor still
publishes the branch and simply has nobody to hand the receipt to. A tree whose only
uncommitted file was the seat is still not published: `ONLY_CREDENTIAL` is not `SALVAGED`, and
a pushed empty branch per dead child would make every crash look like work.

### Blocks

A block is one item whose description carries a fenced `block` section: JSON with `pieces`, each
with an `id`, a `job`, `touchpoints`, a `check` and an `owner` (`parent` or `subagent`) — the
shape decompose proposes. The drain hands it to one child, the block parent:

- at tier `frontier` or above, whatever `--tier` or the brief says. With no lane there, the item
  is refused by name; it is never run on a cheap lane, and never batched with another item.
- with every piece's path declared on the item first, so its reservation covers the block.
- with a wall clock of `--child-wall-clock` plus half of it again per piece, up to six times it.

The commit that finishes a piece ends with `Block-Piece: <item>/<piece>`. A parent that is
stopped is salvaged like any child, and the next one resumes the branch and is told which pieces
those lines mark done. A `block` section that cannot be read is refused, not built as a plain item.

A block gets one PR and one review, when every piece is done. A push before that opens no draft.
A block moved to review with a piece unfinished goes back to `in_progress` with the pieces named
(`block_held`). When the PR opens, the item and the PR body name the commits behind each piece.

A reviewer's bounce of a block names the pieces to rework on a line of its reason, such as
`Pieces: P2, P4`; the server refuses one that names none. Before the next parent starts, the
supervisor puts an empty commit on the branch with a `Block-Reopen: <item>/<piece>` line for each,
so those pieces read `to do` again and every other piece stays done. A send-back that names no
piece (red CI, a conflict with the trunk) reopens none.

#### Subagents

A piece whose `owner` is `subagent` goes to one when the run has a lane at its tier; the parent
is told to run those before it builds any of them itself, and is told nothing about handing out
when there are none. It hands pieces out from its worktree with `gbfleet piece run [PIECE ...]`; `gbfleet
piece plan` prints the order first and starts nothing. With no ids it takes every piece whose
`owner` is `subagent` and that the branch does not record as done. Each piece gets one subagent:
a vendor process of its own, in the block's worktree, with no seat, so it cannot register, claim
or sign anything.

- **What it is told.** Its job, its `file::symbol` paths, its check, the block's acceptance
  clauses its job names (all of them when it names none), the parent's `--note PIECE=TEXT`, and
  the piece's code-graph neighbours as files to read and not to change.
- **Order.** Pieces whose touchpoints do not collide run at the same time; pieces that collide
  run one after another, in the block's order. The check is the one that keeps items apart
  (`collision_clusters`): two symbols of one file do not collide, a symbol and its file do. At
  most `--subagents` run at once, or three when the drain set none.
- **Tier.** `cheap`, unless the piece's record has `"tier": "frontier"` (or `"s"`) or the parent
  passes `--tier PIECE=TIER`. The lane is the drain's `--tier` for that tier, or what the matrix
  resolves for it. A tier with no lane is refused by name; the piece is not run on another tier.
- **The gate.** A file changed outside the running pieces' paths stops the subagents running
  then, and each stopped piece is returned to the parent with the file named. It is the PR
  touchpoint gate's comparison, by file, with generated files let through as that gate lets
  them. The parent widens the piece (`--widen PIECE=PATH`, and declares the path on the item) or
  makes the change itself. A subagent that needs a neighbour changed is told to report
  `stopped: <file>` instead of editing it, and its piece is returned the same way. A new file
  counts unless `.gitignore` covers it, so a check that leaves artefacts the repository does not
  ignore (bytecode, a test cache) returns the piece, naming them.
- **Done.** A piece is done when its subagent reported `done`, exited 0, changed at least one of
  its own files and changed nothing else. The command then commits the piece's files, and only
  those, with the `Block-Piece: <item>/<piece>` line. Anything else returns the piece with its
  edits left uncommitted in the worktree. Edits already uncommitted in a piece's own files when
  its subagent starts, from an earlier attempt or from the parent, are that piece's and go into
  its commit.

`gbfleet piece run` exits 0 when every piece it was asked for is done, 1 when any was returned
or not started, and 2 when it could not run (no block in this checkout, an unreadable branch).

**Pieces the parent keeps.** It may build one of those itself when its subagent came back, or for
a reason it states as `Block-Piece-Kept: <item>/<piece> <reason>` in the commit that finishes the
piece. When the parent exits, each such piece it built with no subagent run in this checkout is
one `block_piece_kept` event, for example `GRPH-7: its parent built P2 with no subagent run; no
reason was given`. It is a report: the block goes to review either way.

**What is recorded.** Each start and end of a subagent is one line in the checkout's git
directory (`gbfleet-pieces/attempts.jsonl`), with its tier, lane, tokens and, when it came back,
why. The supervisor reads that file and the `Block-Piece` commits once per lease interval and a
last time before it reaps the parent. On a change it logs `block_pieces`, for example
`GRPH-7: pieces 1 done (P1), 1 running (P3), 1 waiting (P2)`, and posts the attempts, which the
item page and `get_item_details` show per piece. A piece the parent builds itself reads `waiting`
until its commit lands, and has no token count of its own: its tokens are the parent's. A piece a
bounce sends back reads `waiting` until it is built again.

The tier scorer's measured cells come from these attempts, not from the block. An attempt counts
as signed off when it finished its piece and the block is signed off, and as not when it came back,
a bounce named its piece, or its piece was built again. One that ended for a reason not about its model (its parent stopped,
several subagents were running when a stray file changed, git failed) is in no cell; its tokens
still count as spend. An older server refuses the report: the drain says so once and carries on.

Limits:

- One worktree is shared, so a change is attributed by path, not by process. With several
  subagents running, a file outside all of their pieces stops all of them: nothing says which
  one changed it. The same holds for the parent, which must not edit while the command runs.
- The branch is not gated between pieces. A file two pieces share goes into the commit of the
  first one to finish, as the file is then. Only the block's final head is checked, by CI and
  review.
- A subagent runs on `claude` or `qwen-code`. The other adapters need a seat of their own
  inside the worktree or on the ledger, and a lane on one of them is refused by name.
- The command reads no ledger. The supervisor writes the block, the lanes and the cap to
  `gbfleet-pieces/block.json` under the worktree's git directory when it starts the parent, and
  each subagent's brief, logs and one-line report go in `gbfleet-pieces/pieces/<piece>/` beside
  it. None of it is in the working tree, so none of it is staged, salvaged or measured. A
  piece whose brief cannot be written there is not started, and the others still run.
- A slot's worktree is used again for the next item. When the supervisor starts a child that
  is not a block parent there, it removes `block.json`, so that child cannot hand out the last
  block's pieces. If the file cannot be removed, the event `block_pieces_left` says so. The
  earlier pieces' logs stay.
- A piece id starts with a letter, a digit or `_`. A record with an id such as `..` or `-x`
  cannot be read, and is refused as any unreadable `block` section is. Decompose writes `P1`,
  `P2` and so on.

### Worktrees nobody is supervising any more

Adoption only reaches the trees of the lock it takes. `reap` runs inside the supervisor that
owns a repository, and `recover` runs it again only when a **later** supervisor takes that same
lock — so a clone nobody starts a supervisor on again keeps every worktree it ever cut.
Measured on one such clone: 1.4 GB, six worktrees left by two days of waves, 1,584 log
directories, and no supervisor running on it.

```bash
gbfleet gc
```

walks the state directory rather than one `--repo`, and where a repository's lock is **not**
held it reaps every recorded worktree whose pid is dead. Three refusals bound it, and each is a
rule rather than a judgement made at runtime:

- Removal goes through the same `reap` a supervisor runs, so it is never forced — and so a
  tree with uncommitted work in it is salvaged onto its own branch first, the commit staying
  local for `orphans` and resume to find, exactly as a supervisor's reap leaves it. What
  `reap` will not remove — content still standing after salvage, or a tree a person
  `git worktree lock`ed — is printed and left **in the record**, so the next pass still sees
  it. Dropping it is what `persist` does with a `LEFT_DIRTY` child today, and a directory
  named nowhere is a directory nobody ever reaps.
- A repository whose lock is held is not touched at all — not "its live children are spared". A
  supervisor mid-wave owns that roster and rewrites it several times a second. A lock this pass
  could not read counts as held. A dead pid in the lock file does not: the kernel released that
  flock when the process exited, however it exited, which is what makes "nobody is running
  here" a measurement rather than a guess.
- The clone itself is never deleted, and neither is any recorded path git does not list as one
  of that repository's worktrees. A record is a path in a JSON file in the temp directory, and
  `reap` salvages *inside* that path before it asks git to remove it, so a stale one pointing
  somewhere else would be a commit in somebody else's checkout rather than a no-op. That
  checkout is another agent's supervisor, and one lock per repository is what lets two agents
  work at once.

That lock is **held**, not consulted — from the moment the answer is "free" until the roster has
been rewritten. Asking and then acting is a race: between the two, a supervisor can start on that
repository, adopt the very trees being removed, and have its own roster replaced by the copy the
pass read before it arrived, leaving live children named nowhere. The pass writes nothing into the
lock file either, so it is not mistaken for a supervisor and the record a crashed one left still
reads as a crash afterwards. A supervisor that starts while a repository is being swept gets the
ordinary `RepoLocked` refusal for the seconds that sweep takes, and there is deliberately no retry
behind it: `hold` never waits, because a supervisor that queues behind another one is a supervisor
nobody asked for, and `mcp` already answers a refusal by attaching read-only rather than dying.
Read-only is a fact `mcp` states about itself, not one it infers from the lock file naming a
holder — which matters exactly here, because this pass leaves that file empty and an empty lock
file is a *held* one. An `mcp` that guessed from the record would read the sweep's empty file as
nobody home and serve as a full supervisor without the lock, spawning past `--max-workers` beside
the holder it could not see.

A removed slot's log directory goes with it; a directory any kept record still names stays,
because a live child's logs are not this command's to reclaim. `gc` exits 1 when something is on
disk that the pass could not take away, so a scheduled `gc` is an alarm rather than a no-op —
and it reports a record whose directory was already gone as *absent*, not as removed, since
"the disk is smaller" and "the roster went stale on its own" are different facts.

`up`, `until` and `mcp` run the same sweep at startup, inside the lock they hold — which is what
makes their own repository answer "held" and be skipped by the rule that protects every other
live supervisor. `gc` is that pass with nobody's wave attached, for reading it on its own.

### When a branch reaches the reviewer

A child hands work over by moving its item to `review`, and that makes the item visible to
every reviewer everywhere at once. The push is the supervisor's, and it used to happen at reap —
when the child *exited*. A bound seat does not exit when it finishes building: PRD-39 D-h tells
it to review other work in the same process, so its branch stayed local for the rest of that run
while the item advertised it.

Wave p47f lost that race. A cross-vendor reviewer took GRPH-961 and bounced it for `Branch
gb/p47f-1 and commit 63b46358 are not on origin` — correctly, since reviewing a diff you cannot
read is what GRPH-973 prevents — minutes before `origin/gb/p47f-1` was that exact sha and the
reviewer's own clone fetched it fine. The bounce still went back on the item as a reason that
reads like a verdict on the work, and still counted against the builder's vendor and model in
the preference matrix. A reviewer sharing the builder's checkout never sees this, and that is
usually a same-vendor reviewer, because `until` spawns reviewers with its own `--adapter`: the
arrangement that earns a `reviewer_diversity` receipt was the one the race broke.

The supervisor now publishes on observing the transition rather than at reap (GRPH-987): each
watch tick, a still-running child with a commit beyond its base and an item in `review` gets its
branch pushed and its attempt marked `branch_published`, which is what releases the item to
`claim_review` (GRPH-754). **A push here is not a proposal.** The refusals that decide whether a
branch may be proposed at all — undeclared files (GRPH-949) and a base the trunk has moved past
(GRPH-786) — are measured at reap, so the draft PR still waits for it.

Two lines in the wave report, because an empty `published_in_review` reads as a clean wave
whether or not anything was ever looked at:

- `REVIEW UNREADABLE <branch>` — an item was in `review` while its branch could not be made
  readable. A bounce on one of those is not the builder's, and the same fact is appended to the
  child's `exit_meaning` so the attempt row says so too.
- `REVIEW UNREADABLE unmeasured` — the ledger could not be asked what was in review, so no
  observation was made. `ALLOWED_TOOLS` is two reads and `search_items` is not one of them, so
  this is the normal state for a pure supervisor client; `until` passes the planner, which can
  read items.

### Why a wave is not spawning

`--max-workers 3` yielding one running child is a symptom anyone can see. Why, used not to be
readable anywhere — and on the reported wave that produced a confident wrong answer rather than
a slow one: with the repository open and the touchpoints in hand, the operator concluded an
item was being wrongly held and inferred directory-level clustering from the symptom. A later
spawn into a genuinely disjoint cluster disproved it.

`--dry-run` now carries two things it did not (GRPH-833):

- **why each held cluster is held** — which of its areas the reservation covers, whose it is,
  and under which rule (`exact`, `glob`, `directory`, `prefix`). `directory` is the broad one:
  every pair of files in one directory relates, so a directory of five files collapses five
  items into one cluster. That is a defensible clustering heuristic and a costly reservation
  rule, and it was impossible to tell which you were looking at.
- **the reservation table itself.** This is the one that was missing entirely, because a
  cluster is only in the partition while its items are claimable — the moment an item is
  claimed its cluster leaves the divvy, taking its still-blocking reservation off every read.
  A wave with no free clusters and no held ones had nothing to show for itself at all.

Each row says whether the hold is actually **blocking**. A reservation held by an agent the
roster calls offline still exists and is already ignored (GRPH-808); seeing the row without
that fact sends you looking for a collision that is not happening. `offline` and `retired` are
kept apart on purpose: an offline holder's lease will lapse, a retired seat can never register
again, and "wait" and "stop waiting" are different instructions.
### A drain that outlives your terminal

`gbfleet until` runs for as long as the process that started it, and no longer. That is not a
detail — it is the root of the memory kill above: the wave was a background task a harness
owned, so the harness stopped it. `gbfleet service` hands it to the machine's own supervisor
instead (GRPH-844):

```bash
gbfleet service install -- --repo /srv/graphban --server http://box:8080 \
    --project graphban --adapter claude --max-workers 2
gbfleet service status
gbfleet service uninstall
```

A LaunchAgent on macOS, a `systemd --user` unit on Linux, Task Scheduler (`schtasks`) on
Windows. **User domain only** — a root / Session-0 installer is a different program with
different failure modes, and even the server's has never been walked privileged. On Windows
that means a per-user scheduled task with InteractiveToken, never an `sc.exe` service: Session
0 is where no vendor CLI's login lives (GRPH-852). Everything after the subcommand goes to
`until` unchanged, so `gbfleet until --help` stays the authority on its own flags, and
`--dry-run` prints the unit without writing it.

Five things about it are worth knowing before you run it:

- **The PATH is the thing most likely to be wrong.** A supervisor's job gets a minimal PATH,
  and every vendor CLI the fleet exists to run lives somewhere that PATH does not contain. So
  the installing shell's PATH is captured into the unit, `status` prints it back, and `doctor`
  FAILs a service whose PATH is empty. A drain that starts, is reported running, and resolves
  no adapter is the failure this design most easily produces.
- **The key is never in the unit.** A unit file is world-readable. `until` takes its
  credential only from `$GBFLEET_API_KEY`, so `install` reads it from your shell and writes it
  to an owner-only file the unit references — `EnvironmentFile=` on systemd, a sourced `sh -c`
  on launchd, a `.cmd` runner on Windows Task Scheduler. Two guards refuse a unit that would
  carry one anyway, and `uninstall` removes the key file with the unit.
- **`--every` is a real cost, not a formality.** `until` EXITS when there is no ready work,
  which is success — so the restart delay *is* the polling interval. Each cycle registers one
  planner agent (`register_agent` always creates a row; it never reuses one by label), so the
  default is 300s rather than seconds.
- **Not running is usually correct.** For most of every cycle a healthy drain is stopped, and
  the last exit code is what separates that from a dead one. `status` says `idle between runs,
  last exit 0`; `doctor` calls it PASS. Only a non-zero exit is a fault.
- **It holds the repo lock for the whole clone.** The lock is per git *common dir*, so while a
  drain runs, interactive `gbfleet up` on that checkout is refused — and a worktree is the same
  clone. Two drains want two clones. The install prints which path it will hold.

On a headless Linux box, `systemd --user` services stop when your last session ends, so a drain
installed over ssh dies at logout. `install` warns and `status` prints `linger:` every time;
`loginctl enable-linger <user>` is the whole fix. On Windows the logout policy is named on
every status line — default **run only when the user is logged on** (the LaunchAgent
analogue). "Run whether logged on" is not offered until a walk proves vendor CLIs survive it.

### When the machine is the limit

A wave stopped mid-run with *"Background command was stopped because the system is running
low on memory"*, the supervisor gone and its children with it. Nothing in the fleet had any
idea: `up` could count seats, workers, children and wall-clock, and could not count the one
resource that actually ran out. The wave summary said `3 seat(s) never redeemed`, which reads
exactly like a cap, a crash or a broken adapter.

So the spawn loop asks the kernel before each child (GRPH-842):

```bash
gbfleet doctor
  [PASS   ] memory headroom — 8.8 GB available, 2.0 GB reserved, 0.7 GB per child: room for 9
```

```json
"gated": ["3.1 GB available, 2.0 GB reserved: no room for another 0.7 GB child"],
"headroom_bytes": 3328599654
```

**Both keys, always** — an empty `gated` means "nothing was refused" only when
`headroom_bytes` is a number. `null` means the host could not be asked and the gate never
bound, which is otherwise indistinguishable from a roomy machine.

Three things about it are deliberate:

- **It never blocks the first child.** A wave that spawns nothing produces nothing, and a bad
  reading would then cost the operator everything rather than one slot. The gate binds from
  the second child on, which is where the kill happened.
- **An unmeasurable host does not bind it.** `hostos.available_memory` answers `None` where
  the platform has no cheap way to ask, and `doctor` reports UNKNOWN. Grounding the fleet on
  a question nobody could answer is the opposite failure and just as expensive.
- **It divides a live reading; it does not model the machine.** The per-child figure is only
  a divisor. Measured on the 24 GB box where this happened: eleven live Claude Code processes
  came to 2.5 GB resident, the largest reading 671 MB peak `phys_footprint`, while Chrome, Arc
  and Cursor held 7.3 GB between them and the box read `207M unused` with no fleet running at
  all. Three children was about 2 GB. **The wave was the straw and not the load**, so a gate
  that guessed at fleet usage would have been gating the wrong thing.

A child spawned seconds ago has not reached its footprint yet, so each spawn is charged
against the reading taken when the loop began and the verdict uses whichever of the two is
worse. The live reading catches up within seconds and takes over.

### What a wave spent, and stopping it

The terminal JSON now carries a `spend` block, and every wave has one:

```json
"spend": {"tokens_in": 412000, "tokens_out": 38000, "tokens": 450000,
          "reported": 2, "unreported": 4, "by_child": [...]}
```

**`reported` and `unreported` are the point**, not decoration. `450000 tokens` reads as the
wave's cost, and it is not the wave's cost if four of six children were never counted — only
vendors that print a result record contribute, and today that is `gbagent` alone. A child that
said nothing contributes nothing, which is never the same as zero.

```bash
gbfleet until … --budget 2000000        # tokens, not currency
```

The wave ends `reason: "budget"` once the children that reported have spent that much. Running
children are left to their own ends: killing one spends the tokens and throws away the work,
which is the only outcome worse than going over.

**In tokens because that is what can be counted.** PRD-41 §7 already defines cost for this
system as tokens-to-sign-off, and a currency figure would need a per-vendor, per-model price
table that goes stale in silence — a stale price is worse than none, because somebody acts on
it.

**`--budget` is refused when the adapter reports nothing** (GRPH-834). A cap over `claude`
today is not a loose cap: nothing would ever be counted against it, so it could never fire, and
the wave would look bounded while being unbounded. The refusal names the adapters that do
report, before the lock and before any worktree.

### Work whose dependency has not landed

`done` in the ledger means *attested*, not *merged*. An attestation binds to a commit and
nothing claims that commit went anywhere — so an item can be finished while its work exists
only on a feature branch. Children branch from the remote default, so a dependent item would
be built without it, and `blocked_by` cannot warn you: it lists *unfinished* dependencies, and
this one is finished.

`until` therefore **holds** an item whose finished dependency's commit is provably not an
ancestor of the base, names the dependency and the commit, and moves to the next cluster
(GRPH-798). The wave continues on work that is buildable; the remedy is a merge.

**`--merge` finishes that merge itself** (GRPH-846; `until --merge` and `up --merge`, default
off). Every held item was idle fleet time waiting for a person to click — the one step in the
loop with no model and no timer behind it — and the person was merging on the strength of a
review they did not do. Under the flag, when the supervisor sees an item reach `done` (it left
`review`, or the hold names it as the finished dependency), it marks the item's PR ready if it
is a draft and enables squash auto-merge through `gh`, as the operator's own login, exactly as
it already opens the draft. Nothing is assumed; each of these is checked and any miss is
reported with the check that failed, and the item is left alone:

- the item is `done`, and its PR is open and comes from this repository, not a fork;
- **the PR head is the commit the `fleet.sign_off` attestation names** — a commit, never a
  branch name, because a push after review keeps the name and changes the head, and that is
  the case this exists to catch;
- CI has attested `suite_green` on that same commit;
- the forge reports it `MERGEABLE` / `CLEAN`. `BLOCKED` while a check is still running
  is the required CI job, which posts `suite_green` before that job finishes, and is
  asked again on the next tick. `BLOCKED` after every check has finished is branch
  protection asking for something this process is not, and is reported as `skipped` —
  the backstop stays.

A merge the supervisor cannot perform — no `gh`, protection, a fork, a refusal — is `skipped`,
not `ok`, the same distinction the draft PR makes. A merge that lands is recorded on the item
as a `url` receipt naming the **merge commit**: a squash rewrites the SHA, so the reviewed
commit is never an ancestor of the trunk afterwards, and without that receipt the hold above
would never clear. The base is re-fetched after a merge and any item held on it is offered
again on the next tick, without a restart. The summary prints one line per outcome —
`MERGED`, `MERGE PENDING` (auto-merge armed, the forge merges when its requirements are met),
`MERGE SKIPPED`, `MERGE HELD` — because those are different facts a person acts on differently.

A closed PR is not a merge target (GRPH-1577). When the item still names an older PR — the
first URL in its evidence, or a `pr` field left on a superseded branch — the merge uses the
open PR whose head is the signed-off commit. A closed PR for the old branch is skipped and
the next candidate is tried. A miss that can still clear (CI has not attested `suite_green`,
a cooldown, auto-merge armed) keeps the item in the drain: `until` waits and asks again, and
does not exit `idle` while that signed-off item is unmerged. If the process has to stop
first, the reason is `merge-pending` and the summary names the item. A conflict, or a head
that moved after sign-off, reopens the item to `next` and records a note naming the files or
the commits.

Under `up --merge` the supervisor's client gains three tools it does not otherwise hold —
`get_item_details`, `related_work` and one write, `update_item` for the receipt. That is the
widening PRD-22 §4 warns about, taken only under the flag that asks for it by name; a plain
`up` keeps the client it always had, and `ALLOWED_TOOLS` itself is unchanged.

**`until --on review-ready --merge`** (GRPH-2359) finishes the merge for items the standing
review watcher's own reviewers signed off — items no drain owns, which `until --merge` would
otherwise leave done with their PR open. It is the same merge with the same checks: pinned to
the signed-off commit, waiting while CI has not attested or a cooldown runs, recorded only once
the merge commit is on the base (resolved as a wave resolves it; `--base` names another). Only
items this watcher's children reviewed are asked; it never walks every `done` item. Its client
holds `up --merge`'s tools plus `bounce`, so a moved head or a conflict goes back to its author
as the watcher's registered agent; a write it is refused is logged as `watcher: merge …` and the
item is blocked with the reason rather than watched for ever. The watcher stays up while a
merge it was handed is still pending and exits once none is. Each reviewer it starts leaves a
merge record (`review-<item>.merge`) in the watcher's state directory, cleared once the merger
is finished with the item (merged, bounced, blocked or skipped), and every watcher process
reads those records (GRPH-2376): one restarted while a merge waits on CI still finishes it, and
one that finds an earlier watcher's reviewer still running stays up and merges once that
reviewer exits. An item no reviewer of the watcher took has no record and is never merged by
it. Without `--merge` it records nothing and merges nothing.

It follows the PRD page's "Watcher may merge" box (GRPH-3529). The box is read again before
each merge, so ticking or unticking it after the sign-off is respected. While it is off the
item is still reviewed and signed off, but the watcher does not push to, rebase, bounce or
merge its PR: it logs once that the merge was left to a person, and does not stay up for that
item alone. The merge record stays, so a later watcher process merges once the box is ticked,
and records a merge a person made. An auto-merge already armed on the PR
is not withdrawn: GitHub still completes it. If the box cannot be read, nothing is merged and it is asked
again on a later cycle. An item with no PRD, such as one on a maintenance line, is merged as
described above.

A dependency whose commit this clone has never seen is reported and **not** acted on — that is
an unknown, not an absence, and refusing on it would stop every wave on a fresh clone. The
base is fetched once per wave first, or a stale remote-tracking ref would measure everything
as already merged.

This is a supervisor check and cannot be a server one: the server holds an item id and a
commit and has no repository to resolve them against. A human calling `delegate` by hand is
not protected by it.

Or hand the local surface to a planner over stdio:

```bash
GBFLEET_API_KEY=... gbfleet mcp --server https://cloud.agentldgr.dev
```

With no `--repo` and no `--project`, both come from the directory it was started in
(GRPH-2688). The repository is the checkout around cwd. The project is the one readable
project whose `repo_url` is one of that checkout's git remotes, or, when no remote matches,
the one whose id or name is the checkout's directory name. Anything else exits 2 with the
reason on stderr and serves nothing: no match, several matches, a project whose repository
could not be read (it may be the one that matches), or a server that did not answer. Name
the project with `--project` to skip the lookup; a named project is used as given.

`spawn` starts **one** child and takes no count. The planner decides how many to run —
it holds both servers, so it can read `collision_clusters` and `get_backlog` itself, mint
that many seats, and call `spawn` once each. The supervisor executes.

**Delegate to a seat (PRD-36).** A parent that wants one item built on a cheaper model
does it in two calls and keeps working: `delegate(id, lane, tier, seat=true)` on the
Graphban server mints a worker seat *bound* to the item and returns its code; then
`spawn(enrolment_code=<code>, tier="cheap", item=<id>)` here. Registering on a bound seat
claims the item server-side, so the child holds it from its first call and never touches
`claim_cluster`; the spawn reply echoes the roster's `assigned` block (`claimed`, or
`taken` with who holds it). `tier` resolves through a table the operator names at launch —
`gbfleet mcp --tier cheap=gbagent:qwen3.6:35b-a3b-coding-mtp-det --tier
frontier=claude:opus` — fixed for the life of the process, and an explicit `adapter`
overrides it. `gbfleet until` takes the same `--tier` table plus `--request cheap|frontier`
for what its own delegations ask, and mints bound seats for the seeds it delegates, so the
divvy no longer decides what its children claim. Review children run on `--adapter`, not on a
tier lane, so name their model with `until --model` (GRPH-3117): without it they run the
vendor's default, which nothing here knows, and their sign-offs read `model undeclared`.
Before each child starts, the supervisor records its vendor, model and tier on the seat
(`POST /api/fleet/seat-launches`), so the agent record names them even when the child does
not. `--lane-tier frontend=frontier`
(repeatable, GRPH-2913) requests one lane at a named tier while every other lane keeps
`--request`, else the brief; a bounce's `needs_tier` and a block parent still outrank it.
The drain logs the lane tiers in force at startup (`preferences`), and a delegation a lane
preference set carries `tier <t> by lane_preference <lane>=<t>` in its note. Without a
preference, the brief itself suggests `frontier` (basis `fidelity`) for a first-attempt
high-fidelity frontend item. The outcome comes back through the ledger
— the item moving on the board — never as a reply in the parent's context.

**The preference matrix (PRD-37).** A tier with no `--tier` flag resolves through
`src/gbfleet/matrix.toml`, a committed table of harness × model × lane × tier rows
with a status (`verified`, `unverified`, `failed`, `unregistered`) and the item that proved
it — facts only, reviewed like code. Resolution runs in a fixed order: the rows for the
tier → the project's policy (`local_only`, `allowed_harnesses`) → the user's profile (an ordered allowlist of harnesses or `harness:model` keys, weights
over `cost`/`quality`/`latency`/`locality`, excludes) → `failed` rows out → what this
machine has installed → score → ties (verified first, then the user's own order, then the
row's `order`). Profile and policy come from the server: `gbfleet mcp` and `gbfleet until`
read them off `fleet_status` **once at launch** (a change is read at the next launch, PRD-36
D16) — the profile is the API key owner's, with a per-project override, edited in the Fleet
view under the Wave tab; the policy is the project's. A key whose owner has no profile, or a
server that cannot be reached at launch, resolves on matrix order and policy alone and the
explanation says `profile: none`. **The tier map (GRPH-1003)** layers on top of the packaged
matrix: a deployment may pin which model a harness runs for a tier in the Fleet page, and
`gbfleet mcp` / `gbfleet until` read those overrides off the same `fleet_status` call, once at
wave start, so the map outlives a restart and is not baked into the wheel. The committed
`matrix.toml` stays the DEFAULT — an override can only pin a model the catalog already names
for that harness and tier, never add one, and clearing the map falls back to the packaged
rows rather than to an empty map that would route nothing. A server that cannot be reached is
reported as *the tier map was not read, not empty* and the wave resolves on the packaged
matrix, because the two states route identically and only the report can tell them apart.
`gbfleet doctor` prints a `tier map` finding naming what it resolved under. Cross-vendor review is the server's preference at `claim_review`,
not a matrix rule: `reviewer_cross_vendor` left with the `role` axis (PRD-39 S5). Every spawned child is told, in the same sentence
as its enrolment code, to register with `capabilities={vendor, model?, tier}` for what the
supervisor actually launched (GRPH-732), so the ledger can attribute its outcome; only a NAMED
model is declared, since a vendor default is unknowable from here. Measured `quality` and `latency`
also ride on `fleet_status` (per declared vendor × model × lane × tier, with `n`); the resolver
reads the cell for the lane being resolved, never a pooled one, and counts an axis only past
`n ≥ 5`. The spawn reply carries `resolution`: `source` (`flag`
or `matrix`), how many rows survived each step, what each step dropped and why, the winner
with its per-axis numbers, and the runner-up. An empty resolution is a tool error naming
the step that emptied it — there is no silent default. Measured axes need `n ≥ 5` before
they count and say `unmeasured` until then. `--matrix PATH` on `mcp`, `until` and `doctor`
swaps the file; `gbfleet doctor` prints every row against this machine and what each
role/tier would resolve to. The file is TOML, not the YAML the PRD first wrote, because
gbfleet is httpx-thin by requirement and `tomllib` is standard library.

**Name the project.** A credential that spans several projects resolves a call that names
none to its *default* project, and that is not where the seats were minted: the child
registers on the seat's project (the server takes it from the seat), but the supervisor's
roster read and the child's own reads land elsewhere — the child never appears on the
roster the supervisor polls and reads a backlog that is not its own. `gbfleet mcp`,
`gbfleet until` and `gbfleet doctor` take `--project <id>`, named on every call; `doctor`
fails a multi-project key that gives none. The child learns its project from the
registration reply and names it afterwards (GRPH-718, GRPH-719).

**What a wave reports about itself.** Beyond spawn and reap, `up` and `until` print four
findings the signing agent otherwise has no way to see, all measured from the worktrees the
supervisor already owns and none of them acted on:

- `BASE <ref> — <which rule named it> [<source>]` — what every child of this wave was cut
  from. Three rules can name it, first answer wins: the operator's `--base`, the project's
  MEASURED `gitops.base_branch`, or the remote's own default ref (GRPH-1012). The ref alone
  cannot say which, and that is the finding: a project that measured its trunk and a project
  nobody asked both land on `origin/main`, and only the second is an accident that reads as a
  decision. An unmeasured gitops base is reported as unmeasured, never as a rule that named
  `main`. Fetched before the first worktree is cut, so the base is current rather than as
  fresh as this clone's last fetch. `gbfleet mcp` resolves the same three once at startup —
  the RULE is fixed for the life of the process — and fetches the ref again before every
  worktree `spawn` cuts, because that process outlives the fetch by hours and a child cut
  from the startup one would be built on a trunk that has since moved. `spawn` repeats the
  answer in its reply, per child, and a fetch it could not complete says so there rather than
  letting the resolve-time note pass a stale ref off as current.
- `COLLIDED <path>: changed on <branch>, <branch>` — two workers changed the same file. The
  failure the partition exists to prevent, observed rather than predicted: exact paths, no
  coverage rule, and true whether the touchpoints were wrong or the divvy was.
- `UNDECLARED <branch>: changed N file(s) no touchpoint covers` — the partition's INPUT was
  wrong. Compared against the declaration as it stood when work was handed out, which is the
  snapshot the divvy used. An item that declared nothing is not drift; its areas were
  predicted, which the board already marks.
- `BEHIND <branch>: cut from a base N commit(s) behind origin/main` — how much landed on the
  trunk while the child worked. Two agents can each be green on their own base and conflict
  on merge, and nothing else in the system can see it: the server has no git, the signing agent
  gets a branch with no indication of what its diff is against, and the child was cut from
  its base at spawn and never looked again. The trunk is fetched once per wave before measuring —
  a remote-tracking ref is only as fresh as its last fetch, and a check that skipped it would
  report every branch as current. `BEHIND unmeasured: <reason>` when it could not be asked,
  because that is not the same as nothing having moved. Being behind withholds the PR only
  when those commits change a file the branch also changes, or `git merge-tree --write-tree`
  reports a conflict (GRPH-1087). Otherwise the branch is proposed, and the line ends with
  `N behind <ref>, no shared files, merges clean` — the same sentence is in the PR body.
  Rebasing stays a person's call.

Vendors and what each of them needs: [`docs/fleet-adapters.md`](https://github.com/asc-me/graphban/blob/main/docs/fleet-adapters.md).

## Development

```bash
cd fleet
uv venv --python 3.12 .venv
uv pip install -e ".[dev]"
.venv/bin/python -m pytest -q
```

The suite fails loudly if the package is not installed, rather than testing an
uninstalled fallback and passing.

## Verified on the deployed instance

On 2026-09-05 a session delegated this item to a bound seat, and gbfleet resolved
the cheap tier through the preference matrix with no --tier flag.
