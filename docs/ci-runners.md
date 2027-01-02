# CI runners

CI runs on our own machines. Only three workflows still use GitHub-hosted runners:

- **`Fleet tests (Windows)` and `CLI tests (Windows)`** (`windows-latest`). We have no Windows
  runner.
- **`release-cli.yml` and `release-fleet.yml`** (`ubuntu-latest`). They publish to PyPI
  with trusted publishing, which is kept on GitHub's runners.

| Label | Runners | Used by |
| --- | --- | --- |
| `graphban-ledger` | `ubuntu-srv-ledger` | `ci` (attests to the ledger at `127.0.0.1:8080` on ubuntu-srv), `security-scans` |
| `graphban-ci` | `ubuntu-srv-ci-1..3`, `rog-om-01-ci-1..3`, `ms-s1-ubt-ci-1..5`, `ms-s1-ubt-ci-7..11` | every other job in `ci.yml`, and `stale-base.yml` |

## Rules for jobs on these runners

- **This repo is public.** A fork's pull request never runs on our machines. The `changes`
  job is skipped for a fork's PR, and every job that needs it is skipped too. The repo
  setting **Require approval for all external contributors** is also on.
- **No fixed host ports.** Several jobs share one machine, and ubuntu-srv's own Postgres (the
  ledger) holds 5432. Service containers publish a random host port, and steps read it from
  `job.services.<name>.ports['<port>']`.
- **No `sudo` in a job.** System packages are installed on the hosts once. Chromium's
  libraries come from apt on ubuntu-srv (`npx playwright install-deps chromium`) and from
  pacman on rog-om-01 (Arch-based). That is why the bench step runs
  `playwright install chromium` without `--with-deps`.
- **The runner's user can read the kernel log.** A failed backend test job prints the host's
  OOM kills from its own window (`backend/scripts/host_oom.sh`). That needs membership of
  `systemd-journal` (or `adm` / `wheel`, where the distribution grants them the journal). A
  runner without it says `the kernel log … could not be read` in the failed job's log.

## Hosts

- **ubuntu-srv** (Ubuntu 25.10, 16 cores, 30 GB). Runners are system services:
  `actions.runner.asc-me-graphban.<name>.service`. This machine also runs the ledger, so
  heavy CI shares it with the ledger.
- **rog-om-01** (Omarchy/Arch, 16 cores, 38 GB). Runners are user services with linger:
  `systemctl --user status actions-runner-<name>`.

- **ms-s1-ubt** (Ubuntu, 32 cores, 59 GiB RAM, 8 GiB swap). Ten `graphban-ci` runners,
  `ms-s1-ubt-ci-1..5` and `ms-s1-ubt-ci-7..11`, run as system services:
  `actions.runner.asc-me-graphban.ms-s1-ubt-ci-<n>.service`. `ci-6` and `ci-12` are stopped
  and are not in the budget. The same host also runs two
  `graphban-control` runners (`ms-s1-ubt-gbc-1..2`), two `super-arc` runners, ad-hoc
  Postgres containers, ollama and a RAM-backed `/tmp`, so the ten CI runners do not get the
  whole machine. See the memory budget below.

### Memory budget per runner (ms-s1-ubt)

On 2026-12-24 this host had five global out-of-memory kills in a day. The kernel killed a
pytest process in a runner's cgroup, systemd then stopped that runner (`Result: oom-kill`,
no restart, so it stayed offline on GitHub), and a neighbouring runner lost contact with
GitHub mid-job, which leaves a red job with no log (GRPH-2961). Nothing bounded what one
runner could take, so one heavy job could take the host down for every other.

The budget below is what each runner may use. `backend/tests/test_ci_shape.py` reads this
table: it checks that runners times budget plus the reserve fits in the host's memory, that
the drop-in below sets the stated limits on that many runners, and that every backend test job in
`.github/workflows/ci.yml` runs no more pytest workers than the budget was sized for.
Change a number here and in `ci.yml` together, or that test goes red.

| Budget | Value |
| --- | --- |
| host memory | 59 GiB |
| graphban-ci runners | 10 |
| memory budget per runner | 4.5 GiB |
| runner unit MemoryHigh | 3.5 GiB |
| runner unit MemoryMax | 4 GiB |
| service container allowance | 0.5 GiB |
| pytest workers per job | 4 |
| reserved for the rest of the host | 14 GiB |

- **Per runner, 4.5 GiB**: the runner's own service is capped at 4 GiB (`MemoryMax`) and
  throttled from 3.5 GiB (`MemoryHigh=3584M`), and
  0.5 GiB is left for the job's Docker service container, which runs in Docker's cgroup and
  not the runner's. The Postgres service container measured ~440 MiB mid-run.
- **What a job uses**: a backend shard at 4 pytest workers measured 1.7–1.9 GiB of anonymous
  memory for its whole process tree (controller, 4 workers, watchdog), and at most 3.6 GiB
  for the cgroup including page cache, which the kernel reclaims before it kills anything.
  One worker per core (`-n auto` on 32 cores) is 8 times the workers and does not fit.
- **The largest job is the frontend one**: it peaked at 2660 MiB of anonymous memory. Four runs
  on 2026-12-25 measured 2660, 2234, 2194 and 2090 MiB, sampled every 5 to 10 seconds, so the
  true peak may be higher. The kernel cannot reclaim that memory (`MemorySwapMax=0`), so
  `MemoryHigh` has to stay well above it. The test refuses a `MemoryHigh` below 3 GiB.
- **The reserve, 14 GiB**: the two `graphban-control` runners (peaked at 5.5 GiB each), the
  `super-arc` runners, other containers, the OS and the RAM-backed `/tmp`.
  10 x 4.5 GiB + 14 GiB = 59 GiB. Swap is not counted: it was full when the kills happened.
- **The reserve does not cover ollama**: the AI model ollama loads on this host takes about
  26 GB. The table adds up to the whole host without it. Before you add a runner or raise a
  limit, load the model and check `MemAvailable` (`grep MemAvailable /proc/meminfo`) while it
  is loaded and CI is busy. A table that adds up is not enough.
- **Workers**: the backend jobs set `PYTEST_XDIST_AUTO_NUM_WORKERS: "4"`, and each runner's
  `.env` should set `PYTEST_XDIST_AUTO_NUM_WORKERS=4` too, so a job that runs `pytest -n auto`
  without its own bound (the fleet job, for one) gets 4 workers on this host and not 32.

### Verify effective runner capacity (read-only)

Inspect **all 12 registered services**. Only 1–5 and 7–11 are budgeted on this host.
Keep 6 and 12 out of service even if another runner goes down. If an excluded unit is
running or online, report it to the operator and pause changes. Never count it as
extra capacity or interrupt its work. An excluded unit with `UnitFileState=enabled`
can start at boot even when offline now. Escalate that risk before the next reboot.

Run this from a workstation with Python 3, SSH access to `ms-s1-ubt` and permission to
list repository runners with `gh`. Save the output before any work, after each change and
again after the validation job. The check reads systemd's loaded values in bytes. It also
checks GitHub for the six general runners on the other hosts. It excludes the ledger runner.

```sh
python3 - <<'PY'
import json, subprocess
from datetime import datetime, timezone

def read(*args):
    try:
        return subprocess.check_output(args, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as err:
        print(err)
        return ""

print(datetime.now(timezone.utc).isoformat())
target = dict(MemoryHigh="3758096384", MemoryMax="4294967296", MemorySwapMax="0",
              OOMPolicy="continue", Restart="always", RestartUSec="15s")
fields = ["LoadState", "UnitFileState", "ActiveState", "SubState", "Result", *target]
host = read("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=6", "ms-s1-ubt", """
    boot=$(cat /proc/sys/kernel/random/boot_id) || boot=unknown
    count=$(awk '/^oom_kill /{print $2}' /proc/vmstat) || count=unknown
    echo "boot=${boot:-unknown} oom_kill=${count:-unknown}"
    for n in $(seq 1 12); do
        unit=actions.runner.asc-me-graphban.ms-s1-ubt-ci-$n.service
        if row=$(systemctl show "$unit" -p Id,%s); then echo; echo "$row"; fi
    done
""" % ",".join(fields))
counter, *blocks = host.split("\n\n")
print(counter or "boot and oom_kill unknown")
units = {}
for block in blocks:
    row = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
    if row.get("Id") and row.get("LoadState") == "loaded":
        units[row["Id"]] = row

try:
    page = json.loads(read("gh", "api", "repos/asc-me/graphban/actions/runners?per_page=100"))
    runners = page["runners"] if page["total_count"] == len(page["runners"]) else []
except (ValueError, KeyError, TypeError):
    runners = []

def github(name):
    hits = [r for r in runners if r.get("name") == name]
    if len(hits) != 1 or not hits[0].get("labels"):
        return "unknown"
    runner = hits[0]
    if "graphban-ci" not in [label.get("name") for label in runner["labels"]]:
        return "wrong-label"
    if runner.get("status") not in ("online", "offline"):
        return "unknown"
    busy = json.dumps(runner["busy"]) if type(runner.get("busy")) is bool else "unknown"
    return runner["status"] + " busy=" + busy

print("runner", "GitHub", "budget", *fields, "settings", sep="\t")
for n in range(1, 13):
    name = f"ms-s1-ubt-ci-{n}"
    unit = units.get(f"actions.runner.asc-me-graphban.{name}.service", {})
    values = [unit.get(k) or "unknown" for k in fields]
    match = all(unit.get(k) == v for k, v in target.items())
    settings = "unknown" if "unknown" in values else "match" if match else "drift"
    budget = "excluded" if n in (6, 12) else "in"
    print(name, github(name), budget, *values, settings, sep="\t")
for machine in ("ubuntu-srv", "rog-om-01"):
    for n in range(1, 4):
        name = f"{machine}-ci-{n}"
        print(name, github(name), "other host", sep="\t")
PY
```

`match` compares the six settings only. A missing unit, partial read, truncated runner
list or ambiguous name leaves the affected observation unknown. Resolve access or obtain
the full list before proceeding. Check the unit and GitHub independently, even when one
side says online. Treat drift on an excluded unit as information only.

| Unit | GitHub | Decision |
| --- | --- | --- |
| `failed/failed`, result `oom-kill`, limits `infinity`, restart `no` | offline | Investigate the kill and the missing limits. No slot. |
| `inactive/dead`, result `success`, owner confirms a maintenance hold | offline | Deliberately inactive. Leave stopped until the owner releases the hold. |
| `systemctl show` denied or unit missing | online, `busy=false` | Host state and limits unknown. Do not change or credit it. |

**Read-only observations (GRPH-3040).** On 2026-12-25 all twelve units showed
unlimited memory and swap, `OOMPolicy=stop` and `Restart=no`. Runners 3 and 6 were
offline. On 2026-12-26 runner 3 was back among the ten active units with the budgeted
limits. Runner 6 was inactive. Runner 12 had failed with `oom-kill` and still showed
the older 2.5/3 GiB settings. Both excluded services were enabled at boot.
GitHub showed both excluded units offline and six other general runners online on
the other hosts. Both snapshots had sixteen online runners. No additional slot is
credited from these observations.

### Runner setup on ms-s1-ubt

**Operator only, one idle unit at a time.** This procedure applies to the ten budgeted units.

1. Set `unit` to the full service name, including `.service`. Check the service's
   history with its owner and `journalctl -u "$unit"`. For a failed runner also
   inspect `journalctl -k` over the incident window. Confirm why it stopped
   and that it should return. A successful last exit alone cannot establish intent.
   Keep unknowns and maintenance holds out of the rollout. Investigate the two
   excluded units separately. Check 6's stop history with the owner and investigate
   12's OOM event. Confirm that both will remain stopped across boot. Bringing either
   back requires a separate capacity decision.
2. Reserve a maintenance window that prevents new assignments to the selected runner.
   Let any current job finish. Confirm GitHub reports `busy=false` and there is no
   `Runner.Worker` in its service cgroup. A single idle observation can race a dispatch.
   If you cannot keep it idle, defer the change. Never stop a running job.
3. Record the initial inventory, whether the unit was running, `systemctl cat "$unit"`
   and the current worker setting. Privately back up the selected unit's `memory.conf`
   and runner's `.env` with modes and ownership, marking absent files explicitly.
   Keep secrets out of the receipt. Review any pending host changes before reloading.
   Preserve the 14 GiB reserve, including the separate `MemoryMax=6G` budget per
   `graphban-control` runner. Leave their units, other services and Docker limits
   alone. Check `MemAvailable` with ollama loaded and CI busy before raising limits,
   as described above. Stop if the reserve cannot be maintained.
4. Set `RUNNER_NUMBER` to the selected runner's number. The following preview
   prints the drop-in for one eligible runner and makes no changes. Stop if it
   rejects the selection. Otherwise merge the printed settings
   into `/etc/systemd/system/<unit>.d/memory.conf`, retaining unrelated directives.
   As the runner user set exactly one `PYTEST_XDIST_AUTO_NUM_WORKERS=4` in
   `~/actions-runner-ms-s1-ubt-ci-<n>/.env`.

```sh
(
for n in 1 2 3 4 5 7 8 9 10 11; do
  [ "$n" = "${RUNNER_NUMBER:-}" ] || continue
  cat <<'UNIT'
[Service]
# Stay above the frontend job's 2660 MiB peak (GRPH-3102).
MemoryHigh=3584M
MemoryMax=4G
MemorySwapMax=0
OOMPolicy=continue
Restart=always
RestartSec=15
UNIT
  exit 0
done
echo 'Select one budgeted RUNNER_NUMBER (1–5 or 7–11).' >&2
exit 1
)
```

5. Reload systemd with `systemctl daemon-reload`. Reconfirm isolation and idleness
   before restarting only this unit, or starting it if cleared to return. Recheck the
   inventory. Require `match`, `active/running` and GitHub online with `graphban-ci`
   before allowing work again. Confirm four workers in the job log.
6. Wait for a normal **Backend tests (Postgres + pgvector)** shard on this runner.
   Verify the job details with the command below. Require the exact runner name, a
   start after the change, `completed` and `success`. Repeat the inventory. Subtract
   the before `oom_kill` from the after value only for the same boot and nondecreasing
   counters. This counts host-wide kernel OOM kills, including other workloads.
   A missing value or a reboot makes the delta unknown. Investigate any increase.
   Also check for [a runner frozen at MemoryHigh](#a-runner-frozen-at-memoryhigh)
   before moving on. An online listener can still have a stalled job.
7. Credit one recovered slot only for a previously unavailable budgeted runner still healthy
   after this successful job with zero new OOM kills. A busy runner contributes no
   immediately free slot. Attach the receipt below before moving to the next runner.
   If evidence is incomplete or the checks fail, stop the rollout and give the owner
   the outstanding action. For rollback, isolate and wait for idle again, restore the
   saved files (remove only files created here), reload, return the unit to its prior
   running or stopped state and repeat the inventory.

```sh
gh api "repos/asc-me/graphban/actions/jobs/${JOB_ID:?set the numeric job ID}" \
  --jq '[.id,.runner_name,.name,.started_at,.completed_at,.status,.conclusion] | @tsv'
```

| Receipt per runner | Attach to the work item |
| --- | --- |
| Before and after | UTC inventories, unit state and result, boot policy, effective limits and restart policy, GitHub status and occupancy |
| Validation | Job ID and output, worker count, boot ID and both OOM counts with delta |
| Decision | Recovered slots, owner and remaining action or rollback result |

### Diagnosing a missing drop-in

On 2026-12-25 no CI runner on ms-s1-ubt had the drop-in (`MemoryMax=infinity`, `OOMPolicy=stop`, every `.env` at
`PYTEST_XDIST_AUTO_NUM_WORKERS=8`). A host-wide OOM kill then took
pytest worker `gw3` of run 51829059283 on ms-s1-ubt-ci-10, mid-way through a test that does
no I/O, and systemd stopped five runners (GRPH-3064). A red backend job that saw an OOM kill
now prints its own runner unit's `MemoryMax` and `OOMPolicy` and warns
`Runner has no memory drop-in` for an unlimited ceiling or a policy other than
`continue` (`backend/scripts/host_oom.sh`). The warning calls for a host check.
A finite but stale ceiling can escape this warning. Run the inventory to compare
the actual settings against the full budget.

- `MemoryMax` confines a cgroup OOM to processes in that cgroup. The kernel can kill
  a pytest worker or the listener. A worker loss can surface in xdist as a named crash.
- `MemoryHigh` makes the kernel reclaim page cache and throttle the runner before the
  ceiling. That helps only when there is page cache to reclaim. A job whose anonymous memory
  alone is above `MemoryHigh` is throttled until it barely runs, and it is not killed. See
  [A runner frozen at MemoryHigh](#a-runner-frozen-at-memoryhigh).
- `OOMPolicy=continue` lets surviving processes continue. With `stop`, systemd stops the
  whole unit after a kill. `Restart=always` covers the listener itself dying.
- `MemorySwapMax=0` keeps the runner from using the host's swap.

The `graphban-control` runners have a separate `MemoryMax=6G` allowance each within
the 14 GiB reserve. Their settings are outside this procedure.

### Registering a runner

Only add a runner after a separate capacity decision and budget check.

To add a runner, get a registration token
(`gh api -X POST repos/asc-me/graphban/actions/runners/registration-token`) and run
`config.sh --unattended --labels graphban-ci` in a fresh `~/actions-runner-<name>`. On
rog-om-01, copy `bin/runsvc.sh` to the runner root before you start its user unit.

### A runner frozen at MemoryHigh

On 2026-12-25 the drop-in above said `MemoryHigh=2560M` and `MemoryMax=3G`, below the frontend job's
peak. After it was applied, 0 of 5 frontend jobs passed on this host, against 29 passes earlier
that day at a median of 4.4 minutes. Three runners stayed at 2.5 GiB for 1.5 to 2.5 hours, still
holding the processes of jobs GitHub had already cancelled, while the host had over 30 GB
available (GRPH-3102).

A check for kills or offline runners does not find this. Look for all of these together:

- No out-of-memory kill, and the runner is still online on GitHub.
- The `high` count in the runner's `memory.events` keeps climbing (it reached millions), while
  `oom_kill` does not. `memory.current` sits at `MemoryHigh`.
- Dozens of threads in state `D`, and a high load average (near 135 that day).

```sh
n=4   # the runner's number
unit=actions.runner.asc-me-graphban.ms-s1-ubt-ci-$n.service
cat /sys/fs/cgroup/system.slice/$unit/memory.{current,high,events}   # run twice, compare `high`
ps -eLo stat,pid,comm,cgroup:200 | grep '^D' | grep -F "$unit"
```

In that incident the operator raised `MemoryHigh` (and `MemoryMax` above it) in
`memory.conf` and ran `systemctl daemon-reload`. The new limits applied without a
restart and all three runners were free within a minute. Escalate a live stall to
the operator. Check `MemAvailable` first as described above. Any change beyond the
current budget requires a fresh capacity decision and matching table and drop-in.

## Git lock files left by a cancelled checkout

A job cancelled during a full-history checkout can stop git while it is creating refs, and the
runner keeps its clone. On 2027-01-01 `ms-s1-ubt-ci-1` was left with 2,309
`.git/refs/remotes/origin/**/*.lock` files and no ref beside any of them (GRPH-3656). Such a
runner looks healthy: jobs that fetch one commit pass. Every `fetch-depth: 0` checkout fails,
with one `fetching ref refs/remotes/origin/... failed: reference already exists` line for each
lock. Checkout's retries then stop at `--unshallow on a complete repository does not make
sense`.

Every self-hosted job with `fetch-depth: 0` therefore runs **Remove git lock files a
cancelled checkout left** before its checkout. It removes `*.lock` files under `.git/refs` in
that job's own clone, and its log says how many. A runner runs one job at a time, so no live
git process should own one then; the step checks, and if git is still running in the clone it
warns and removes nothing. `backend/tests/test_ci_workflow.py` fails when a job lacks the step.
The script is repeated in each job because there is no checkout to read it from yet: change
every copy together.

## The small backend check

`scripts/scan_ci.py --backend-plan --base <sha> --head <sha>` prints the backend test files
a diff selects, as JSON (GRPH-P172, GRPH-3610). It only prints the list. It runs no test, and
every PR that touches the backend still runs the full suite.

The list holds:

- every project-wide guard, always. These are the test files named in `PROJECT_GUARD_FILES`
  in `backend/tests/conftest.py`;
- the test files the diff changes;
- the test files that directly import a changed file under `backend/app/`. A file that more
  than 60 test files import adds none of them, and `left_out` names it;
- the migration tests, when the diff touches `backend/alembic/`. These are the test files
  that run alembic or read a migration file.

Each test file carries its reasons and runs on both SQLite and Postgres. No change selects the
full suite. A change to dependencies, shared test setup, the selection or a CI workflow gets
the same list, and `full_run_in_group` says that the small check says little about it. Its
full run is the one on the group.

A new test that checks a list of all routes, tables, tools, locks, docs, migrations or
generated files must be added to `PROJECT_GUARD_FILES`. `backend/tests/test_scan_ci.py` fails
until it is.

`scripts/scan_ci.py --backend-history --history-ref origin/main --history-limit 150` replays
the list on recent commits and counts test files, not test time. On the 150 commits up to
`b1c6f8fdd`, 112 touched the backend. The median list was 98 of 857 test files and the largest
was 212. 90 of those are guards. `test_scan_ci.py` is one of them, because it holds the check
for a guard that is missing from the list.

## Measuring what the small check leaves to the group

The small check is meant to miss failures. The full run on the group catches them. GRPH-3611
measures how often that happens, and what it would cost, without changing which tests a PR
runs. `scripts/fleet_shadow.py` does it in four commands.

**On each pull request.** A step of the existing `CI` job runs `--small-check` on every pull
request that touches the backend. It computes the list and compares it with the full results
that run already produced. It is a step, not a job: a new check on the PR would hold review
while it was pending, and a failed advisory job would read as red. The step continues on
error, runs no test, and cannot change the `CI` verdict. It reads the log of each failed
backend job, stops reading after 150 seconds, and has a 5-minute limit. The `CI` job asks for
`actions: read` so that it can read those logs. No other job has it. The step writes a
notice on the run, "Small check beside full CI", that gives the class and says whether it
could read the run's job list.

A newer push cancels the older run of a pull request, and the `CI` job still runs there.
When the cancel reaches that job, the step sees it in `job.status` and writes the class
**superseded**. It reads no log in that run. A job that starts after the cancel is not told
about it, so `--collect` also reads GitHub's own conclusion for each run, and calls the
record of a cancelled run superseded whatever the step wrote.

The step's `env` uses `job.status`, not `cancelled()`. GitHub allows a status function only
in an `if:`. Anywhere else the whole workflow file is invalid and no job runs.

Each record names the head, the run and the attempt, the list, the reasons, the tests that
failed, which of them the small check would have left to the group, how many logs it read,
and the estimated machine time. A run is **left to the group** only when no failing test was
in the list. A run with one test in the list and one outside it is **caught**: the small
check stops that PR, so it never reaches a group.

The machine time is the selected files' share of backend test time, taken from
`backend/tests/shard_weights.json`. A file with no weight counts as the median weight, and
the record says how many there were. Where the pytest steps were timed, the share applies to
them, and each of the two engines still pays one job's setup.

**Collect the records.** Each run uploads its record as the artifact `small-check`, kept for
30 days.

```
python3 scripts/fleet_shadow.py --collect --github-repo OWNER/NAME --out present.json
```

This downloads every artifact and joins them, one record per head and run. It counts the
artifacts that have expired, the ones it could not read, and the finished pull request runs
whose backend tests ran and that left no record. It needs a token that can read Actions, in
`GITHUB_TOKEN` or `--token`.

**The request limit.** GitHub allows an account 5,000 requests an hour, and the owner's
sessions and the fleet share them. A replay of the full history takes about 4,700. So
`--collect` and `--replay` read the count GitHub sends with each reply, and stop asking
while 2,000 are left (`--keep-requests`). With a smaller limit they keep 40% of it. What
they read goes to a cache file, `<out>.cache` unless `--cache` names another, and the next
run asks only for the rest. An answer that can still change is not kept: a run that could
not be read is asked for again. Output that stopped early says `partial` and why, and its
summary starts with "PARTIAL, not the result". Run it again after the hour to finish it.

**Replay the past.** `--replay` puts every failed backend head since 17 December in exactly
one class: caught by the small check, left to the group, host fault or time limit, clashing
migration heads, or incomplete. There is one row per head, however many runs failed on it,
and the class totals add up to the number of heads.

A run that a newer push cancelled is not a failed head. Its `CI` job ends in failure and can
post a failed receipt, so the replay asks for the run's own conclusion, leaves a cancelled
run out, and counts it in `superseded_runs_left_out`. A backend job that was stopped and
named no failing test is a host fault only when its log was read. Where the log was not
read, the job may have failed a test first, and the head is incomplete. The reason says
"time limit" only where the log or the receipt named one.

```
python3 scripts/fleet_shadow.py --replay --records items.json \
    --github-repo OWNER/NAME --fetch-missing --out replay.json
```

- `--records` holds the recorded failed heads. The file is the saved reply of the
  `search_items` tool with `fields=full`. Each item's evidence holds the failed `suite_green`
  receipts of its heads. A receipt names at most five tests, so the replay reads the job logs
  of that run where GitHub still has them, and marks the head incomplete where it does not.
  A receipt with no `recorded_at` is dated by the commit date of its head in the checkout.
  Where neither date is known the receipt is not a head and is counted as `undated`. The
  output and summary give the first and last date of the heads counted.
- `--github-repo` adds every failed `CI` run since that date in which a backend test job
  failed. It lists the runs day by day. A failed run whose backend jobs passed is counted
  and is not a head.
- The list is the small check as the checkout defines it, applied to the files the head
  changed. A head whose commit is not in the checkout says so and is incomplete.
  `--fetch-missing` fetches it first.
- Without a token no log can be read, and most heads are incomplete.

**Report.** `--report --present-file present.json --replay-file replay.json --trial-file
group-trial.json` shows days, runs, real failures, how many the small check would have
caught and how many it left to the group.

Every rate comes from the pull request runs. The replay holds only failed heads, so it has
no rate of its own. Its counts are shown beside the others and never added to them. The
chance that a change is left to the group is the left-to-group runs divided by the
completed runs.

A **completed run** is one whose backend jobs all finished and that was decided: passed,
caught, left to the group, or clashing migration heads. Only completed runs count towards
the 100, the days, today's machine time and the small check's time. A superseded run is
short and leaves a record too, so counting it would reach 100 early and make today's time
look small. The report shows the records it did not count, by kind: superseded, host fault,
incomplete, and decided runs with a backend job that did not finish.

For a change alone and for groups of 2, 3, 4 and 5 the report estimates how often the group
fails, and the machine time per merged change:

- Every change runs the small check once.
- Each time a change enters a group it pays its share of that group's one full run.
- A failed group is split the way the grouped trial splits it: each member runs alone, so a
  group of four costs four more full runs, divided among its four members.
- A change in a failed group enters another group, until one passes.

A group fails when the small check left a failure in it, or when its changes fail together
although each passes alone. The second rate comes from the grouped trial
(`group-trial.json`, see [fleet.md](fleet.md)): its groups hold changes that each passed the
full suite alone. The report uses the trial's own rate for a size it recorded, scales it
for a size it did not, and says which. It also gives the machine time at the mix of group
sizes the trial formed. With no trial file, it assumes none and says so.

A failure left to the group is expected and is not a fault. The tests of the left-to-group
runs are listed, most frequent first, so a person can decide whether one of them should
always run.

The switch is ready for the owner's decision after at least 7 days and 100 completed PR runs
with backend changes, when that estimated machine time is half of today's or less. Today's
is the median time of the backend test jobs of one PR run. Groups start at 3 and the owner
can raise them to 4 or 5, so the report says whether the switch is ready at each of those
sizes, by name. This task builds the measurement. The 7 days of results are collected
afterwards.

## A ledger box behind NAT

This repository's own CI can post `suite_green` to `127.0.0.1` because the runner and the
ledger share a machine. A project whose ledger is a box behind NAT cannot do that: a
GitHub-hosted runner cannot open a connection to it, and `until` then stops at
`review-ci-unattestable` even when the check is green.

The default for that box is to pull (GRPH-1822). The API leader reads
`GET https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs` for each item in
`review` that has a linked GitHub pull request and no `suite_green` at the recorded head,
and writes the attestation itself under adapter `github-checks`. Nothing accepts an inbound
callback, and no gate key is minted for the write. When check-runs answers 403 — which is
what it does for a fine-grained token, whatever that token was granted — the same head is
read from `GET .../actions/runs?head_sha={sha}` and each run's `/jobs` instead (GRPH-1921).
Actions jobs are judged exactly as check-runs are, and the attestation is the same one.

An item whose head commit the server was never told is polled all the same (GRPH-1925).
`head_commit` is empty for a pull request nobody recorded a head for, and such an item used
to be dropped from the poll — which reads exactly like a head still waiting for CI, because
nothing says otherwise. The loop looks the head up instead: `GET .../pulls/{n}` answers
`head.sha`, and when the token cannot read that route (403, or 404 for a token that cannot
see the pull request at all) the newest `GET
.../actions/runs?event=pull_request&branch={branch}` run whose `pull_requests[]` lists that
PR number answers its `head.sha` — a run for a different PR on the same branch is not this
PR's head. The head is looked up again on every poll gap, so a push after a red run is seen,
and a head that has already been answered is never polled again. **Pull requests: Read is
optional**: Actions: Read on its own finds the head. A head that cannot be found is a stated
reason, not a skip — the item's done refusal and `GET /health` both say `the box could not
find the pull request's head commit`, why, and which pull request it was looking for.

The token is `GITHUB_TOKEN` (or `GRAPHBAN_GITHUB_TOKEN`). A private repository needs a
token that can read one of those routes, and only one of them is available to a
fine-grained token: **Actions: Read** on the repository (plus Metadata, which every
fine-grained token carries). GitHub offers no Checks permission on a fine-grained token at
all, so check-runs answers it 403 `Resource not accessible by personal access token` with
`x-accepted-github-permissions: checks=read` — there is nothing to grant. The only token
that reads check-runs is a classic personal access token with the `repo` scope, which is
read *and write* on every private repo that owner can see; it is not recommended. The loop
does not call GitHub without a token — an
empty token is not the unauthenticated 60-calls-an-hour budget. A missing token, a 401 and
a 404 are named on the item's done refusal and on `GET /health` as `ci_pull.last_error`.
The loop runs in one process. Those sentences, and the ones for zero check-runs,
a head that is still running, and a truncated list, are rows in `ci_pull_notes`,
so the worker that answers `/health` or the done refusal can read them. A
process-local flag cannot carry the sentence.

A head is polled at most every 60 seconds (`CI_PULL_SECONDS`; `0` disables the loop) and
less often while GitHub's rate-limit reset is still in the future. A pull request or head
GitHub refuses (403 or 404 on every route, not a rate limit) waits an hour, then twice as
long each time up to a day; see `CI_PULL_SECONDS` in [configuration.md](configuration.md)
for what ends the wait early (GRPH-3144). Zero check-runs is not a
green suite. Checks that are still running write nothing.

Visible checks that have all finished are not enough for a pass either (GRPH-3031): a small
workflow can finish before the main one has created its jobs. Before it writes a pass, the
loop also reads two things:

- the pull request's base branch, `GET .../branches/{branch}`. Every one of its required
  status checks must be present and finished without failing. A required check that is a
  commit status is read from `GET .../commits/{sha}/status`. The base comes from the
  `pull_requests[]` on the head's runs, else `GET .../pulls/{n}`, else the project's base
  branch setting. Checks required only by a repository ruleset are not in this answer;
- the head's workflow runs, `GET .../actions/runs?head_sha={sha}`. A run that is queued,
  pending, waiting or in progress means wait, even with no job yet. A run that failed
  without a job is a failing `suite_green`.

The done refusal names the check or the workflow run it is waiting for. One of the two reads
is enough, so **Actions: Read** alone still works; **Contents: Read** adds the required
checks. A base branch that requires nothing does not count as a read, because it cannot say
what is missing. When neither can be read, nothing is written and `ci_pull.last_error` names
the permission. A required check the token has no way to see holds the item until the token
is given that permission, and the refusal says which one. Only `suite_green` is written;
`scans_clean` still needs its own source.
