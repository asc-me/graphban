# CI runners

CI runs on our own machines. Only three workflows still use GitHub-hosted runners:

- **`Fleet tests (Windows)` and `CLI tests (Windows)`** (`windows-latest`). We have no Windows
  runner.
- **`release-cli.yml` and `release-fleet.yml`** (`ubuntu-latest`). They publish to PyPI
  with trusted publishing, which is kept on GitHub's runners.

| Label | Runners | Used by |
| --- | --- | --- |
| `graphban-ledger` | `ubuntu-srv-ledger` | `ci` (attests to the ledger at `127.0.0.1:8080` on ubuntu-srv), `security-scans` |
| `graphban-ci` | `ubuntu-srv-ci-1..3`, `rog-om-01-ci-1..3` | every other job in `ci.yml`, and `stale-base.yml` |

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
green suite. Checks that are still running write nothing. Only `suite_green` is written;
`scans_clean` still needs its own source.
