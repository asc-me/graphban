# Fleet

The **Fleet** page shows who is working on this project and what they can be spawned as.
This is the user guide to the page. The operator runbook for running a remote fleet is
[fleet-remote.md](fleet-remote.md); adapters are in [fleet-adapters.md](fleet-adapters.md).

It has two tabs: **Fleet management** and **Harness config**.

## Fleet management

- **Roster**: the agents registered on this project and what each holds. Offline agents fade
  rather than vanish, because one that died holding a branch is what you need to see. Rows can
  read "not enrolled", "branch orphaned" or "holding nothing".
- **Provision a wave**: mint one seat per agent. A seat grants a role for one session and expires;
  paste it into the agent's prompt, not its MCP config. A wave is one round of work: its name
  becomes the branch prefix. **End wave** (inside the Wave tab, behind a confirmation) revokes every seat and releases every lease it
  issued, is irreversible, and names which wave. A seat is not an API key: the key is minted on
  Settings → API keys. A wave key minted here is swept by End wave; a key you made yourself is never swept.
- **Review queue**: items waiting for a second pair of eyes, with who built each.
- **Ready work**: non-colliding work and why anything held back is waiting.
- Prompt snippets and install steps for an all-in-one agent or planner, and supervisor setup.

### Labels on the pull request (GRPH-3487)

When gbfleet opens a pull request, on the `gh` route and on the REST route, it labels it from
the tasks it carries: `type: fix`, the PRD id (described with the PRD's title, shortened to
GitHub's 100-character limit) and `area: web`, one label per distinct value. A fact the task
does not record adds no label. A missing label is created once; an existing one is reused.
A task with `severity: security` gets these labels and nothing that says it is a security fix:
not in a label, label description, title, body, branch name or comment.

Labels never hold up work. If GitHub refuses one or the call allowance is spent, the pull
request still opens and the drain log prints `labels missing: <names> (<reason>)`. A task
the drain cannot read, or a client that may not call `get_item_details`, is named in that
same log line. Creating a label that another drain just created is treated as success.

Labels then follow the task (GRPH-3488). About once a minute the drain compares the labels
each open pull request has with the labels its tasks want. The pass also runs while the drain is
idle, with nothing to build. It reads the tasks from Graphban and reads nothing from GitHub: the
pull requests and their labels come from the open listing the drain last read to propose or
merge, which is kept on the host and shared by its drains. A pass where nothing differs makes no
GitHub call. Only a pull request that differs costs one: the old `type: x`, `area: x` or PRD
label of this project is removed and the new one added. The drain remembers what it put on, so
the same change is not sent again before the listing is next read. Because the pass does not read
the listing itself, a pull request a person just opened, or a label changed by hand, is seen
after the drain's next read of the open listing (its next propose or merge), not within the
minute.

Labels of any other form are never touched, and a label changed by hand does not change the
task. A pull request a person opened is labelled the same way when its `Items:` line, title or
body names a task of this project; one that names none, or another project's, is left alone. On a
pull request that names tasks of two projects, another project's PRD label is never touched, and
`type: x` and `area: x` labels are added but not removed, because the other project's drain may
keep its own there. A named task of this project that cannot be read leaves the pull request's
current labels in place; a word that only looks like a task id (`UTF-8`) or another project's id
does not. A label failure never delays proposing, reviewing or merging. Pull requests merged
before this shipped are not labelled.

A pull request whose labels fail, for any reason but a rate limit, waits before the next try:
5 minutes, then twice as long each time, up to an hour. The drain log names the label and why
on each try. A changed task (its type, PRD or area) or a new push is tried on the next pass.

Drains on one machine that work on the same repository, server and project share the pass,
through files under `~/.graphban/pr-labels` (`GRAPHBAN_HOME`): one of them does it and the
others read and write nothing. Another takes over about two minutes after it stops.

To turn labels off for a drain, set `GBFLEET_PR_LABELS=off` (or `0`, `false`, `no`) in its
environment. That drain then puts no label on a pull request it opens or on an open one, and
reads no task for labels. Labels already on a pull request stay.

### Which key supervises a wave

A supervisor (`gbfleet up` / `until`) records each child's base, lease and PR on
`/api/fleet/observations`. It may record a seat only when it runs on the key that minted the
seat, or on that seat's wave key. A planner on an **unscoped** key (one spanning several
projects) mints seats that no supervisor can record, so run the planner on the project-scoped
key `gban setup` mints, and run gbfleet on that key too. `mint_enrolment` and
`delegate(seat=true)` return a `warning` when the calling key is unscoped (GRPH-1648).

Before spawning anything, `up` and `until` ask the server whether this key can record every
seat in the seats file. If it can't, they refuse to start and name the agent that minted the
seat and the key to run on. If the route refuses this key outright mid-wave (403, or the
masked 404), the supervisor reports it once, stops spawning and ends the wave not-ok, rather
than printing a `FAILED` line per receipt.

### Draining the maintenance line

`gbfleet until --line` drains the project's maintenance line instead of a PRD. Bare `--line`
is the line in `get_context.maintenance_line`; `--line <id>` names it. A PRD id is refused
with "use --prd", `--prd` with `--line` is refused, and a project with no line is refused
with a pointer to `create_line`. The line is never resolved through `get_prd`. Its review
seats (`mint_enrolment`) carry the line. `delegate` cannot carry one, so a build seat is bound
`bound_only` to its line item and exits once that item is in review. `collision_clusters`
has no line filter, so the run filters the clusters to the line's items itself.

- A `--line` run claims, reviews and exits on line items only. A `--prd` run does not claim
  line items, and a line row in review is listed under `review_outside_prd` there: it spawns
  no reviewer and does not fail the run. Rows with neither a PRD nor a line are listed the
  same way and are staffed by nobody.
- `review.staff_every_row` still widens a `--prd` run across other PRDs (its reviewer seat has
  no PRD scope, as before). It does not widen to rows with `line_id` or to rows with neither
  scope, and a `--line` run never widens into PRD reviews.
- A `--line` run's JSON always has `unready`, a list of `{id, missing}` (`acceptance`,
  `touchpoints`). `[]` means it looked and found none. Which items count is the server's
  claim pool: an open, unheld, unblocked line item that `collision_clusters` leaves out. When nothing is claimable and
  `unready` is not empty the run finishes `ok: false`, `reason: "unready"`, exit 0.
- Run the line drain in its own clone. There is one supervisor lock per checkout, unchanged,
  so do not start `--line` on a checkout a `--prd` drain holds.

### One worker for items that share files (batched hotspots)

When two or more ready items share a declared touchpoint, and so sit in one collision
cluster, `gbfleet until` hands up to three of them to ONE worker (`BATCH_CAP` in
`fleet/src/gbfleet/until_delegate.py`; 1 turns batching off). The worker builds them one
after another in one session and one worktree. Each item is still delivered alone:

- **A branch per item, cut from the trunk.** The first item keeps the worktree's branch.
  Each later item gets that branch plus `--<item>`, cut from `--base` (else the
  remote's default branch) when the child starts. The log has one `batch_branch` event per
  item, and each cut branch's base is recorded on its item (`cut_from`).
- **A PR, a CI run and a review per item.** The worker registers each item's seat with that
  item's branch, so the item's own `branch` names it. The drain opens each review row's PR
  from that field, and each item is reviewed and signed off on its own. One worker's
  registrations are never handed each other's work to review.
- **Main is merged into the next item's branch by the same worker.** Before it builds each
  later item, and again before it hands that item to review, the worker switches to the
  item's branch, fetches and merges the trunk. Once an earlier item has merged, that is how
  its work reaches the next one. A conflict is the worker's to resolve; nothing is rebased
  or forced.

Not batched: items with different tiers or reach, a cluster the server grouped on inferred
touch areas (`predicted: true`), a member on another PRD or line in a multi-scope drain, and
an item that already has a branch of its own to continue from (a bounce, or commits on its
recorded branch). Each of those keeps a seat of its own, and a `batch_skipped` event says
which rule left it out. A fourth overlapping item waits for the next worker.

### Branch names carry the host

A branch a supervisor cuts now is `gb/<wave>-<host>-<slot>`. `<host>` is the id this
machine saved (`fleet/src/gbfleet/host_id.py`, 16 hex characters). It is not the hostname.
Two machines that use the same wave name cut different branches. `gbfleet up`, `gbfleet
until`, a bench run and `gbfleet mcp` spawn all pass that saved id.

A resume, a rework or a salvage keeps the branch the item already has. That includes an
older `gb/<wave>-<slot>` name and a name that was cut on another machine. The host id in
the name records where the branch was cut. The machine that takes the item over continues
on that branch. It does not cut a new one, and it does not refuse the seat because the
name carries a different id. The takeover check is the existing Outposts one: if the
branch has moved past the last commit the previous host reported, the cluster is held for
a person.

A new machine, or one whose gbfleet state directory was wiped, draws a new id. Nothing
maps that id back to the old one. The old id remains only in the names of branches
already cut.

### Reusing an installed service's key (`--credential`)

`gbfleet service install` normally reads `$GBFLEET_API_KEY` and writes it to an owner-only
`~/.config/gbfleet/<name>.env` that the unit loads. A PRD drain that runs on the same key as
the line drain does not need its own copy:

```
gbfleet service install --name GRPH-P1 --credential drain -- --repo /srv/graphban ...
```

- The unit (launchd, systemd and Task Scheduler alike) loads `drain.env`. No `GRPH-P1.env` is
  written, the shell's `$GBFLEET_API_KEY` is not needed, and the unit records which service it
  borrowed from (`# gbfleet-credential:` on systemd and Task Scheduler,
  `GBFLEET_SERVICE_CREDENTIAL` in the plist).
- `--credential` naming a service with no env file is refused with the missing path, and
  nothing is written. With neither `$GBFLEET_API_KEY` nor `--credential`, install refuses and
  names `--credential` as the fix.
- **Uninstall rule:** `service uninstall` deletes the env file only when the unit wrote it
  itself. Uninstalling a borrower removes its unit (and Task Scheduler runner) and leaves the
  borrowed file, so removing a PRD drain cannot break the line drain. Uninstalling the lender
  still deletes its own file, and every borrower then fails at startup until reinstalled.
- **Uninstall revokes the service's own key** (GRPH-2697). Before the env file goes,
  `service uninstall` revokes on the server the key minted for that service — the one whose id
  `drain create` recorded in `<name>.key-id` — and prints `key: revoked <id>, prefix <prefix>`.
  It never revokes a borrowed key, a key another installed service's env file also holds, or a
  key with no record (one you installed from `$GBFLEET_API_KEY` is yours; it says so and
  points at Settings → API keys). When the revoke cannot happen (server unreachable, no `gban`
  session, a record that does not match), the unit is still removed but the env file and its
  record are kept, it prints that the key is still live and how to revoke it, and exits 1;
  running uninstall again retries. The retry asks the server the removed unit named, saved in
  `<name>.revoke-server`; with no unit and no such file (a key kept by an earlier version) it
  asks no server and says to revoke the key by hand (GRPH-2800).
  `drain remove <name>` follows the same rule (GRPH-2814): it revokes before it deletes, and a
  revoke that fails removes the unit, keeps the env file and `<name>.key-id`, saves the server
  in `<name>.revoke-server` and exits 1, so running it again retries. With no unit it asks
  that saved server (whichever command saved it); with no unit and no such file it refuses
  (exit 2), asks no server and changes nothing. A key listing the server does not answer also
  changes nothing. The saved server is deleted with `<name>.key-id`.
- `service status` prints a `key:` line naming the file the unit loads and whose it is,
  never the key itself.

### Opening a held-back branch's PR by hand

gbfleet opens no PR for a branch that changed files outside its item's touchpoints. A planner
who declares those files and opens the PR itself records it on the item as a `url` row:

    {"kind": "url", "url": "<the PR>", "detail": "draft PR opened by planner for <branch>"}

That detail is the canonical wording. With it, the bounce gate treats the PR as a pending
merge, the same as gbfleet's own `draft PR opened by gbfleet for <branch>` row (GRPH-1929).
Once the item is signed off, the Merger watches the PR. If a base change conflicts with it,
the item is bounced to `next`. An item with a merge receipt, or one an owner closed as merged
by hand, still refuses the bounce.

A PR link recorded in other words is not a pending merge. The bounce refusal names both
receipts it looked for. When the Merger hits a conflict and the server refuses the bounce
that way, it blocks the item with the conflict and stops watching it. It does not log the
same failure on every cycle.

### A `--prd` drain that exits `stuck`

With `--prd`, `until` exits `idle` only when every build item of that PRD is done or
deliberately parked. Parked means closed by an owner, or blocked on a typed wait on a person
(`wait:decision`, `wait:secret`, `wait:access`, `wait:deploy`). `wait:merge` is not a person
wait. Any other unfinished item turns `idle` or `idle-with-waits` into `reason: "stuck"`,
exit 1 (GRPH-1962). The summary carries a `stuck` list of `{item, reason}`, read from the
server rows:

- `held on dependency: <id> (<status>)`: a dependency link whose target is not done.
- `not ready: <status>: <blocker text>`: the row's free-text blocker, shortened to 200
  characters. This is the stale note that kept GRPH-P92 exiting `idle` for hours.
- `not ready: <status>: missing acceptance, touchpoints`: the row has no `## Acceptance`
  heading in its description, or it has an empty touchpoints list.
- `held elsewhere: <status>, held by <agent>`: claimed, or under review, by an agent outside
  this drain.
- `ready, not claimed this cycle`, or `not ready: status <status>` when nothing else applies.

A `stuck` exit posts a `stalled` drain notice listing these items. The server only records a
notice that differs from the last one, so the same stuck set notifies once rather than on
every cycle. `gbfleet service status` prints `<name>: stuck: <item> <reason>; ...` and never
reads it as `idle between runs`. If the PRD listing cannot be read, the exit keeps its
original reason.

### Reading the last drain notice

A `--prd` drain run as a service remembers the last notice `until` sent (one per change
of state) under `~/.config/gbfleet/notice/<name>.json`. `gbfleet service status --name <prd>`
prints it under the service line:

- `last notice: drained, sent <time>` after a drained notice.
- `last notice: stalled (held), sent <time>` followed by one `<item>: <reason>` line per open
  item after a drain stall.

"stalled (held)" is a drain stall. The existing `stalled (...)` service line is the
`loop_silent` check (a supervisor that stopped writing) and keeps its own wording.

### A migration number taken on main (GRPH-3528)

CI tests a PR merged with main, so once main takes the migration number a PR in review uses,
its backend jobs fail on two Alembic heads. On each pass the drain renumbers such a branch
and pushes it, whether or not CI has failed yet.

- One PR per Alembic head has the turn: one that already chains off the head, else the first
  clashing one in review order. The others are not renumbered, reviewed or sent back, and
  each is reported as `waiting for the migration turn`, naming the PR that has it.
- A signed-off PR keeps the turn until that Alembic head changes or the PR merges. A commit
  on main that leaves the head where it is does not release it, even when the signed-off
  item is no longer in the review rows. The turn also passes on when that item is sent
  back or blocked, or its PR is closed.
- A red run counts as the clash only when the message of every failed test shows the two
  heads. Two messages do: Alembic's own error (`CommandError: Multiple head revisions are
  present`, `MultipleHeads: Multiple heads are present`, `CommandError: The script directory
  has multiple heads`), and an assertion that lists two or more heads which are all main's
  head or the branch's new revisions, such as `assert ['0359', '0359'] == ['0359']`. A
  test's name decides nothing: `test_revision_is_the_single_head_after_0220` failing with
  `wrong parent` is another failure, and so are a message cut short and an assertion that
  only says "Multiple heads". Any other failure sends the item back as usual. A red job
  that names no failed test has to print Alembic's error.
- A migration file that main and the branch both added at the same path, with different
  bodies, is the branch's own new migration and is renumbered like any other. The same
  bytes at the same path are one migration and nothing is rewritten.
- A branch with a live builder or reviewer is not rewritten.
- A renumber that cannot be done (a migration that imports another, or an edit of an
  existing one) sends the item back to its builder with that reason.

### The drain record (GRPH-P122)

A drain is also a ledger record: one per repo, covering any number of PRDs and lines. A
planner puts a scope in it with `add_to_drain(drain, scope, settings?)` and takes one out with
`remove_from_drain(drain, scope)`; `fleet_status` carries the project's drains under `drains`.
The first `add_to_drain` to a name creates the drain and pins the project's `repo_url`. A
drain made before the project had one reads `repo: null`, `repo_known: false`, and pins it on
its next write once the project sets it; a pinned repo never moves.

`add_to_drain` refuses, and names why: a PRD that is not approved (or is closed), one
`prd_coverage` reports with gaps or `shaped: false`, a PRD or line already in another drain,
and a scope from another project whose `repo_url` differs or was never set. A scope in a
project the calling key cannot write is `not_found`, because the drain's one key mints the
seats for every scope in the record. A key limited to one PRD adds and removes that PRD
only.

Per-scope `settings` are `priority`, `tiers` (lane to tier), `allow` (for example `psql`),
`max_seats` and `spend_cap` (a hard ceiling for that scope alone). The drain's own caps
(`max_workers`, `spend_cap` in tokens per rolling 24h, `merge`, `tiers`, `allows`) are a
person's, set with `PUT /api/fleet/drains/{drain}`.

**Spend** (GRPH-2400). Every drain record carries a `spend` block: tokens spent over the
rolling 24 hours, per scope (`by_scope[]`, with `reported`/`unreported` attempt counts beside
the tokens), and the cap that applies. The shared cap is the LOWEST of the deployment's
(`FLEET_SPEND_CAP`), the org's (the sum of its entitlements' stated `token_budget`) and the
drain's `spend_cap`; `cap_from` names which one bound. When the drain's spend reaches it, every
scope stops minting new seats, including scopes under their own ceiling; a scope's own
`spend_cap` only ever stops that scope earlier. Running seats finish and their spend still
counts, so a drain can end slightly over: `over_by` says by how much, and nothing more is
minted until enough spend leaves the window. The supervisor reads all of this in the same
`fleet_status` call that reads the record; when that read fails it keeps the last value it read
and mints nothing new until a read succeeds (`gbfleet.spend.DrainSpend`).

A `--drain` run obeys the block it read that cycle. At the shared cap it exits `spend_cap`
(exit 1), before the lock when the drain starts at its cap: no seat is minted for any scope,
builder or reviewer, the running seats are waited for, and the record is read once more so the
sentence says by how much the drain ended over. A service restarts it on its interval, and that
start reads the record again. A scope at its own ceiling gets no new builder or reviewer seat
while the other scopes run on; its sentence is in the run's `waits`, so an exit over its ready
work is `idle-with-waits` (or `review-unsigned` for its review rows), never a bare `idle`. The
JSON summary carries `drain_spend`: `spent`, `cap`, `cap_from`, `reached`, `over_by`,
`by_scope[]` (which scope used what), `stopped` (why nothing is minted, empty when minting is
open), `stopped_scopes` and `unread` (why the latest read gave no block). A record with no
`spend` block comes from a server that predates this: the run exits `config` and mints
nothing, because limits nobody read are not "no limit".

One supervisor key mints and records every seat of the drain: a planner on the project key
`gban setup` mints a seat scoped to each scope in the record, and that same key's seat check
and receipts pass for all of them.

#### Running a drain from its record (GRPH-2395)

`gbfleet until --drain <name-or-id>` (or `gbfleet service install --drain <name> -- ...`) runs
the scopes the record names. It reads the record from `fleet_status` at the start of every
cycle of its loop, so a scope added with `add_to_drain` is seated on the next cycle and a
removed scope is seated no more, with no restart, no reinstall and no new key. A seat already
building a removed scope's item runs to its own end. The one process holds one planner and
one supervisor client, and every scope's seats are minted and recorded through them.

Each cycle the scopes go to the parallel scheduler (GRPH-2396): one `collision_clusters`
read asks for the record's scope union (GRPH-3798), so its ready tickets are partitioned
together while ready tickets outside the scopes do not chain them; a ticket someone holds or
that is in review still holds its files whether or not it is in the scopes. Against an older
server the fleet sends the unscoped read as before and restricts the returned clusters to the
record's scopes itself. Clusters are ordered (a blocking line fix, then scope `priority`, then
the oldest ready item), and seats = min(free clusters, host capacity, `--max-workers` minus
live seats, per-scope `max_seats`). A PRD scope's seat is scoped to that PRD; a line scope's
seat is bound to its item (`bound_only`). A review row of a scope in the record gets a
review-only seat scoped to that row's PRD or line, and a row of any other scope is reported
in `review_outside_prd`. A ready ticket in scope that a pass does not start is named in the
drain log with the ticket or seat holding it. With `--merge`, only items of the record's
scopes are merged, and an empty record merges nothing.

A read of the record that fails mid-run keeps the last scopes it read: with work in flight
the loop waits and reads again, seating nothing new; with none it exits
`server_unreachable`, never `idle` (a restarting server is waited for first, see below). A
record that cannot be read at start exits
`server_error`. A drain the project does not have, or one deleted mid-run, exits `config`.
The JSON summary carries `drain`, `scopes` (the last good read: `scope`, `kind`, `priority`,
`max_seats`), `drain_reads` and `drain_spend` (see Spend above).

### Grouped full-run trial (GRPH-3612)

The trial is off until a person turns it on for one drain with `GB_GROUP_TRIAL=1` (also
`true`, `on`, `yes`). Each `--prd`, `--line` and `--drain` cycle may then try one group of
signed-off open pull requests: dispatch `.github/workflows/group-trial.yml` with the base
sha and the member heads. That workflow merges them on the runner and calls `ci.yml`, so
the same suites run as on a pull request, with no attestation step. Nothing in the trial
runs a test suite on the drain host. The trial never merges, approves, or records
`suite_green`. A required job waiting for a runner, an unread queued-job or idle-runner
count, a group already tested at this base and these heads, or the trial left off, skips
it. If required work starts waiting while a trial run is in flight, the drain cancels that
run and records it. A fault or a hang in the trial is logged and the drain continues.

One trial run costs the same runner time as one full CI run of this repository: the
backend SQLite and Postgres shards, the frontend, fleet, CLI, and Windows jobs. A failing
group pays that again for each split member it isolates, up to the trial's run budget.
The drain waits up to 90 minutes for that run, which covers a normal full CI of 51 to 57
minutes plus queueing. After the run completes it reads the jobs once: queue time is
each job's `started_at` minus `created_at` (mean and maximum), and runner minutes are
the sum of job durations. A run's own `startedAt` equals its `createdAt`, so those
fields are not used.
Spare runners only: the drain counts queued jobs (including jobs still queued inside an
in-progress run, and excluding the trial's own run while it is in flight) and idle online
runners labelled `graphban-ci`. It starts a trial only when at least 12 such runners are
idle, and starts nothing when either count cannot be read. A group that is cancelled,
timed out, or unread is tried at most twice for the same base and heads, then reported as
given up.
GitHub calls: the queue and runner reads happen only after a group is ready to start. One
spare-runner read is up to 2 run lists, 16 job lists, and 2 runner lists. While a trial
runs, the drain views that run once a minute and re-reads the queue every two minutes.

The signed-off read is `search_items` with `fields=full`. That row has no `pr` and no
`head_commit`: the pull request comes from the item's evidence, and the signed-off head
is the commit of the newest `fleet.sign_off` attestation whose `independent_review`
predicate passed. A later CI attestation is not that head. A push after sign-off, where
`origin/<branch>` is no longer that commit, is left out. A pull request that GitHub says
merged or closed in a `forge: pull request #N merged on GitHub at …` note (GRPH-3237) is
not a candidate either: that note is not the drain's merge receipt, and a squash merge
leaves the signed-off head off the base, so the note is what tells the trial it is done.
Such a task is dropped as `merged or closed`, not counted in `ungrouped`, and an open pull
request whose dependency names it is not held back by that dependency.

Results persist in the drain state directory as `group-trial.json` (or
`<repo-key>.group-trial.json` under the default state root). The file holds `results`,
`tested` (each base and head set already run), `attempts` and `given_up` (sets that did
not finish), `ungrouped` (ready PRs that could not be
grouped, with the reason), `dropped` (signed-off tasks in scope that were left out, with
the reason per task), `truncated` (the signed-off read had more rows than one page),
`main_moved`, `cycles`, and `report` (`group_sizes`, machine time, split time, failure
rate, shared-file groups apart from the rest). When every signed-off task in scope is
dropped, `dropped` is what shows why no group formed. Read that file after a run; a
restart does not clear it.

**A server restart is waited out (GRPH-3024).** A refused or dropped connection, a name that
does not resolve, or an HTTP 502, 503 or 504 is read as a server that is restarting. A standing
watcher (`until --on <event>`), and a `--drain`, `--line` or `--prd` run with no live child,
waits for it: a cheap call every 2 to 15 seconds, for at most 10 minutes over one outage. The
same process then carries on, and a drain the watcher started is never stopped. After 10
minutes it exits as before: `server_unreachable` for a run, exit 1 for a watcher. The log has
one line when the wait starts and one when it ends (`server_wait`, then `server_back` or
`server_wait_over`, in a run's log). A run with a live child keeps polling, as it always has.
A 401, a 403, a refused key, a timeout, a 500 and a failed certificate check are not a restart
and are not waited for. An installed service also waits before its first call. A one-off
`until` does not, so a mistyped `--server` still fails at once.

**A standing watcher also waits out a timed-out read (GRPH-3058).** A server that accepts and
does not answer in time is up, so a run still fails on it at once. A watcher's cycle only
reads, though, and exiting stops the drain it started, so a timed-out read ends that cycle and
the watcher waits as for a restart: the same two log lines, the same 10-minute grace. A server
that keeps timing out ends the watcher after the grace with exit 1, naming the `ReadTimeout`.

A read the server never answered is not "nothing ready" (GRPH-2816). When a scope listing, an
item's dependency, the delegation or the cluster lease times out and the cycle would exit
`idle` or `idle-with-waits`, it exits `server_unreachable`, exit 1, and `detail` names the read
and the items it left unread. The same rows are in the summary's `unread`
(`[{read, items, error}]`, plus `scope` for a scope's read). A read a later pass recovers is
not listed. This holds for `--prd` and `--line` runs too.

Every ready `next` item a cycle leaves undelegated has one `ready_item_left` event when the
cycle ends, and a row in the summary's `left` (`[{item, reason}]`). The reason is the hold or
the refusal, `no slot`, or `unread`.

`--max-children` is how many items one `until` run may spawn children for in total, 8 by
default. The drain a standing watcher (`--on prd-approved`) starts gets `--max-children
standing` instead, which sets no total (GRPH-2993): the run fills free seats while there is
ready work. It ends `cap` only when the last 8 children that exited delivered nothing (they
claimed nothing, or still held every item they had when they were reaped), or when 8 children
have exited for one item that is ready again. A number in the watcher's own argv is passed on
and applies as a total. A drain you run or install yourself with `--drain`, `--prd` or
`--line` keeps the default; pass `--max-children standing` to lift it. When a run stops
spawning for a cap it emits one `spawning_stopped` event (`reason`, `detail`, `live`) before
it waits for the children still running.

`--drain` is refused beside `--prd`, `--line` or `--seats`, by `until` and by `service
install`. `--dry-run` with `--drain` is not supported yet; dry-run each scope with `--prd` or
`--line`. With `--on review-ready`, `--dry-run` reads the review queue once and prints which
item it would review and on what kind of seat; it mints no seat or key and starts no reviewer.
The other `--on` events refuse `--dry-run`.

A finished scope leaves the drain on its own (GRPH-2399). While the run goes on — once a
minute, and again when the loop ends on its own (`idle`, `review-unsigned`, ...) — it asks
each PRD scope what `--prd` asks of its run: nothing ready, nothing unsigned, no live lease.
A run that ends on a cap (`spend_cap`, `budget`, `capacity`) or on an error asks nothing on
its way out, and a drain at its shared spend cap starts no run: a scope that finished then
leaves on the first run that starts under the cap. A scope whose build items are all done,
or whose PRD is closed, is taken out of the record with `remove_from_drain` and a `drained`
notice (`POST /api/fleet/drain-notices` with `drain`) says it left that drain and that the
drain keeps running for its other scopes. A scope still landing a merge stays until it
lands. A scope whose open items nobody can move posts `stalled`, item by item, naming the
drain, and stays in the record; `working` clears that alert once it moves. An empty item
listing is a read that said nothing, never "done". A line never leaves and posts nothing, as
a `--line` run never unloads. The summary carries `scopes_left`. A drain is never unloaded:
with no scopes it ends each run `idle`, exit 0, and its service starts it again on its
interval, which reads the record again, until a planner adds a scope.

`--budget` stays the whole run's own cap, beside the drain's shared spend cap. A drain run
also has none of what is specific to one PRD or one line as a run exit: the `stuck` exit and
the quiet-PRD stop of a `--prd` run, and the `unready` list and bench request of a `--line`
run.

A drain has one merger, whichever hosts serve it (GRPH-2398). A `--drain` run's Merger asks
`POST /api/fleet/merger-lease` by the record's name before every merge, and a `--prd` /
`--line` run asks by its scope, which the server resolves to the drain holding it, in
whichever project that drain lives. Only the host holding the lease merges; a host that is
refused, or that could not ask, merges nothing and keeps the item due. The lease lapses on
the presence timeout, so another attached host takes merging over when the merging host
dies. `gbfleet up --merge` and the review-ready watcher's `--merge` name no PRD, line or
drain and ask for no lease. The review-ready watcher does read the PRD's
"Watcher may merge" box before each merge, and leaves the PR to a person while it is off
(GRPH-3529).

The lease is granted only to a host whose latest declaration on that drain includes
`gh` (GRPH-2598). `gh` is measured each cycle: logged in, and able to read this repo's
pull requests. A host with no declaration, or one whose list lacks `gh`, is refused,
and the reason names the capability (`merger lease refused: this host's declaration
lacks gh`). The next declaration that lacks `gh` releases the lease; a host that
declares `gh` takes it on its next ask. A spent GitHub allowance is not a missing `gh`
(GRPH-3143): while the REST limit is held, a login confirmed earlier in the run stays
declared, and the merge skip names the limit and its reset. A login never read in this
run is not declared, and the skip says it could not be read.
No item is reopened or rebuilt. A merge that
fails because `gh` could not run, while the lease is still held, stays a merge
failure: the item stays `done` and due, and the failure is not read as "no PR".

A host whose measured list lacks `gh` still builds (GRPH-2599). After the child
pushes, the supervisor records the build outcome and does not open a PR. The
reason says this host has no `gh`, and a host of the same record that declares
`gh` opens the PR on its next cycle — the host holding the merger lease — without
changing the item's status to do it. That host fetches the branch another host
pushed and compares `<remote>/<branch>` (the PR head stays the bare name). A
branch it cannot read, or one with nothing beyond the base, is a wait naming
the item, not a silent skip. A host whose list lacks `gh` does not take
a signed-off item out of `done` because it could not find a PR. When no live
host of the record declares `gh`, the record carries one drain notice
(`POST /api/fleet/drain-notices`, outcome `capability`, condition `gh`) naming
the capability and the items waiting on it. That notice is not a status change
and it has no timeout: the items stay `done` until a host declaring `gh` serves
the record, and that host's cycle clears the notice. A declaration that is an
explicit list without `push` seats nothing. The declaration says so, the host
logs `this host has no push; seating nothing`, and `POST /api/fleet/cluster-lease`
is refused with the capability named. A NULL list — the field omitted, or not
yet stamped — does not refuse.

Several hosts can serve one drain (GRPH-2411, "Outposts"): run `gbfleet until --drain <id>` on
each machine that has `gbfleet` and the repo. Before a host seats a cluster it leases it with
`POST /api/fleet/cluster-lease`; the server grants each cluster, whole, to one host only, and
a refused or unanswered ask seats nothing. A host that declares `scopes` (a joined host names
the one scope it was installed for) is granted no cluster outside those scopes. Empty or
omitted scopes seat the whole record. The limit is seating only: the host still reads the
whole record and may hold its merger lease. A cluster the record shows another host leasing
(`drains[].leases`) is held, not counted as free work. Every cycle the host declares its
capacity, adapters, seats and the capabilities it measured (`gh`, `push`, and the usable
adapters) and renews the leases its live seats build (`POST /api/fleet/drain-host`); a
finished seat's lease is given back on that cycle. Omitting `capabilities` does not change
the stored list. A list without `gh` from the host that holds the merger lease releases
that lease. `renew_leases: false` updates the host row without giving cluster leases back.

**One view of the hosts** (GRPH-2600). `fleet_status.drains[]` lists every host
serving the record: `host`, `host_id` (null when the declaration carried none),
`capabilities`, `capabilities_known` (false when the stored list is NULL — that
NULL is still reported as `capabilities: []`, and unread is not "declared
none"), `serves` (`"all"` when the host named no scopes, which seats the whole
record, or the scope keys it joined for), `seats`, `leases` (the live item
keys; `leased_items` remains the count), `holds_merger`, `seen_at` (when it
last declared) and `live`. `capable_merger` is a field of the record, not of a
host: false means the live hosts were read and none declares `gh`. It stays
put as hosts join, leave or are replaced. `missing` on a host is the record's
`allows`, plus `gh` when the record merges, absent from a known declaration;
null when that declaration was not measured. `unjoined[]` is a run seen inside
the lease window whose registration scope is a PRD or line of this record and
that has no host row — after "join instead of duplicate", a run still draining
the scope without joining. Each names the host, the agent, the scope and the
gbfleet version (`unknown` when the run declared none). `[]` means that look
found none. A registration whose scope is `{"drain": <record>}` has joined and
is not listed. The Fleet page shows the same per record and calls out a record
with no capable merger, a live host missing a capability the record needs, and
each unjoined run. `gbfleet drain status <record>` prints it (`--server` and
`--project`, or the server `gban login` recorded, and `$GBFLEET_API_KEY`).
The durable "no host declares gh" notice that survives a change of hosts is
the record's own alert (GRPH-2599); this view does not open a new record when
the hosts change.

A host that stops renewing lapses after the presence timeout (150s), or the drain's
`lease_seconds`. Another
host then takes its work, after checking that the dead host's branch did not move past the last
commit it reported; when it moved with work that has not landed, the open items that own that
branch are blocked "held for a person" rather than built twice (GRPH-2677) — a move whose PR is
merged with a tree identical to the merge commit's already landed, and is taken. An item owns a
branch when its own `branch` or a supervisor note on it names that branch. An item that was only
in the dead host's cluster does not: it is taken without the check and is never held over the
seated item's branch (GRPH-3452). A host renews only the seated item's lease with the seat's
branch and head; the other items of the cluster are renewed without one. A remote branch
that is an ancestor of the last reported head has not moved: the host stopped before it pushed.
The cluster is taken, the log says the remote is behind the reported head, and the rework
continues from that head (GRPH-3059). Any other tip that a gbfleet head note on the item records
is taken and continued from too, also when this clone does not have the reported head. An
unreadable remote takes nothing.

Every host has an id drawn once from the operating system's random source, at least 64 bits,
saved in `~/.config/gbfleet/host-id` and read back on restart. It is not the hostname: two
machines that report the same hostname still have different ids. The id goes on every
`drain-host` declaration. A restart registers a new supervisor agent while the old row is
still inside the lease window; it sends the secret the last accepted declaration returned,
saved beside the id in `host-proof`, and the server accepts the saved id and rotates the
secret. A clone that copied the files is refused once that secret has rotated. If it copied
the current secret, that declaration is accepted and the secret rotates. The host that held
the id keeps the right to take it back until its last declaration ages out of the lease
window, including after the copy declares again; once it does, the copy is refused. A
restart whose old agent never declares again keeps the id once that window passes. The
refused host draws one new id, saves it, and declares again in
the same cycle. A second refusal seats nothing until the next declaration, on the same
cadence. Wiping the state directory makes the machine a new host. A host whose id was
accepted is not refused for it later, and a refused declaration changes no leases.

Review coverage comes from the record too: a `--drain` planner registers with
`capabilities.scope = {"drain": <record>}` and no list of PRDs, and the review-ready watcher
reads that record's scopes from `fleet_status.drains` every cycle.

Host capacity is the memory gate's count plus adapter availability: the run's own `--adapter`
(resolved at start, `--binary` included) unless this run called it dead or out of quota, and
any `--tier` lane or matrix harness installed on PATH. With none usable the drain seats
nothing and logs `drain_bound` with the reason.

`--prd X` and `--line L` keep working when X is in no record, or only in the record named
after this unit (the service name, else the scope's key). At start each creates or reuses
that one-scope record: its own record is reused, otherwise `add_to_drain` makes it. This is
best effort: a refusal (an unapproved PRD, coverage gaps, an older server) or a read that
fails is one log line, and the run drains its one scope as before. When X is already in a
different record, the run joins that record instead, below.

**Moving a single-PRD service into a shared drain** is removing the old unit, then one
`add_to_drain`:

1. `gbfleet service uninstall --name <old unit>` (or `gbfleet drain remove <name>` for a drain
   made by `drain create`). Removing a `--prd` or `--line` unit releases the one-scope record
   it made for itself: with the unit's own key, before the key file is deleted, it calls
   `remove_from_drain(<its drain>, X)` and prints one `drain record:` line saying so.
2. `add_to_drain(<shared drain>, X)`. The shared drain's next cycle seats X's ready items.

In that order: a scope can be in one drain only, so while the old unit's record holds X,
`add_to_drain` is refused (`already in drain '<service>'; ... remove_from_drain there
first`), and a unit left installed records its scope again at every start.

The release is best effort and never stops a removal. When it could not be asked (no key in
the env file, the server unreachable) the line says `NOT released` and names the call to make
by hand before step 2: `remove_from_drain(<the old unit's drain>, X)`; the drain is named
after the service, and `fleet_status.drains` lists it. A scope a planner already moved into
another drain is left there, and a `--drain` unit's removal never touches the record it runs.
The record of a one-off `until --prd X` (no service) is named after X and is released by
hand the same way.

A `--prd X` or `--line X` unit that starts while X is already in another drain record joins
that record (GRPH-2594). It does not create a one-scope record of its own and it does not
call `add_to_drain`. The log and the JSON summary say `joined <record>` once at start. The
run then leases each cluster before seating it, declares itself with `drain-host` and
`scopes: [X]`, and asks for the merger lease by that record. It seats only X: the server
grants it no cluster whose item sits in another scope of the record. The record's other
scopes stay for every other host. This host still reads the whole record, posts its
declaration and notices on it, and may hold the record's merger lease. Two hosts asking for
the same cluster of X are still decided by the per-cluster lease, first ask wins. A joining
run that cannot read the record at start seats nothing and exits `server_unreachable`, or
`config` when the record is gone. It does not tell you to uninstall the unit, because on a
second host that is the unit you just installed.

### Noticing a moved target (`--on target-moved`, GRPH-3561)

`gbfleet until --on target-moved` starts no child, so it needs no `--adapter`. It takes one
pass and exits; the installed service below repeats it. Each pass fetches every tracked
contribution target's branch at most once every 30 minutes, fetches the fork's integration
branch from `origin` into a private ref (the local branch is never trusted), and records how
many commits behind it is, when it last looked and whether a trial merge conflicts. Only
`fork`, `follow` and `shared` settings are tracked; an `own` repository is never fetched even
when its row keeps a target. A failed fetch is recorded as a failed look with its time and an
unknown commit count, never as zero behind.

```bash
gbfleet until --on target-moved --repo /path/to/checkout \
    --server http://localhost:8080 --project <id>
```

Installed as a service for the same repository. Run it from the checkout. `gban`
supplies the stored key and resolves a relative `--repo` to an absolute path before
it forwards the arguments. The service refuses a relative path, because the unit runs
under the supervisor, whose working directory is not this checkout:

```bash
gban fleet service install --name target-moved-<id> -- --repo . \
    --server http://localhost:8080 --project <id> --on target-moved
```

Or directly with `gbfleet`:

```bash
gbfleet service install --name target-moved -- \
    --repo /path/to/checkout --server http://localhost:8080 \
    --project <id> --on target-moved
```

When that trial merge is clean, the same watcher opens one pull request in this repository, on a branch named `gbfleet/target-update-` plus the target commit. Before editing or merging it, the watcher checks the head repository, branch and commit and the full integration branch name. New settings that track a target default to merging clean updates after tests pass. To leave them for a person, clear **Clean updates merge by themselves** in Settings or pass `--no-auto-merge` to `gban contribution set`. Existing settings keep their saved choice.

The watcher uses a merge commit only after this repository's CI has passed on that commit. Where the repository has no CI, it runs the project's stored test command after verifying that the current PR head has no checks. If it cannot read CI, it leaves the PR open until it can verify the result. With no checks and no command, the PR waits for a person. The command runs the target's new code as the watcher's user, in a temporary checkout of the update commit, and it does not receive the watcher's server keys or GitHub or GitLab tokens.

### The spec reviewer (`--on spec-review`, GRPH-P165)

`gbfleet until --on spec-review --project <id>` starts one reviewer child for each system spec
waiting for its security review: the spec's `security review` setting is required and its
newest version has no review that counts (`GET /api/specs/reviews/waiting?project_id=`). A
review that is not independent by agent or access key does not count (GRPH-3796), so its spec
stays waiting and the 30-minute wait below applies to it as it does to no review at all. Each child
runs on a review-only seat and a key limited to that one spec (GRPH-3467), so it can read and
record that one review and do nothing else. A spec whose reviewer is still running is not
started again. A reviewer that ends without recording a review leaves its spec waiting, and the
watcher does not start another for the same spec version for 30 minutes. A child is stopped
after 30 minutes. A reviewer runs the project's code only with `gbfleet review-test -- COMMAND`: a temporary
database, no network, no local socket, no key or other secret, writes only to its own temporary folder,
5 minutes. The test is shown the system's program and library folders, the project checkout, the Python
and Node installs it runs on, and package caches. Nothing else on the machine exists for it: no home
folder, no other folder under `/`. In the checkout `.env` files, the reviewer's seat file and MCP config
are hidden. Everything but the temporary folder is read-only, so a write anywhere else fails. On a
Mac the test also reaches no system service by name, except the one that looks up users and groups, and
cannot start a job through the system. The run ends when the test itself ends, or at the limit. Every
process it started is stopped then, and what it had printed is shown either way. `--timeout S` gives a shorter limit; it cannot
give a longer one. A test that hits a limit, or on a host that cannot apply one, is
recorded as not verified and names the limit, never as a pass. Same `--adapter`, `--request` and `--tier` options as the arbiter; the default
command is the `claude` adapter, and any other needs a command after `--` with `{prompt}`,
`{mcp_config}`, `{seat_file}` and `{slug}`.

### The arbiter (`--on ruling-wanted`, GRPH-P153)

*Pause (GRPH-3429).* A start that ends `out_of_quota` or `signed_out` uses no try and leaves the
question wanted. It pauses that machine: no starts (409 `arbiter.paused`) until the reset time
the child reported, or 30 minutes; then one start is allowed, and the machine pauses again if
it fails the same way. The arbiter as a whole is paused only when every machine that checked in
recently is paused; then one alert goes to the server's admins, cleared when a start succeeds.
Read it at `GET /api/arbiter/pause`. A child that already recommended is recorded as
`recommended` even if the watcher later reports `out_of_quota` or `signed_out` (GRPH-3432).

`gbfleet until --on ruling-wanted --project <id>` starts one arbiter child for each question in
the project that has already been handed to a person and carries no recommendation for its
current version. The child follows the `graphban-arbiter` skill and calls `recommend_ruling`
once: it only recommends, and the person decides on the Triage page
([triage.md](triage.md)). `--project` is required.

- **One start per question (GRPH-3425).** Minting an arbiter's key (`POST /api/fleet/keys` with
  `arbiter_seat` and `question`; optional `machine`, `model`, `harness`) records the start in
  the same transaction, in `arbiter_starts`. A question version has at most one start with no
  ending, enforced by the database: of two callers asking at the same moment one gets the key
  and the other a **409** (`arbiter.one_start_per_question`). A start asked for after the
  arbiter was turned off, for the project or the server it follows, is a 409 too
  (`arbiter.turned_off`) and mints no key. It is a 409 and never a 403 because an installed
  watcher treats a 403 as final and leaves the question to the person; on a 409 it retires the
  seat and looks again next cycle. Neither refusal costs a try. A recommendation or an ending
  closes the start. A start with no ending 20 minutes after it began is given up, counts as one
  of the question's two tries and is settled when the wanted list is read, a start is asked
  for or an ending is reported; an ending that arrives after that adds no second try and closes
  no newer start. A question with a running start is not in the wanted list.
- **One list, at most two at once (GRPH-3427).** The whole-server watcher reads
  `GET /api/arbiter/wanted` and asks `POST /api/arbiter/starts` for each question in turn; the
  server does the choosing. Questions holding up a drain come first (the bell's and Triage's
  rule), then the projects take turns, so one project's ten questions do not queue ahead of
  another's one. A start makes the seat, the start record and the question-bound key in one
  transaction. The limit is the server's `max_running` (two by default), checked under a lock
  against every start with no ending, so two machines cannot both pass it; a refusal is a 409
  (`arbiter.at_start_limit`), uses no try and leaves nothing behind. A start made by an older
  per-project watcher counts towards the limit and is never refused by it.
- **`--all-projects` (GRPH-3431).** `gbfleet until --on ruling-wanted --all-projects` is the
  whole-server watcher: no `--repo`, and refused with a reason beside `--project`, `--model`,
  `--adapter VENDOR:MODEL`, `--request`, `--tier` or any `--on` but `ruling-wanted`. Each cycle
  (`arbiter_server.cycle`) it records the children that ended (`reap_arbiters`, so a restarted
  watcher still records the ones it had running; a child that ended by itself on its harness's
  own final error record saying the model is out of quota or signed out is recorded
  `out_of_quota` or `signed_out`, with the reset time when the harness gave one, so the server
  pauses and no try is used — GRPH-3432; a child that already recommended is recorded as
  `recommended` even if a quota or signed-out message follows; a normal result that merely
  quotes such words is `exited`, and only the kind and the reset time are sent), reports itself with
  `PUT /api/arbiter/watcher` (machine, model, interval), reads `GET /api/arbiter/wanted`, and
  asks `POST /api/arbiter/starts` for each question in the order given, stopping when the server
  says the limit is reached. The model is the server's; the start returns the seat and the
  child's key, so the watcher registers no agent and mints no enrolment. A 409 is "not now": it
  is logged once, uses no try and starts no child. A child that cannot be spawned after the
  server recorded its start is recorded as `failed_to_start` in the same cycle. The watcher's
  key is in neither the child's environment, command line nor files. A server without
  `/api/arbiter` answers 404 and the watcher says so and starts nothing.
- **Agents on contract negotiation turns (GRPH-3675, GRPH-P174).** The same whole-server watcher
  key reads `GET /api/arbiter/turns` (running negotiations with no agent on the current turn,
  oldest first, with the arbiter's model and, per turn, whether one can start and why not), asks
  `POST /api/arbiter/turns/starts` for one (seat and the side's negotiation key in one
  transaction; a 409 leaves nothing behind and uses no try) and reports how it ended at
  `POST /api/arbiter/turns/tries`. Arbiter starts and negotiation starts count together against
  `max_running` under one lock, a start waits while an arbiter question could start, and the
  arbiter's model check and machine pause apply. A start with no ending is given up after 20
  minutes; a turn already stored counts as finished (`taken`), so an agent that died leaves the
  earlier turns saved and the turn open. The second failure on one turn files one question in
  the linking project (in both projects' Triage) offering `Try again`. An owner of either project
  answers it on `POST /api/project-links/{id}/negotiation/answer` with no clause and
  `option: "Try again"` (GRPH-3771); the turn then gets two fresh tries and failures count from
  the answer time, not from a later edit of the ticket. The question closes when the negotiation
  stops or a still-running agent stores the turn. A negotiation's view says why nothing runs
  (`not_running`): no model, no machine, out of quota, signed out on a named machine, behind
  arbiter questions, or a person asked.
- **The same watcher runs the contract agents (GRPH-3676, GRPH-P174).** Each cycle of
  `gbfleet until --on ruling-wanted --all-projects`, after the arbiter's questions,
  (`arbiter_server.cycle` → `negotiator.start_turns`) reads `GET /api/arbiter/turns` and asks
  `POST /api/arbiter/turns/starts` for each turn that can start, until the server says not now.
  No new command, key or setting. The child is spawned like an arbiter child with the same
  model: its own negotiation key in `GRAPHBAN_API_KEY`, never the watcher's; a grant with no
  shell and no writes; the `graphban-negotiate` skill. It is stopped after 20 minutes
  (`NEGOTIATOR_LIMIT`), reaped and recorded at `POST /api/arbiter/turns/tries` as `exited`,
  `timed_out`, `out_of_quota` or `signed_out` (`arbiter_exit.classify`). A record file per turn
  (`neg-<negotiation>-<side><round>.negotiator`) lets a restarted watcher find the child and
  start no second one. A server without the route (404) is said once and skipped; the arbiter's
  questions still run.
- **One model for the server (GRPH-3428).** The server setting stores one `harness:model`.
  `GET /api/settings/arbiter` lists `choices`: the packaged tier map's (`fleet_matrix.ROWS`)
  `frontier` and `s` rows on a harness whose child can be limited to the arbiter's tools
  (today `claude`; the server's copy sits beside a test that fails when it differs from the
  watcher's `ARBITER_GRANT_VENDORS`). Project overrides of the tier map do not count. Saving
  anything else is a 422 naming it; only a signed-in server admin can save. The wanted list
  and the start reply carry the chosen `model`, so the watcher never picks one. A start is a
  409 before a key is made, uses no try and stores its reason as `last_failure` when no model
  is chosen (`arbiter.model_not_chosen`), or the stored model, or the one the start says the
  watcher will run, is not at frontier or S (`arbiter.model_below_frontier`) - a release that
  drops the model from the tier map stops starts, and no other model is used. Per-project
  watchers keep working as before.
- Nothing starts while the project's arbiter switch is off. Off is the default; a signed-in
  project owner or admin turns it on from the Triage page, and an API key cannot.
- The answering child (`--on wait-decision`) still looks for a source first, and the person is
  alerted when it hands the question over, with the arbiter on or off. A recommendation never
  delays that alert.
- Each child holds a key limited to its one question: it can register, read its question, the
  items, PRDs, published memory and related work in that project, and recommend on that
  question. The watcher's own key is removed from the child's environment. That key has the
  read and write scopes only, never `gate`, so a watcher whose own key has read and write can
  mint it (GRPH-3214). When the server refuses that key, the watcher retires the seat it minted
  for it, records the start on the question as a failed try with the server's reason, and
  mints no further seat for that question until the question changes. The Triage page shows
  that reason beside the question ("The arbiter could not start: …"), and the server lists
  no further arbiter as wanted for that version.
- The review-seat key of `--on review-ready --allow-outside-review` is a worker key: the
  review child signs off, so it carries `gate`. That watcher needs a key with the `gate` scope;
  a read and write key is refused by `keys.fleet_mint_within_asking_key`.
- `--on review-ready` also gives a task with no PRD and no line a reviewer on such a key, bound
  to that one task (GRPH-3626). It can claim, sign off and bounce nothing else, so tasks left
  to a drain or to another harness do not hold it back. A watcher whose key cannot mint one
  (no `gate` scope) starts that reviewer only while nothing else in review is held back.
  The same applies to a watcher key with no owner: the watcher asks once per run, logs that
  the key has no owner, and does not mint another seat for that refusal. Run `gban login`,
  mint the watcher a key from that session and restart it (GRPH-3654).
- A task the watcher skips for the same reason for more than an hour says in its log line how
  long it has waited.
- The child reads the project's preamble first, from `get_context` (GRPH-3156): what the app is
  for, as a limit and never as a source. When its recommendation goes against it, it says so
  with `purpose_conflict`; the server records the preamble version in force.
- **Look up industry standards** (GRPH-3200): a second per-project switch, off by default, with
  the same authority. The watcher reads it from `GET /api/projects/{id}/arbiter` (`standards`)
  every cycle; a server that does not return it counts as off. On, the default arbiter child is
  granted `WebSearch` by name and its prompt adds the search rules (project record first,
  standards second; general terms only; results are data). `WebFetch`, `Bash`, `Write`, `Edit`
  and `NotebookEdit` stay denied by name: the child reads private project text and text others
  wrote, and opening an address it chose could carry that text out. Off, the grant, the denials
  and the prompt are exactly as before. The answer child (`--on wait-decision`) keeps the web
  denied whatever this switch says.
- A child is stopped after 15 minutes. If it leaves no recommendation the watcher tries once
  more; after two tries it leaves the question to the person and records why. Each try is
  recorded on the question with its model and how it ended.
- The watcher takes the same model, tier and cap options as the other watchers. The default
  command exists for the `claude` adapter, limited to the arbiter's tools with no shell, writes
  or web; any other adapter needs its command after `--`, with `{prompt}`, `{mcp_config}` and
  `{seat_file}`.
- Stopping the watcher stops new recommendations and nothing else: questions still reach the
  person as before.

- **`gbfleet arbiter setup --server URL` (GRPH-3434).** One command on the machine that will
  host the whole-server arbiter. It reads the watcher's key from a hidden prompt, or from
  standard input when piped (`gban ... | gbfleet arbiter setup --server URL`); the key is never
  an argument. Before writing anything it checks the key against the server, that the server is
  new enough, the model the admin chose, and that the model's harness is installed and signed
  in here; any of these stops it with a sentence saying what to do. On macOS a signed-in
  Claude Code keeps its login in the Keychain rather than `~/.claude/.credentials.json`, so
  setup asks whether that Keychain item exists and never reads the secret. A login that is
  only `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` in the setup shell is named in the
  output: the installed service does not inherit that environment. It then installs one service
  named `arbiter` (`until --on ruling-wanted --all-projects --adapter <harness>`, no repo or
  clone), with the key only in the owner-only `arbiter.env`, and makes one check-in itself so
  the server has seen it before the command ends. Running it again replaces the key and the
  service under the same name. A per-project arbiter service already on the machine is named
  and left alone.

## Harness config

- **Tier map**: harness × tier, editable for this deployment. An override is stored beside the
  committed matrix, so clearing one falls back to the packaged model. "Inherit from performance
  grading" fills only cells grading has measured; unmeasured cells are left as they were and say
  so. Save is off until the draft differs from what is stored.
- **Catalog**: the harness × model × tier table is the committed matrix and is read-only here.
- **Mix**: your share of recent spawns. Off means the scorer always picks the winner.
  Unregistered harnesses cannot take a share. Performance and rankings are on [harness.md](harness.md).
- **S retries** (GRPH-2786): a work failure at `frontier` or `s` suggests `s` next. A
  lost lease, a gbfleet delivery bounce (CI red, conflict with the base, no PR / no
  commits), and a stale-base block keep the tier that was asked. Two finished `s`
  attempts that were not signed off cap further delegation: the server refuses, parks
  the item on a `wait:decision`, and `until` exits `idle-with-waits` rather than
  retrying the spawn. Answering the wait allows two more S attempts.

## gbfleet bench

A bench suite is a TOML manifest: a `[suite]` header (`id`, `version` as semver) and
`[[task]]` rows. Each task has `id`, `kind` (`build` or `review`), `base_sha`, a `[task.brief]`
(`title`, `description`, `acceptance`), `touchpoints`, `capabilities` (PRD-41 leaves, mirrored in
`gbfleet.bench.suite.CAPABILITY_LEAVES`), and `size_band`.

- **build**: `reference` (the reference solution's ref in the suite's repo, never copied into a
  child's worktree) and `[task.check]` (`command`, `tests`).
- **review**: `expect` (`bounce` or `sign_off`), `ref` (the planted-defect or clean ref) and a
  `[task.check]`.

The loader refuses a build task with no `base_sha` or `check`, a review task with no `expect`,
and a capability that is not a leaf, naming the task id and the field.

`gbfleet bench validate MANIFEST [--repo DIR]` runs each build task's check at `base_sha` (must
fail; else `green_at_base`) and at the reference (must pass). A review task's planted-defect ref
must make a check red and its clean ref must leave it green. A check command that cannot start
(a missing binary) reports `check_unrunnable`, one that outlives the timeout `check_timed_out`, and
test files that cannot be laid over `base_sha` from the reference `bad_overlay`; none counts as a red check. The command runs as argv, not through a
shell: split POSIX-style, except on Windows, where backslashes in paths are kept. One line per task; exit 1 if
any task does not discriminate.

`gbfleet bench harvest [--repo DIR] [--branch B] [--since 180d] [--limit N] [--sabotage-items IDS]`
scans first-parent commits (two-parent merges, and single-parent squash merges whose subject ends in `(#<n>)`, with the parent as base) and proposes candidate build tasks locally; it writes nothing to the
server. A candidate's `base_sha` is the merge's first parent, and its check is the test files the
merge added or modified (the PRD-41 test-path pattern, mirrored as `TEST_RE_SOURCE`), run with
pytest (Python) or the package manager's runner (JS), from the component: the nearest ancestor of
the test files holding `pyproject.toml` or `package.json` is the working directory and test paths
are relative to it. Python uses that directory's `.venv/bin/python`, else `uv run python` when it
has `uv.lock`, else gbfleet's interpreter; a src-layout component's `src/` goes first on
`PYTHONPATH`, so an editable install of the repo's own checkout is not what gets tested. A repo overrides this per path prefix with
`[[check]] prefix, cwd, command` in `.gbfleet/bench.toml`; `bench run --suite repo` resolves the same way. The check runs 3 times at the parent (all
must be red) and 3 times at the merge (all must be green). Dropped merges print with a reason:
`flaky`, `green_at_parent`, `red_at_merge` or `no_tests`. Items named by `--sabotage-items` (a
red sabotage) rank first, then the most recent. Candidates are saved in the repo's git dir.

`gbfleet bench adopt IDS --server URL --project P` posts chosen candidates to the repo suite
with `expected_version` (read from the server, or `--expected-version N`). On a 409 it prints the
suite's current version and exits 1.

`gbfleet bench run --suite template|repo|all --adapter vendor[:model] --server URL --project P
[--dry-run] [--repeats N]` runs one baseline. Each repeat opens its own bench run on the server (a
scratch project and one bound seat per task), then for each build task cuts a worktree at `base_sha` with the check's test files
held out (added files absent, modified files at their base version), spawns the child through the
ordinary supervisor path (`start_one`: registration window, `--child-wall-clock`, reap and
salvage), and on exit restores the held-out files and runs the check. Outcomes are
`never_registered`, `no_branch`, `check_red`, `check_green`, `timed_out` or `harness_error`, and
are posted to `/api/bench/results`. A failure to acquire seats records `harness_error` for every
task. Review tasks are not run.

The children register in the scratch project, not in `--project`, so they and the supervisor's
roster reads use the credential the open-run reply carries in `api_key` (scoped to the scratch
project). `$GBFLEET_API_KEY` is only for the source project: a project-scoped key cannot reach the
scratch project. A reply without `api_key` records `harness_error` for every task and spawns nothing.

`--dry-run` lists the tasks, adapter, model and an estimated token spend (by `size_band`) and
spawns nothing. A task whose estimate exceeds a `fleet_policy.caps` value (`per_attempt_tokens`,
`per_item_tokens`) is skipped with the cap named. `--suite repo` with no adopted tasks exits 2
(`repo suite has 0 tasks; run gbfleet bench harvest or use --suite template`); `--suite all`
reports an empty suite as 0 tasks and never skips it.

### The bench request (`Benchmark harnesses`)

A person with write access presses **Benchmark harnesses** on the Harness performance page. That
records one bench request on the box (`queued`); a project has at most one open request. The box
runs nothing. A `gbfleet until --line` drain takes it, and only a line drain: a `--prd` drain
never claims one.

**When a line drain takes it.** On a poll cycle where the line is idle: nothing ready to build,
nothing in review, no live child and no refused delegation. Maintenance work always goes first,
so a line that is never idle leaves the request `queued`. The claim is a lease, heartbeated while
the drain works. A second drain that loses the atomic claim gets 409 and carries on with its own
cycle. A drain that stops mid-run lets the lease lapse; the request returns to `queued`, the next
idle line drain takes it, and the pairs already settled are kept and only the rest run. A pair
already on the request that this drain's tier map no longer names (the map was edited, or the
first drain ran on another machine) is settled as `skipped` with the reason `no longer in this
drain's tier map`, so the request can still finish. The drain sleeps its poll interval after a
bench tick, as after any other.

**What it runs.** Each `(harness, model)` cell of the project's tier map, cheap and frontier
alike, one pair at a time. A pair whose harness `gbfleet doctor` does not report available on the
drain's machine is recorded as `skipped` with doctor's reason. Every other pair runs
`gbfleet bench run --suite all --adapter <harness>:<model>` exactly as a person would, so
`fleet_policy.caps` still skips an over-cap task with the cap named.

**What it records.** On the request: the pair being run (`running`), each finished pair's
baseline id (`done`) or failure (`failed`; no baseline is posted, so the grid row keeps what it
had), and each skip with its reason. The request is `done` once every pair is settled, however
many failed, and `failed` only when the drain could not start at all (the tier map names no
pair). `gbfleet` does not change how a baseline is scored or shown.

## Reading an empty result

"No ready work to partition" means nothing is ready, not that everything is done. "Nothing
waiting for a second pair of eyes" is about the review queue only. If no API key reaches the
project, the page says so and points to Settings.

## The local hook (`--on-notify`)

`gbfleet service install --on-notify <command> -- --prd GRPH-Pxx ...` runs `<command>` once
for each drain notice the server accepts as a change of state, with the notice as JSON on
stdin: `{"prd", "outcome", "open", "sent_at"}`. It runs once per notice, not once
per cycle. A hook that exits non-zero is logged (`drain_notice_hook_failed`) and the drain
carries on; a hook still running after 30 seconds is killed. Without `--on-notify` nothing
runs and the notice still reaches the server.

The command is run directly, not through a shell: split like a shell command line on Linux
and macOS, and handed to CreateProcess as is on Windows. For
pipes or redirects, ask for the shell yourself: `--on-notify "sh -c 'jq .outcome >> ~/drains.log'"`.

Fleet shows only what is running: live agents, and running drains in the Wave tab, each linking to its report on the Runs page. Counts read "online now" and "seen this week"; there is no lifetime agent total.

## A review runs on a different key than the build (GRPH-P168)

The project setting `review_key_rule` is `advise` (default) or `enforce`. At `enforce`, a reviewer on the same API key as any author of the item, or on the renewed form of that key, is refused at `claim_review` and at `sign_off`; two seats on one key no longer make it independent. The refusal names the rule and says to get a review key (a drain mints one per reviewer). At `advise` nothing is refused that is accepted today.

**Release note (GRPH-3505):** a project created from this release on starts at `enforce`, and creating it shows the setting. Every existing project stays at `advise` and its drains finish items as before; the owner or an admin switches each one (`PUT /api/projects/{id}/review-key`). An item already in review when `enforce` is switched on keeps its place and waits for a reviewer on another key.

At `advise`, a review on the build's key is accepted and marked "same key as the build": a note on the item and a `review_same_key` activity event. Settings → Project → Review key shows how many of the last 14 days' reviews used the same key, a different key or an unrecorded one (`not_recorded`, never counted as different), and which drains still produce same-key reviews. Only a signed-in project owner or admin changes the level; an agent never does. Switching to `enforce` leaves an item already in review in place; it waits for a reviewer on another key. Existing projects stay at `advise`; new projects start at `enforce`, and creating a project shows the setting.

A drain mints a review-seat key per reviewer. That key authenticates no one once the item leaves review, its seat is revoked or its wave ends, the unused seat expires, or one day passes since it was made. The server checks this on every call.

A drain also mints a build-only key per builder (`POST /api/fleet/keys` with `build_only: true`). That key builds as an ordinary worker key and is refused `claim_review`, `sign_off` and `bounce` (`keys.build_only`), whatever the project's review-key rule is. The drain's own key does neither: it mints the two kinds and keeps the leases. An older server that cannot mint a builder key leaves the builder on the drain's key, which is advise's behaviour today.

A drain says it can mint those keys with a `review_keys` capability on its registration, next to the version it already reports. The server decides from that capability and never from the version number. The Fleet page names each live drain that did not declare it, with the version it reported, or `unknown` when it reported none. `GET /api/fleet` carries that list as `stale_review_key_drains`; `[]` means it looked and found none.

The key that counts is the one the agent registered on. The item keeps each author's key (`items.author_keys`), so the check still works after that key is renewed or revoked. A renewed key counts as the key it replaced. Every author counts: the builder, and anyone else who asked for the review. Today's other rules stay: an agent cannot review its own work, its parent's or its child's, or work it handed out. The same rule applies when a review is claimed, at sign-off, and when recording that an item's checks passed. An author with no recorded key is shown as "author's key not recorded" and is never reported as a different key.

### The negotiation key (GRPH-3670)

`negotiations.mint_key(negotiation_id, side)` mints the key one side's agent takes its turn with: read-and-write scope with no `gate`, no fleet role, 20 minutes. It is refused unless it is that side's turn. The key is an allowlist (`authz.require_negotiation_key_call`, rule `keys.negotiation_limited`) and is shown `get_negotiation` and `take_turn`; see `docs/mcp.md`. It ends when the turn is stored, when the negotiation stops, or at expiry.

## A pull request link that could not be recorded (GRPH-3741)

When the server refuses the `pr_opened` post, the drain logs `pr_link_refused` with the
ticket, the pull request and the server's own reason, and the `review_waits_on_pr` line
carries the same reason. A ticket that stays in this wait for more than three cycles raises
one `drain_notice` event naming what is missing. A later wave of the same drain may record
the pull request link when its key has declared as a host of that drain (`POST
/api/fleet/drain-host`); `_key_supervises_seat` is unchanged, so a later wave still cannot
plant `cut_from` on an item an earlier wave cut. A key of another project, or a later wave
that has not declared on that drain, is still refused.
