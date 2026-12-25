# Running a fleet on another machine

A drain on a box that is not your laptop: a spare Linux server, an old desktop, anything with
memory and a network path to Graphban. This is a runbook for a person to read and run, not a
command — see [Why there is no `gban fleet remote`](#why-there-is-no-gban-fleet-remote) at the
bottom for why that is deliberate rather than unfinished.

## Why you would

The measured case (2026-09-10), a 24 GB laptop against a 30 GB Ubuntu box:

| | laptop | server |
| --- | --- | --- |
| memory available to spawn into | 6.6 GB | **22.8 GB** |
| children the gate will allow | 6 | **30** |
| cores | 10 | 16 |
| a harness that may stop the supervisor | yes | **no** |

The last row is the one that prompted this. A wave launched from a Claude Code background task
was stopped mid-run with *"the system is running low on memory"* — the harness's monitor
reacting to system-wide pressure by killing the process it happens to own, which was the
supervisor, which took its children with it. Nothing is watching a `systemd --user` unit on a
server.

**Not always the answer.** One or two children on a laptop with a browser closed is fine, costs
nothing to set up, and you can watch it. Move when you want a drain that runs while you are not
there, or when `gbfleet doctor` starts reporting a memory headroom you do not like.

## What cannot be scripted, and it is most of the work

Installing gbfleet on the box is one command. **Authenticating four vendor CLIs is not**, and
that is the whole reason this is a runbook:

- every vendor's login is an interactive browser or device flow, and each one is different;
- a headless Linux box has no Keychain, so `claude` cannot store a login the way it does on a
  Mac — it needs `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` in the service's environment,
  which `gbfleet doctor --adapter claude` will tell you;
- the children push branches, so the box needs git identity and push credentials of its own.

Budget an hour the first time, mostly waiting on logins.

## 0. What has to be true first

- Python **3.12 or newer** on the box (`gbfleet` refuses older; `graphban-fleet` declares it).
- `git`, and a **clone** of the repository — see [the lock](#the-lock-wants-its-own-clone).
- A network path from the box to the Graphban server. If the server is *on* this box, that is
  `http://localhost:8080`.
- A planner credential. **Not one from `gban keys mint`** — that mints a wave key with
  `FLEET_KEY_DAYS = 1`, and a drain whose credential dies overnight reports "set up" and stops
  being true. `gban setup` mints the non-expiring one; use that, or copy the key from a working
  `gbfleet until` you already run.

## 1. Install the supervisor

```bash
ssh box
curl -LsSf https://astral.sh/uv/install.sh | sh        # if uv is not there yet
uv tool install graphban-fleet
gbfleet --version
```

`uv tool install` gives it its own environment. Do **not** `pip install` it beside something
else: a fleet child is a subprocess of this program and inherits its environment, and sharing a
venv with the backend is how a thin install surface stops being thin.

## 2. Install and authenticate the vendors

Only the ones you will actually run. `docs/fleet-adapters.md` is the list, with the version
each adapter was verified against. For each:

```bash
gbfleet doctor --adapter claude --server http://localhost:8080 --project graphban
```

and fix what it names, in order. The checks worth knowing about here:

- **`kernel sandbox`** — if you run this from inside a sandboxed session, every vendor inherits
  the profile and dies before registering. On a plain ssh session this reads `none`.
- **`memory headroom`** — how many children fit right now. UNKNOWN means this host could not be
  asked, and the spawn gate does not bind on it.
- **adapter** — resolves the binary and checks its version against the matrix.

For `claude` specifically, on a box with no Keychain, put a token in the environment. It will
end up in the service's environment file in step 5, not in a shell profile.

## 3. Clone, and give the box a git identity

```bash
git clone git@github.com:you/yourrepo.git ~/drain
git -C ~/drain config user.name  "drain on box"
git -C ~/drain config user.email "drain@example.com"
git -C ~/drain push --dry-run    # prove the credentials before a child needs them
```

That last line is not ceremony. A child that finishes its work and cannot push leaves a salvage
branch nobody can review, and the failure surfaces at reap rather than at setup.

Doctor runs that dry-run too. "the remote rejected the key (permission denied)" means GitHub
refused the deploy key; "the remote is ahead of this clone (fetch first)" means authentication
worked and the clone is stale (`git pull --rebase`); "the remote accepted the key but it is
read-only" means the deploy key was added without write access (next section).

### A drain's deploy key must have write access

GitHub creates a deploy key read-only unless "Allow write access" is ticked when it is added
(repository Settings > Deploy keys). A read-only key clones and fetches, so the drain starts and
looks alive, but every child that needs a new branch fails to start: GitHub answers
`ERROR: Permission to you/yourrepo.git denied to deploy key`. Either tick "Allow write access"
on the key (delete and re-add it if it was created without), or push over https with the
host's `gh` login instead of the key:

```bash
gh auth login                       # as the service user
gh auth setup-git                   # git uses gh's token for https remotes
git -C ~/drain remote set-url --push origin https://github.com/you/yourrepo.git
git -C ~/drain push --dry-run origin HEAD:refs/heads/gbfleet/push-probe   # must succeed
```

The drain checks this itself. `until` dry-runs a push of a new branch when it starts on a host
that builds; if the remote refuses, it spawns no builder, logs one `push_denied` event naming
the cause (`read_only_deploy_key`, `no_credential` or `other`), raises a `stalled` drain notice
(`gbfleet service status` shows it), and keeps serving the review and merge work it can do.
`gbfleet service install` and `gbfleet drain create` run the same check before installing and
print `push check: ...`; a failure is printed again as a `WARNING`, and the install goes ahead.

GitHub now and then answers `denied to deploy key` for a key that does have write access, and the
next push over the same key goes through. So the preflight asks again before it reports a
read-only key: three asks in all, about 3 and 10 seconds apart. Only a key refused on every ask
is reported as `read_only_deploy_key`, and the `push_denied` detail says how many times the
remote was asked (`asked the remote 3 times`). A spawn's claim of a new branch name on origin is
asked again within the same bound when origin gives that answer. Other refusals are reported on
the first answer.

The check cannot see one refusal. GitHub refuses a branch that changes a file under
`.github/workflows/` when the token has no `workflow` scope, and it says so only on the real
push, never on a dry run. The drain then blocks that item with a `needs a person` blocker and
logs `push_refused_blocked`; the item is not sent back to its builder. Give the token the scope
(`gh auth refresh -s workflow` for a `gh` login, the token's settings page for a personal access
token, the Workflows write permission for a GitHub App) and move the item back to `review`, or
push the branch yourself.

One GitHub deploy key cannot be attached to two repositories. Two clones on one host with two
deploy keys need two SSH `Host` aliases in `~/.ssh/config` (each with `HostName github.com` and
its own `IdentityFile`, plus `IdentitiesOnly yes`), and each clone's remote uses its alias;
otherwise the first key is offered to both repositories.

### A deploy key pushes; it does not log `gh` in

A deploy key (or any ssh key) is a git credential only. The drain also opens and lists PRs
through `gh`, which talks to the GitHub API and needs its own credential: run `gh auth login`
as the service user, or put `GH_TOKEN` in the service's environment file from step 5. Check it
with `gh auth status`. Without it, `git push --dry-run` above passes and every finished child
still waits: `review_waits_on_pr` says this host's `gh` is not logged in, `branch_prune` skips
with the same sentence and deletes nothing, and the CI rollup reads `unknown`. Neither line
prints a token, and neither should anything you add to the log.

### The lock wants its own clone

The supervisor's repository lock is keyed on the git **common dir**, so it covers a whole clone
— every linked worktree included. While a drain runs, an interactive `gbfleet up` on that clone
is refused, and `git worktree add` does not get you a second one. Two drains want two clones.
`gbfleet service install` prints the path it will hold.

## 4. Prove one wave by hand before you supervise it

```bash
export GBFLEET_API_KEY=…                      # the non-expiring planner key
gbfleet until --repo ~/drain --server http://localhost:8080 \
    --project graphban --adapter claude --max-workers 2 --prd GRPH-P41
```

Read the terminal JSON: `spawned`, `spend`, `gated`, `headroom_bytes`, `reason`. Fix anything
that fails here **before** step 5 — debugging a vendor login through a service's log file is
strictly worse than debugging it in front of you.

## 5. Hand it to systemd

```bash
gbfleet service install --every 300 -- \
    --repo /home/you/drain --server http://localhost:8080 \
    --project graphban --adapter claude --max-workers 2
```

`--repo` must be absolute; a unit has no working directory worth inheriting. The API key is
read from `$GBFLEET_API_KEY` in **this** shell and written to an owner-only file the unit
references — never into the unit, which is world-readable.

Two things the install prints that are worth reading rather than scrolling past:

- **the PATH it captured.** A supervisor's job gets a minimal PATH and no vendor CLI is on it,
  so the unit carries the PATH of the shell you ran this from. Install from a login shell that
  can see your vendors, or the service starts, reports fine, and resolves no adapter.
- **`--every` is the polling interval**, because `until` exits when there is no ready work.
  Each cycle registers one planner agent — `register_agent` always creates a row and never
  reuses one by label — so seconds are the wrong unit here. 300 is the default for that reason.

### A standing PRD watcher starts only opted-in PRDs

The unit above drains whatever is ready. `gbfleet until --on prd-approved` is a different job:
a standing watcher that puts every approved, opted-in PRD with tasks on ONE drain record it
owns and starts a single `until --drain <record>` for them all (GRPH-2729). One supervisor,
one `--max-workers`, and one spend ceiling when a limit is stated, across the PRDs; colliding
items wait on the reservation item by item, so a stalled or long PRD does not hold a later one
back.

```bash
gbfleet service install --name grph-prd --every 300 -- \
    --repo /home/you/drain --server http://localhost:8080 \
    --project graphban --adapter claude --on prd-approved
```

- **`--cap TOKENS` is optional.** `install` and `until` both accept a standing watcher
  without it. With no limit stated anywhere — not on the install, not by the org, not by
  the deployment — the watcher has no spend cap. To set one on this install, add
  `--cap TOKENS` after `--`. When both `--cap` and the org's limit are set, the lower of
  it and the org's limit binds. At that limit the watcher starts nothing new, posts a
  notice naming which limit stopped it (the org or `--cap`), and lets running children
  finish.
- **A child that finishes with no token report is a warning, not a hold (GRPH-2713).** Its
  spend is unknown: the watcher counts it as 0 toward the cap, posts one notice naming the
  attempt and item ("spend unknown for one child … counted as 0 toward the cap"), and keeps
  starting work. The count of unknown-spend children is a log line in each pass, not a
  notice — it repeats every check, so it never fires the `--on-notify` hook. One silent child
  does not stop every PRD on the watcher. Pass `--strict-spend` (after `--`, next to
  `--cap` when you set one) to opt into the hold: every unreported attempt in the window
  then blocks new starts until a
  person clears them. The notice names how many there are and lists every attempt id (the first
  few, plus a count, when there are many). One call clears all of them:
  `gbfleet service clear-spend --name <unit> <attempt> [<attempt> ...]`.
  `gbfleet service clear-spend --name <unit> --list` prints the unreported attempts in the window
  and clears nothing (GRPH-2737). A stated limit still blocks at the lower of `--cap`
  and the org's limit either way.
- **Each cycle keeps the record in step with every PRD that is `approved`, has `watcher_opt_in` set, and
  has tasks filed**, and starts one shared drain for them when none is already running.
  A newly eligible PRD is added to the record and seated by the running child without a restart;
  a PRD a person turns off or that is no longer approved is taken off the record on the next
  cycle, its in-flight children left to finish. Every other PRD is skipped, one log line each,
  naming why:

  ```
  watcher: GRPH-P41 skipped: status is 'review', not approved
  watcher: GRPH-P57 skipped: not opted in to a standing watcher
  watcher: GRPH-P60 skipped: no tasks filed
  ```

  Approval does not opt a PRD in. A person sets it on the PRD, or the project's
  `watcher_opt_in_on_approval` sets it when the PRD is approved.
- **Merging stays each PRD owner's choice.** The shared drain is started with
  `--merge --follow-watcher-merge` and re-reads each PRD's `watcher_merge` every cycle.
  A PRD that opts in while the drain is already running is landed on the next cycle; one
  whose owner turns merge off is not. A PRD without merge opens PRs and stops. The
  installer's own `--merge` or `--prd-merge` does not freeze the choice.
- **A cycle that starts nothing exits 0.** That is not a drain of every approved PRD. A log of
  nothing but `skipped` lines, followed by exit 0, means the watcher found no PRD it was allowed
  to start. Read the reasons before reading the exit code.
- **The exit is the poll gap.** The watcher stays up only while a drain it started is running.
  Once none is, it returns, and systemd starts it again after `--every` seconds
  (`RestartSec`). During that wait the unit is not a live process: `status` reads
  `idle between runs, last exit 0`, and nothing is watching until the next start.

### Linger, or it dies when you log out

```bash
loginctl enable-linger "$USER"
```

A `systemd --user` unit belongs to your session manager, which is torn down when your last
session ends. Without linger a drain installed over ssh runs beautifully until you disconnect
and is then stopped, enabled, and not running — everything reads fine. `install` warns when
this is off and `status` prints it every time.

## 6. Check it, and know what healthy looks like

```bash
gbfleet service status
gbfleet doctor --repo ~/drain --server http://localhost:8080 --project graphban
tail -f ~/.config/gbfleet/logs/drain.err.log
```

**`NOT running` is usually correct.** A drain is stopped for most of every cycle, because
`until` exits when the backlog is empty. The last exit code is what separates the two:

```
drain: idle between runs, last exit 0 (systemd, …)                        ← healthy
drain: NOT running, last exit 3 (systemd, …)                              ← something is wrong
drain: installed but not loaded, so it will not restart (launchd, …)     ← will never start
```

A unit file with no job behind it is not a drain between cycles. `launchctl` has no such
label (a plist can sit in `~/Library/LaunchAgents` after the job was unloaded), and systemd
reports the unit not loaded or not enabled. KeepAlive and `Restart=` never fire. `status`
exits non-zero and names the fix: `gbfleet service install --name <name>` again. A job that
is loaded and has exited keeps the exit line above; only the missing job is this state.

`doctor` reads them the same way, and reports every drain installed on the box rather than the
one whose name it guessed.

The ledger is the other half: the Live page shows the children registering, claiming and
heartbeating. A drain that reports `idle between runs` forever while the backlog is not empty is
not idle — read `.err.log`, and look at whether the items are actually `next`.

### Verify the running fleet package

Start with the [verified wheel](release.md#verify-a-fleet-release). On each host,
include every service that can take over merging, even when several share one
installation. Record the previous working version and commit **before** changing it.
If the rollback target is unknown, establish it before proceeding.

As the service owner on Linux, list the units with
`systemctl --user list-unit-files 'gbfleet-*.service'`. Set `version`, `cut` and
`digest` from the package receipt (version, full commit and `propose.py` SHA-256).
For each active unit, substitute its service name below. This reads the first
two arguments of a standard uv launch and checks the interpreter against the
live process. Keep the virtual environment path when calling Python. Resolving
its symlink can select the system interpreter instead.

```bash
(
  set -euo pipefail
  : "${version:?set the package version}" "${cut:?set the commit}" "${digest:?set the module hash}"
  name=drain
  unit="gbfleet-$name.service"
  systemctl --user show "$unit" -p ActiveState -p MainPID -p ExecMainStartTimestamp
  pid=$(systemctl --user show "$unit" -p MainPID --value)
  test "$pid" -gt 0
  mapfile -d '' -n 2 -t cmd < "/proc/$pid/cmdline"
  [[ ${cmd[0]} = /*/bin/python* && ${cmd[1]} = /*/bin/gbfleet ]]
  [[ ${cmd[0]} -ef /proc/$pid/exe && ${cmd[1]} -ef "${cmd[0]%/*}/gbfleet" ]]
  printf '%s\n' "${cmd[@]}"
  event=$(grep -F '"event": "gbfleet_source"' "$HOME/.config/gbfleet/logs/$name.log" | tail -1)
  "${cmd[0]}" -IB - "$version" "$cut" "$digest" "$event" <<'PY'
import json, sys
from hashlib import sha256
from pathlib import Path
from gbfleet import __version__, propose, source_commit
version, cut, digest, event = sys.argv[1:]
stamp = source_commit.running()
path = Path(propose.__file__)
actual = sha256(path.read_bytes()).hexdigest()
startup = json.loads(event)["detail"]
print(__version__, stamp, path, actual, startup, sep="\n")
if not stamp.commit or stamp.local:
    sys.exit("Unknown package source")
if (__version__, stamp.commit, actual) != (version, cut, digest):
    sys.exit("Installed package differs from the selected release")
if startup != f"gbfleet {version} from source commit {cut[:12]}":
    sys.exit("Drain startup differs from the selected release")
PY
  test "$pid" = "$(systemctl --user show "$unit" -p MainPID --value)"
)
```

The Python probe reads **disk**. The `gbfleet_source` event comes from the
**running drain**. Logs append across starts and these lines have no timestamp.
For positive verification, watch the unit's stdout log with `tail -n 0 -F`
before the next start and match the fresh event to that start. Wait for an idle
unit's next run. A previous line alone cannot certify the current PID.

Record one row per host and service with observation time, PID/start, launcher,
previous pin, installed version and full commit, `propose.py` SHA-256, startup
version and commit, and cycle result. Compare with the approved package.

- **Verified** requires matching bytes and version, a clean source stamp
  (`local=False`), and a fresh startup commit prefix identifying that same cut.
- **Stale** includes an older process still running after a disk upgrade. For
  example, `fleet-v0.18.78rc17` at `21f0614383ec` predates the GRPH-3032 fix
  even on a fully updated API.
- **Unknown** includes a failed probe, changing PID, missing event, local changes
  or unrecorded source. Hold rollout on any mismatch or unknown result.

With operator approval, pin the [exact package](upgrading.md#roll-back-to-a-pinned-version)
on the canary with `uv tool install "graphban-fleet==$version"`. Wait for children
to finish on all affected services first. Let each service start afresh or use
`gbfleet service restart <name>` in the approved window. If verification or the
[canary cycle](releasing.md#roll-out-a-new-gbfleet-one-canary-host-first) fails,
stop expansion. Set `version`, `cut` and `digest` to the recorded previous release,
restore that pin the same way, repeat the startup and cycle checks, and record
the rollback. A return to a version missing the fix leaves that rollout pending.

### Check the machine in: `gbfleet doctor` does not

**`gbfleet doctor` does not check the machine in.** It reports the harness surface to the
server with the planner key, and Settings → Machines stays empty. The machine row is written
only by `gban doctor` and `gban setup`, which POST `/api/machines/report` as a logged-in
person. That route refuses the planner key: it is a different credential. To check the box in,
sign `gban` in as yourself and run either one:

```bash
gban login --pair            # prints a code; approve it in the browser where you are signed in
gban doctor                  # or: gban setup
```

The report lists each harness CLI it finds on PATH (`claude`, `grok`, `codex`, `gbagent`,
`qwen`). A box with none of them still checks in, with an empty harness list. Outposts is a
separate signal: a host appears there once a child calls `register_agent`
(see [`docs/outposts.md`](outposts.md)), and "No host has checked in" means nothing has
registered yet.

## 7. Rolling it back

```bash
gbfleet service uninstall        # stops it, removes the unit AND the key file
```

Uncommitted child work is not lost by this: worktrees and their salvage branches survive, and
the next supervisor on that clone adopts or salvages what it finds. What does *not* survive is
the credential file, deliberately — a live key left in `~/.config` after an uninstall is the
leftover nobody goes looking for.

## Why there is no `gban fleet remote`

`gban swamp` settled this shape already: *"Does not install Swamp; a remote install script is
for a person to read and run."* The reasons are stronger here.

A command that SSHes into a box and provisions it would do the easy fifth of the work — write a
unit, install a package — and leave you SSHing in anyway for the four interactive vendor logins
that are the actual job. A tool that gets you most of the way and does not say so is worse than
a document, because it implies the rest is handled.

It would also make `gban` a secrets-distribution tool. Writing a live key into a config file on
the machine you are sitting at is one thing; pushing one onto another host over a transport
`gban` does not own is a different thing, and D-k saying none of this is a security boundary is
not a reason to add the capability.

## See also

- [`fleet/README.md`](../fleet/README.md) — the supervisor's own guide: waves, the memory gate,
  spend, and `gbfleet service` in detail.
- [`docs/fleet-adapters.md`](fleet-adapters.md) — which vendor CLIs run, and at which versions.
- [`docs/delegation.md`](delegation.md) — handing ONE item to a child, which is the other shape
  and does not need any of this.
- [`docs/native-install.md`](native-install.md) — putting the Graphban **server** on the same
  box, under the same supervisor.

---

# Running a fleet on Windows

The Linux runbook is ssh, systemd, and linger. None of that exists here. This page
covers what an operator on Windows actually does to get from a fresh box to a running
`qwen-code` fleet worker — in the order the tools require, with the things that are
different from Linux called out rather than buried.

**What this is not.** Not a walkthrough anyone has run end-to-end and signed off. The
qwen-code adapter was measured on macOS (GRPH-731); the Windows host support was
verified separately (GRPH-576, `scripts/verify_hostos_windows.py`). The commands below
are what the binaries accept on Windows, not a transcript of a spawned wave on this
platform. If that changes, this page should say so.

---

## 1. Git clone and Python

```powershell
git clone <repo-url> <dir>
cd <dir>
```

A real clone with a `.git` directory, not a zip download. The supervisor reads the
repository root to find worktrees, seat files, and the `.gbagent.toml` config; a copy
without `.git` fails at `repo_root()` with `NotARepository`.

Python 3.12+ via `uv`:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Then close this PowerShell and open a new one so `uv` is on PATH. Verify:

```powershell
uv --version
python --version    # must be 3.12 or later
```

---

## 2. Install the CLIs

```powershell
uv tool install graphban-cli
uv tool install graphban-fleet
```

This gives you `gban`, `gbfleet`, and `gbagent`. **Open a new PowerShell first** — `uv tool
install` writes shims to a directory that is not in the current session's PATH until the
environment refreshes. Without a new window, `gban` is simply not found, and the symptom
looks like a failed install rather than a stale PATH.

Verify in the new PowerShell:

```powershell
gban --version
gbfleet --version
gbagent --version
```

---

## 3. Qwen Code

```powershell
irm https://qwen-code-assets.oss-cn-hangzhou.aliyuncs.com/installation/install-qwen-standalone.ps1 | iex
```

Then verify the adapter row passes:

```powershell
gbfleet doctor --server <url> --project <project> --adapter qwen-code
```

The `qwen-code` row must read **PASS**. If it reads FAIL, the binary is not on PATH or is
outside the supported version range (0.23 – 1.0). If it reads UNKNOWN, the check could not
run — the reason in the output says why.

On Windows, `chmod` succeeds and restricts nothing. The seat files holding credentials
are written with `icacls` instead (`hostos.restrict_to_owner`); `doctor` checks that the
filesystem can keep a file private and reports FAIL if it cannot.

---

## 4. Authenticate

```powershell
gban login
```

This **needs a TTY** — it opens a browser for the OAuth flow. Run it in Windows Terminal
or a regular PowerShell window, not inside a piped script or a scheduled task. It refuses
without a terminal, on purpose.

Then, from inside the repository:

```powershell
gban setup
```

This mints a project-scoped API key (does not expire), configures the MCP servers, and
verifies the connection. It sets `GBFLEET_API_KEY` in the environment for the current
session. For subsequent sessions, export it:

```powershell
$env:GBFLEET_API_KEY = "<key-from-setup>"
```

**`gban keys mint` is the wrong credential here.** It posts to `/api/fleet/keys` with
`FLEET_KEY_DAYS = 1` — the key expires in 24 hours. That is correct for a wave, and wrong
for a standing worker. `gban setup` mints an ordinary project-scoped key with no expiry,
which is what a persistent worker needs.

---

## 5. Prove it in the foreground

Before any supervision, run the drain in the foreground and watch it work:

```powershell
gbfleet until --repo . --server <url> --project <project> --adapter qwen-code
```

This processes ready items one cluster at a time, spawning a child per item, until there
is no more ready work and no live leases. Watch the first child register, build, and move
its item to review. If that works, the supervised path is the same command with
`--max-children` and (optionally) `--prd`.

---

## 6. The drain is foreground-only

There is no `gbfleet service install` on Windows. The supervisor has no systemd unit, no
launchd plist, and no Task Scheduler entry. Running it as a Session-0 service under
`sc.exe` would put it in a non-interactive session where `gban login`'s credential cannot
reach it and where vendor logins that need a desktop session break.

The supported way to keep the drain running is to leave it in a terminal. Windows
Terminal tabs, or a dedicated PowerShell window, are the current mechanism. The
supervisor's own process management — job objects, CTRL_BREAK graceful stop, process-tree
teardown — is implemented for Windows (GRPH-576) and works in a foreground session.

If an operator wants the drain to survive closing the terminal, the current answer is:
run it in a terminal that stays open. A Task Scheduler "run whether user is logged on or
not" task is technically possible but has not been walked, and the credential story for
that path (how does `gban login`'s session reach Session 0?) has not been solved.

---

## 7. What healthy looks like

A running `gbfleet until` prints progress as it works. Idle — no ready items, no live
leases, no unsigned reviews — is the normal end state, and the process exits on its own.

On the Graphban Live view:

- The agent row shows a `phase` (`building`, `verifying`, `review`, etc.) derived from
  the item it holds, not from the adapter.
- `idle, last exit 0` on the supervisor's own status means it finished a wave cleanly.
- A child that registered, claimed an item, and moved it to `review` is the minimum
  proof that the whole chain — install, credential, adapter, server — is connected.

If the agent row shows `stale`, the child process died without releasing its lease. The
item returns to the queue after the lease expires (600s). If it shows `blocked`, read the
blocker on the item.

---

## What is different from Linux

| Linux | Windows |
| --- | --- |
| `ssh` into the box | RDP or direct session |
| `systemd` unit + `loginctl enable-linger` | foreground terminal only |
| `chmod 600` on credential files | `icacls` (handled by `hostos.restrict_to_owner`) |
| `.bashrc` for PATH | new PowerShell window |
| `sc.exe` / systemd service | not available — foreground drain |
| `brew install uv` | `irm ... \| iex` (PowerShell installer) |

Do not copy Linux commands into a Windows terminal. `loginctl`, `brew`, `systemctl`, and
`chmod` (as a permission tool) are not the Windows remedy for any of the above.
