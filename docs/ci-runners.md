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
- **Workers**: the backend jobs set `PYTEST_XDIST_AUTO_NUM_WORKERS: "4"`, and every runner's
  `.env` sets `PYTEST_XDIST_AUTO_NUM_WORKERS=4` too, so a job that runs `pytest -n auto`
  without its own bound (the fleet job, for one) gets 4 workers on this host and not 32.

### Runner setup on ms-s1-ubt

Each CI runner gets a systemd drop-in, so an out-of-memory kill ends one job and the runner
comes back. Write it once per runner and reload:

```sh
# The ten runners that run. ci-6 and ci-12 are stopped.
for n in 1 2 3 4 5 7 8 9 10 11; do
  unit=actions.runner.asc-me-graphban.ms-s1-ubt-ci-$n.service
  sudo mkdir -p /etc/systemd/system/$unit.d
  sudo tee /etc/systemd/system/$unit.d/memory.conf >/dev/null <<'UNIT'
[Service]
# The limits for this runner and everything its job starts (GRPH-2961). MemoryHigh stays
# above the frontend job's 2660 MiB peak, or that job freezes (GRPH-3102).
MemoryHigh=3584M
MemoryMax=4G
MemorySwapMax=0
# A kernel OOM kill of one process (a pytest worker) fails that job; the runner keeps running.
OOMPolicy=continue
# If the runner itself dies anyway, it comes back instead of staying offline.
Restart=always
RestartSec=15
UNIT
  grep -q '^PYTEST_XDIST_AUTO_NUM_WORKERS=' ~/actions-runner-ms-s1-ubt-ci-$n/.env ||
    echo 'PYTEST_XDIST_AUTO_NUM_WORKERS=4' >> ~/actions-runner-ms-s1-ubt-ci-$n/.env
done
sudo systemctl daemon-reload
```

Restart a runner only while it is idle (`systemctl restart` cancels the job it is running).
Check one with `systemctl show <unit> -p MemoryMax,MemoryHigh,OOMPolicy,Restart`.

Writing this file is not applying it. On 2026-12-25 no CI runner on ms-s1-ubt had the
drop-in (`MemoryMax=infinity`, `OOMPolicy=stop`, every `.env` at
`PYTEST_XDIST_AUTO_NUM_WORKERS=8`). The host then ran out of memory: a host-wide kill took
pytest worker `gw3` of run 51829059283 on ms-s1-ubt-ci-10, mid-way through a test that does
no I/O, and systemd stopped five runners (GRPH-3064). A red backend job that saw an OOM kill
now prints its own runner unit's `MemoryMax` and `OOMPolicy` and warns
`Runner has no memory drop-in` when they are not the ones above (`backend/scripts/host_oom.sh`).
That warning means the host needs this section applied, not that the code needs a fix.

- `MemoryMax` is a cgroup ceiling. At it, the kernel kills the largest process **in that
  runner's cgroup**, which is a pytest worker, not the runner's listener and not a process
  in another runner. xdist then reports the crashed worker and its test, so the job is red
  with a name instead of losing contact with GitHub.
- `MemoryHigh` makes the kernel reclaim page cache and throttle the runner before the
  ceiling. That helps only when there is page cache to reclaim. A job whose anonymous memory
  alone is above `MemoryHigh` is throttled until it barely runs, and it is not killed. See
  [A runner frozen at MemoryHigh](#a-runner-frozen-at-memoryhigh).
- `OOMPolicy=continue` is the line that keeps the runner up. systemd's default (`stop`)
  stops the whole unit when the kernel kills one of its processes, which is how ci-6 went
  offline. `Restart=always` covers the listener itself dying.
- `MemorySwapMax=0`: a runner over its budget fails its own job; it does not push the rest
  of the host into swap.

The `graphban-control` runners on the same host belong to the reserve. Give them the same
drop-in with `MemoryMax=6G`, or the 14 GiB reserve does not hold.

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

To free it, raise `MemoryHigh` (and `MemoryMax` above it) in the runner's `memory.conf`, then
run `sudo systemctl daemon-reload`. The new limit applies to the running service without a
restart. That day all three runners were free within a minute. Check `MemAvailable` first, as
the budget above says, and change the table and the drop-in here to match.

## A slow test run

A backend test step has a 15-minute limit. A run that is still going at 9 minutes is slow
or wedged, and the limit itself says only that the step was stopped. So the stack-dump
watchdog (`backend/scripts/stackdump_watchdog.sh`) prints what the host was doing
(`backend/scripts/host_load.sh`) into the step's log:

- when pytest starts: a folded group `host load at 0s on <host> (runner <name>)`;
- at 9 and at 11.5 minutes: a `Slow test run` warning on the run's page, the same group
  again, and then the stacks.

The stacks tell slow from wedged. The host load says why a slow run was slow. Compare the
reading at 9 minutes with the one at 0s:

| Line | It names the cause when |
| --- | --- |
| `load average` and `cores` | the load is well above the core count |
| `pressure`: `cpu` | tasks waited for a cpu for a large part of the last 60 seconds |
| `pressure`: `memory`, and `memory`: `swap` | memory pressure is above 0, or swap is in use. See the memory budget above |
| `pressure`: `io` | tasks waited for a disk. The Postgres shard's database is in RAM, so look at the checkout, the venv and the temp files |
| `cpu frequency` | the cpus run far below their maximum while the load is high: a power-saving governor, or heat |
| `workers for pytest -n auto` | it says `not set, so one per core` |
| `cpu by cgroup` | another runner's unit, or a container, uses more cpu than this job's runner |

A reading the script could not take says `could not be read`. It does not mean zero.
`cpu by cgroup` is each process's cpu time over its own lifetime, as `ps` reports it, so a
process that started seconds ago counts for little.

Do not raise the limit. Rerun the job once, and record the host, the duration, the percent
done and the host load on the open item for that host.

A fleet seat has no `gh`, so it cannot read these logs. To list the pytest step's duration
per runner for recent Postgres shards:

```sh
gh run list --workflow ci.yml --limit 40 --json databaseId -q '.[].databaseId' |
while read -r run; do
  gh api "repos/asc-me/graphban/actions/runs/$run/jobs?per_page=100" -q '
    def seconds: sub("\\.[0-9]+"; "") | fromdate;
    .jobs[] | select(.name | startswith("Backend tests (Postgres")) | . as $job
    | .steps[]? | select(.name == "pytest (this shard)" and .completed_at != null)
    | [$job.runner_name, $job.name, .conclusion,
       ((.completed_at | seconds) - (.started_at | seconds))] | @tsv'
done | sort
```

### rog-om-01: a shard stopped at 100% (GRPH-3198)

`Backend tests (Postgres + pgvector) (2/3)` of run 52134373601, attempt 1, on
`rog-om-01-ci-3` was stopped by the limit after 903.59 s. It had passed 4011 tests and
skipped 4: 46% at 540 s, 64% at 690 s and 100% at the limit. It advanced the whole time,
so the host was slow and nothing was wedged. The pull request was bounced as if its code
had failed.

The cause is not known. That log has no host reading, because the watchdog did not print
one then. Not ruled out:

- **Another job's workers.** The fleet, CLI and fleet-shadow jobs run `pytest -n auto` with
  no worker bound of their own in `ci.yml`. On ms-s1-ubt every runner's `.env` bounds them
  to 4. No such `.env` line is recorded here for rog-om-01, where one worker per core is 16
  beside a shard's 4. `cpu by cgroup` shows this: a neighbouring runner with about 16
  processes.
- **Memory or swap**, as on ms-s1-ubt (GRPH-2961). `pressure`: `memory` and `swap` show it.
- **The cpu itself**: frequency scaling or heat on this machine. `cpu frequency` shows it.

The next slow shard on this host prints the readings that decide between these. Change
one thing then, and compare the step's durations on this host before and after.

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
