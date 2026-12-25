# CI runners

CI runs on our own machines. Only three workflows still use GitHub-hosted runners:

- **`Fleet tests (Windows)` and `CLI tests (Windows)`** (`windows-latest`). We have no Windows
  runner.
- **`release-cli.yml` and `release-fleet.yml`** (`ubuntu-latest`). They publish to PyPI
  with trusted publishing, which is kept on GitHub's runners.

| Label | Runners | Used by |
| --- | --- | --- |
| `graphban-ledger` | `ubuntu-srv-ledger` | `ci` (attests to the ledger at `127.0.0.1:8080` on ubuntu-srv), `security-scans` |
| `graphban-ci` | `ubuntu-srv-ci-1..3`, `rog-om-01-ci-1..3`, `ms-s1-ubt-ci-1..12` | every other job in `ci.yml`, and `stale-base.yml` |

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

- **ms-s1-ubt** (Ubuntu, 32 cores, 59 GiB RAM, 8 GiB swap). Twelve `graphban-ci` runners,
  `ms-s1-ubt-ci-1..12`, run as system services:
  `actions.runner.asc-me-graphban.ms-s1-ubt-ci-<n>.service`. The same host also runs two
  `graphban-control` runners (`ms-s1-ubt-gbc-1..2`), two `super-arc` runners, ad-hoc
  Postgres containers and a RAM-backed `/tmp`, so the twelve CI runners do not get the whole
  machine. See the memory budget below.

### Memory budget per runner (ms-s1-ubt)

On 2026-12-24 this host had five global out-of-memory kills in a day. The kernel killed a
pytest process in a runner's cgroup, systemd then stopped that runner (`Result: oom-kill`,
no restart, so it stayed offline on GitHub), and a neighbouring runner lost contact with
GitHub mid-job, which leaves a red job with no log (GRPH-2961). Nothing bounded what one
runner could take, so one heavy job could take the host down for every other.

The budget below is what each runner may use. `backend/tests/test_ci_shape.py` reads this
table: it checks that runners times budget plus the reserve fits in the host's memory, that
the drop-in below sets the stated ceiling, and that every backend test job in
`.github/workflows/ci.yml` runs no more pytest workers than the budget was sized for.
Change a number here and in `ci.yml` together, or that test goes red.

| Budget | Value |
| --- | --- |
| host memory | 59 GiB |
| graphban-ci runners | 12 |
| memory budget per runner | 3.5 GiB |
| runner unit MemoryMax | 3 GiB |
| service container allowance | 0.5 GiB |
| pytest workers per job | 4 |
| reserved for the rest of the host | 17 GiB |

- **Per runner, 3.5 GiB**: the runner's own service should be capped at 3 GiB (`MemoryMax`), and
  0.5 GiB is left for the job's Docker service container, which runs in Docker's cgroup and
  not the runner's. The Postgres service container measured ~440 MiB mid-run.
- **What a job uses**: a backend shard at 4 pytest workers measured 1.7–1.9 GiB of anonymous
  memory for its whole process tree (controller, 4 workers, watchdog), and at most 3.6 GiB
  for the cgroup including page cache, which the kernel reclaims before it kills anything.
  One worker per core (`-n auto` on 32 cores) is 8 times the workers and does not fit.
- **The reserve, 17 GiB**: the two `graphban-control` runners (peaked at 5.5 GiB each), the
  `super-arc` runners, other containers, the OS and the RAM-backed `/tmp`.
  12 x 3.5 GiB + 17 GiB = 59 GiB. Swap is not counted: it was full when the kills happened.
- **Workers**: the backend jobs set `PYTEST_XDIST_AUTO_NUM_WORKERS: "4"`, and each runner's
  `.env` should set `PYTEST_XDIST_AUTO_NUM_WORKERS=4` too, so a job that runs `pytest -n auto`
  without its own bound (the fleet job, for one) gets 4 workers on this host and not 32.

### Verify effective runner capacity (read-only)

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
target = dict(MemoryHigh="2684354560", MemoryMax="3221225472", MemorySwapMax="0",
              OOMPolicy="continue", Restart="always", RestartUSec="15s")
fields = ["LoadState", "ActiveState", "SubState", "Result", *target]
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

print("runner", "GitHub", *fields, "settings", sep="\t")
for n in range(1, 13):
    name = f"ms-s1-ubt-ci-{n}"
    unit = units.get(f"actions.runner.asc-me-graphban.{name}.service", {})
    values = [unit.get(k) or "unknown" for k in fields]
    match = all(unit.get(k) == v for k, v in target.items())
    settings = "unknown" if "unknown" in values else "match" if match else "drift"
    print(name, github(name), *values, settings, sep="\t")
for machine in ("ubuntu-srv", "rog-om-01"):
    for n in range(1, 4):
        name = f"{machine}-ci-{n}"
        print(name, github(name), sep="\t")
PY
```

`match` compares the six settings only. A missing unit, partial read, truncated runner
list or ambiguous name leaves the affected observation unknown. Resolve access or obtain
the full list before proceeding. Check the unit and GitHub independently, even when one
side says online. Example decisions for three different observations follow.

| Unit | GitHub | Decision |
| --- | --- | --- |
| `failed/failed`, result `oom-kill`, limits `infinity`, restart `no` | offline | Investigate the kill and the missing limits. No slot. |
| `inactive/dead`, result `success`, owner confirms a maintenance hold | offline | Deliberately inactive. Leave stopped until the owner releases the hold. |
| `systemctl show` denied or unit missing | online, `busy=false` | Host state and limits unknown. Do not change or credit it. |

**Read-only baseline (GRPH-3040).** On 2026-12-25 at 18:16:23 and 18:17:37 UTC, all
twelve units showed unlimited memory and swap, `OOMPolicy=stop` and `Restart=no`.
Runner 3 had failed with `oom-kill`. Runner 6 was inactive, with the reason still unknown.
GitHub showed both offline, ten online here and six online elsewhere. Of those sixteen,
nine were busy at the first read and fourteen at the second. The host's `oom_kill` count
was 7 at both reads in the same boot. No host changes or recovery jobs ran as part of
this check. **Zero slots recovered.** An operator still needs to investigate 3 and 6
and stage the settings below.

### Runner setup on ms-s1-ubt

**Operator only, one idle unit at a time.** A runbook change authorizes no host changes.

1. Set `unit` to the full service name, including `.service`. Check the service's
   history with its owner and `journalctl -u "$unit"`. For a failed
   runner also inspect `journalctl -k` over the incident window. Confirm why it stopped
   and that it should return. A successful last exit alone cannot establish intent.
   Keep unknowns and maintenance holds out of the rollout.
2. Reserve a maintenance window that prevents new assignments to the selected runner.
   Let any current job finish. Confirm GitHub reports `busy=false` and there is no
   `Runner.Worker` in its service cgroup. A single idle observation can race a dispatch.
   If you cannot keep it idle, defer the change. Never stop a running job.
3. Record the initial inventory, whether the unit was running, `systemctl cat "$unit"`
   and the current worker setting. Privately back up the selected unit's `memory.conf`
   and runner's `.env` with modes and ownership, marking absent files explicitly.
   Keep secrets out of the receipt. Review any pending host changes before reloading.
   Preserve the 17 GiB reserve, including the separate `MemoryMax=6G` budget per
   `graphban-control` runner. Leave their units, other services and Docker limits
   alone. Stop if the reserve cannot be maintained.
4. For that runner alone, set exactly one `PYTEST_XDIST_AUTO_NUM_WORKERS=4` in its
   `~/actions-runner-ms-s1-ubt-ci-<n>/.env` as the runner user. Merge the settings below
   into `/etc/systemd/system/<unit>.d/memory.conf`, retaining unrelated directives.

```ini
[Service]
MemoryHigh=2560M
MemoryMax=3G
MemorySwapMax=0
OOMPolicy=continue
Restart=always
RestartSec=15
```

5. Reload systemd with `systemctl daemon-reload`. Reconfirm isolation and idleness
   before restarting only this unit, or starting it if cleared to return. Recheck the
   inventory. Require `match`, `active/running` and GitHub online with `graphban-ci`
   before allowing work again. Confirm the worker setting in a job.
6. Wait for a normal **Backend tests (Postgres + pgvector)** shard on this runner.
   Verify the job details with the command below. Require the exact runner name, a
   start after the change, `completed` and `success`. Repeat the inventory. Subtract
   the before `oom_kill` from the after value only for the same boot and nondecreasing
   counters. This counts host-wide kernel OOM kills, including other workloads.
   A missing value or a reboot makes the delta unknown. Investigate any increase.
7. Credit one recovered slot only for a previously unavailable runner still healthy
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
| Before and after | UTC inventories, unit state and result, effective limits and restart policy, GitHub status and occupancy |
| Validation | Job ID and output, worker count, boot ID and both OOM counts with delta |
| Decision | Recovered slots, owner and remaining action or rollback result |

`MemoryHigh` starts reclaim and throttling. `MemoryMax` confines a cgroup OOM to that
runner's processes. The kernel may kill a worker or the listener. `OOMPolicy=continue`
lets surviving processes continue. `Restart=always` covers a listener exit.
`MemorySwapMax=0` keeps the runner from using the host's swap.

To add a runner, get a registration token
(`gh api -X POST repos/asc-me/graphban/actions/runners/registration-token`) and run
`config.sh --unattended --labels graphban-ci` in a fresh `~/actions-runner-<name>`. On
rog-om-01, copy `bin/runsvc.sh` to the runner root before you start its user unit.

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
less often while GitHub's rate-limit reset is still in the future. Zero check-runs is not a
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
