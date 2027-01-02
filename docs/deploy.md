# Deploy runbook

How to deploy Graphban to the self-hosted LAN box, verify the exact revision
went live, and recover when a deploy goes wrong. This is the proven path — every
step here has been run in anger.

> There is no hosted offering: every customer runs their own box, and this runbook is that
> install (`rsync` + `docker compose`). The owner's own Railway deployment
> (`cloud.graphban.dev`) is described in [deploy-railway.md](deploy-railway.md); it is not a
> customer install.
> A native launchd/systemd install (no Docker) is [native-install.md](native-install.md).
> Cutting a named CalVer that Settings → Updates can Install is [release.md](release.md).

## What runs where

- **Target:** `ubuntu-srv` (LAN `192.168.50.81`), remapped ports because the box
  already runs another Postgres and had `:8000` busy — the **server's** `.env`
  sets `DB_PORT=5433`, `API_PORT=8001`, `WEB_PORT=8080`
  (`CORS_ORIGINS=http://192.168.50.81:8080,...`, stub providers).
- **Services:** `docker compose` — `db` (pgvector), `api`, `web` (Caddy: the SPA, the `/api` proxy, and the box's HTTPS listener).
- **AI time limit:** `LLM_TIMEOUT_SECONDS` in `.env` (default 90) reaches the API. A model call that times out is asked once more, so the `web` proxy waits twice the limit plus 30 seconds (210 at the default, 390 at `180`, never under 120), and a call that hits the limit returns Graphban's own message, not a 504. There is no second setting. Recreate `api` and `web` after changing it.
  Each runs with `restart: unless-stopped`, so the stack comes back after a host
  reboot; a container you `docker compose stop` stays stopped.
- **Schema:** Alembic migrations run automatically on API startup (Postgres); the
  container comes up, migrates `0001 → head`, then serves.

## First run (local / a fresh box)

`./start.sh` brings the stack up and, on an instance with **no users yet**, provisions an
operator, a project, and one agent credential — then prints the MCP client config and
writes `~/.graphban/config.json` (chmod 600). Safe to re-run: it keys off the same
"no users" signal `seed()` uses, so a second run changes nothing.

It **refuses** in two cases, both deliberate:

- `HOSTED_MODE=true` — it mints a credential without authenticating anyone, which on a
  multi-tenant deployment is a hole, not a convenience. Invite the first operator instead.
- `SEED_ON_START=true` — seeding creates users during lifespan startup, so it would win
  the race and you would silently get the prototype dataset instead of your own project.

The password and API key are shown **once**. Keys are stored only as a hash and cannot be
recovered; if you lose them, mint a new key in Settings → API Keys.

Issuing that first credential is an authority gate, which is why it is a script an
operator runs rather than something an agent does — see PRD-14.

### Workers and `WEB_CONCURRENCY` (GRPH-1241)

The API container runs `min(4, cpu_count)` uvicorn workers by default; set `WEB_CONCURRENCY` to
override (`1` = single process). SQLite is always one worker. Single-process assumptions and
how each is handled under N workers:

- Migrations, `SEED_ON_START`, credential migration: serialised by a Postgres advisory lock; later workers find the work done.
- `_credential_retry_loop`, `_log_export_loop`: only the worker holding a second advisory lock (the leader) starts them; Postgres frees it if that worker dies and a respawned worker can claim it. Check: `credential retry loop started` appears once per boot in the logs.
- Work summary push (`box_push.push_work_summary`, GRPH-2365): any worker may take a sync, so the push holds a third advisory lock on its own connection. A sync on another worker waits for it and then computes its rows. Postgres frees the lock if the pushing worker dies.
- Rate limiter (`services/spam.py`), `rules_recommend` cache, `code_sync` org cache, `lru_cache`d providers: per-worker copies, accepted. Rate limits are per worker (up to N× the configured limit). Runtime LLM/embedder reconfiguration reaches only the serving worker until restart.
- Log-export status panel: "exporter running" means *some* worker holds the leader lock (read from `pg_locks`) with `LOG_EXPORT_SECONDS > 0`, not "this process runs the loop", so every worker reports the same state and queue depth.
- Who owns a long transaction (GRPH-2797): every background loop's transactions set `application_name` to `graphban:<loop>` (`graphban:project_sync_flush`, `graphban:judge_refresh`, `graphban:ci_pull`, ...), so `SELECT application_name, state, now() - xact_start FROM pg_stat_activity WHERE datname = current_database()` names the loop. The name is set per transaction (`SET LOCAL`); a backend with no `graphban:` name is serving a request. The memory judge refresh holds advisory lock `1242` on a connection named `graphban:judge_refresh` whose state is `idle`, never `idle in transaction`. The project-sync flush commits after every batch of at most 200 entities, so its `xact_start` is never older than one batch, and neither pass holds a transaction while it waits on the network: the flush commits before each console request and the judge refresh before each model call.
- Known limit: the leader is claimed once, at worker boot. If the leader's Postgres session drops (DB restart, failover) the lock is gone but its loops keep running and nobody re-claims; a worker started afterwards can claim it too, giving two runners until restart. Two exporters can then send the same records to the collector twice. Workers other than the old leader read `pg_locks`, so they show "not running" in that window rather than a false all-clear. Restart the API after a database failover.

Verified 2026-10-31 against an empty `pgvector/pgvector:pg16` database with `WEB_CONCURRENCY=2`:
one `Running upgrade  -> 0001` (the chain ran once, to head), one `credential retry loop started`,
one `log export loop started`, and one `background loops: not the leader` from the second worker.
With export enabled, a third process holding no lock read the panel status as `exporting` with a
numeric queue depth while the two workers ran, and `not_running` / `None` after they stopped.
`tests/test_serve_workers.py` exercises both locks against Postgres across two sessions.

### A replaced worker (GRPH-3495)

With more than one worker, a supervisor pings each one and replaces any that does not answer
within `WORKER_HEALTHCHECK_TIMEOUT_SECONDS` (default 15). Requests the old worker was serving
are lost. Before uvicorn's own `Child process [N] died`, the log says why:

```
Worker [10] did not answer the ping within 15s and was killed: reason=unresponsive exit_code=-9 age_s=212.4 rss_mb=712
Worker [13] had already exited: reason=exited exit_code=-9 age_s=340.0 rss_mb=744
```

- `reason=unresponsive`: the process was alive and silent, and the supervisor killed it (so
  `exit_code` is `-9`). Look for a machine short of CPU or memory, or a request stuck holding
  Python's global lock.
- `reason=exited`: it ended by itself. A negative `exit_code` is the signal that ended it:
  `-9` without the supervisor is usually the kernel's out-of-memory killer, `-11` a segfault.
- `age_s` is how long it had run; `rss_mb` its memory at the last answered ping (for an
  unresponsive one, at the kill). `unknown` means `/proc` could not be read.

In JSON logs the same values are in the line's `worker` object.

To measure memory and ping delay under fleet load, run `backend/scripts/worker_load.py` inside
the backend image against a disposable Postgres. Measured 2026-12-31 (3,500 tickets, 4 workers,
24 concurrent callers, 240 s): with glibc's default arenas workers grew from about 200 MB to
600-760 MB and two were replaced (17 requests lost); with `app.serve` capping arenas at 2 they
levelled off at 380-450 MB and none was.

Capping arenas does not make glibc give back what it freed. A large board read allocates
hundreds of MB and frees nearly all of it, so each worker also calls `malloc_trim` every 10
seconds (GRPH-3627). Measured 2027-01-01 with `--items 9000 --workers 2 --concurrency 4
--board-reads 6 --duration 150` (9,000 tickets):

| per worker | without the trim | with it |
| --- | --- | --- |
| peak | 806 and 961 MB | 692 and 917 MB |
| after the load ends | 730 and 939 MB | 347 and 376 MB |

Without it the 939 MB worker had 69 MB in use and 578 MB free but not returned; one
`malloc_trim` left it at 379 MB. No request was lost and no worker replaced in either run.

Plan for about **350-400 MB per worker at rest**, and up to about 900 MB for the moment a
worker is answering whole-board reads of that size. The trim does not lower that peak.

### Rate limits and `TRUSTED_HOPS` (GRPH-439, GRPH-553)

The compose stack puts **Caddy in front of uvicorn** — the same topology as the hosted
deployment. `TRUSTED_PROXY` was documented for that one and never carried here, and the cost
was quiet: `security/net.client_ip` fell back to the socket peer, which behind Caddy is the
container address for every caller. The per-IP sliding window on `/api/public/*` and on login
became a **per-deployment** one. Nothing failed; the limits fired on the wrong population.

**GRPH-553 fixed it, and the interesting part is what it did not do.** Both obvious repairs
are traps:

- Setting `TRUSTED_PROXY=true` here reads the **first** `X-Forwarded-For` hop, and
  `web/Caddyfile` *appends* (`trusted_proxies`, the equivalent of nginx's `$proxy_add_x_forwarded_for`) to whatever the
  client sent. `X-Forwarded-For: 9.9.9.9` from a browser arrives as `9.9.9.9, 172.20.0.1`, so
  the flag hands every caller its own bucket key — a rate-limit **bypass**, worse than the
  shared bucket it replaces.
- Making the proxy authoritative (overwriting `X-Forwarded-For` with the peer address) fixes compose and **breaks
  Railway**, where the same template runs behind an edge and `$remote_addr` *is* the edge, so
  overwriting collapses every hosted caller into one bucket.

So the proxy appends — one Caddyfile, appending everywhere — and the app counts hops from the
**right**, which only ever reads what a proxy actually observed:

| Where | Chain | `TRUSTED_HOPS` | The app reads |
|---|---|---|---|
| compose self-host | client → Caddy → app | `1` (set in `docker-compose.yml`) | the last hop: the peer Caddy saw, i.e. the client |
| Railway (the owner's deployment) | client → edge → Caddy → app | `2` | the second-from-last: what the edge saw |

Set it to the number of proxies in front of the app. Too high and it fails **closed** — the
header is shorter than the chain, so it falls back to the socket peer and logs that either the
request bypassed the proxy or the count is wrong. It also refuses the header entirely unless
the socket peer is on the deployment's own network, which is what stops a caller reaching the
app port directly (GRPH-478) from sending one entry and choosing its bucket.

`TRUSTED_PROXY` still works and now logs that its key is spoofable. `TRUSTED_HOPS` wins when
both are set.

## Browser push (optional)

Browser push works out of the box. On its first start the api generates a VAPID key pair and
keeps it in the database (`vapid_keys`; the private key is encrypted at rest when
`SECRET_ENCRYPTION_KEY` is set). Every later start, every worker and every upgrade reuses that
same pair, so existing browser subscriptions keep working. Open the bell panel and it offers
"Notify me in this browser". The push `sub` claim is `mailto:` the first account's email.

Browser push needs the site served over HTTPS (or opened on `localhost`): browsers expose
service workers only in a secure context. Over plain `http://` the bell says "Browser
notifications need this site on HTTPS" and shows in-app alerts only.

Set `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` and `VAPID_SUBJECT` in `.env` only to supply your
own keys or contact (Compose forwards all three to the api; restart it with
`docker compose up -d api`). With both keys set the stored pair is ignored and left alone.
Both keys are base64url strings; `VAPID_PRIVATE_KEY` may instead be the path to a PEM file
readable inside the api container. Changing the pair invalidates every existing browser
subscription: people must click "Notify me in this browser" again.

If the stored private key cannot be decrypted (for example `SECRET_ENCRYPTION_KEY` changed),
the api logs an error, starts anyway, and the bell says browser notifications are not set up.
It never replaces the stored pair on its own; restore the old key or supply your own pair.

## Deploy

```bash
scripts/deploy.sh                      # ships origin/main to the default host
scripts/deploy.sh <ref>                # ships any ref
scripts/deploy.sh --host box.local     # ships to any host over ssh
scripts/deploy.sh --local              # ships to THIS machine, no ssh hop
scripts/deploy.sh --dir /srv/graphban  # a target directory other than ~/agentledger
```

### Auto-update

Settings → This box → Updates can update the box unattended. It is **off by default**,
and unavailable on hosted instances and on a box with no apply path (no compose helper,
not a native install); the panel says which.

When on, two windows decide when. Each has days of the week, a start and an end time in
the chosen timezone (default `UTC`), and the default is **02:00–05:00 every night**. A
window may cross midnight (22:00–02:00) and belongs to the day it starts on.

- **Check window.** Once per window per day the API checks GitHub for a newer release.
  No GitHub calls happen outside the window beyond the manual Check button.
- **Install window.** Inside it, when the last check says a release is available, the
  same apply path as the Install button starts for that release. It does not start when
  an install is already running, when that release was already auto-installed (a failed
  release waits for a newer one or a manual Install), or when the window has closed.

The attempt is recorded before apply runs, because apply restarts the API. The panel
shows the next check, the last check and the last auto-update with its outcome; a failed
auto-install shows the install error. The loop wakes every `AUTO_UPDATE_TICK_SECONDS`
(default 300, `0` disables) and runs in one API worker.

### Install from Settings (compose helper)

The Updates page Install button cannot run Docker from the API container. A
**host helper** listens on a unix socket and starts `deploy.sh --local` from a
real git clone — the rsync target has no `.git`, so `deploy.sh` cannot fetch
from there.

```bash
git clone git@github.com:asc-me/graphban.git ~/graphban-src
mkdir -p ~/.graphban-apply ~/.config/systemd/user
cp ~/graphban-src/scripts/graphban-compose-host.service ~/.config/systemd/user/
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now graphban-compose-host.service
```

**Install progress.** After Install the panel polls `GET /api/platform/update-progress`
and lists the steps `deploy.sh` prints (`==>` lines), with a timer on the active one and
the latest log line. The native upgrade prints no step lines until `==> <sha> is live`,
so on that path the panel shows only the latest log line until it finishes; no compose
step is listed for it. A log section for a different tag than the one being installed is
an older attempt and is ignored. Each install starts a new section in the log with a
`=== apply <tag> <time> <epoch>` marker; only the newest section is read. The build's
container output is kept in the log too. Secret-looking values (`…TOKEN=`, `password=`,
bearer tokens) are masked. On a `!!` failure the panel stops and shows that line; it does
not wait out the 15-minute budget. While the API container is recreated at the end, the
panel says "restarting the API" and keeps polling `/health`.

Where the log lives:

| Path | Log |
|---|---|
| Compose | `deploy.log` beside the helper socket — `~/.graphban-apply/deploy.log` on the host (`/run/graphban-apply/deploy.log` in the API container) |
| Native | `upgrade.log` under the install root — `/opt/graphban/upgrade.log` |

Linger is what keeps the helper up after logout — without it, Install 202s and
nothing rebuilds. To run in the foreground instead of systemd, same binary:
`python3 ~/graphban-src/scripts/graphban_compose_host.py listen --repo
~/graphban-src --dir ~/agentledger --socket ~/.graphban-apply/apply.sock`.

The helper follows the installed cut: before each Install it fetches tags in
`--repo` and checks out the tag being installed (refusing, and logging why, if
`--repo` has local changes), so that cut's own `deploy.sh` runs. If the helper
script itself changed, it re-executes in place after starting the deploy;
`status` reports its `helper_sha`.

One-time note: a helper that predates this change cannot update itself. On such
a box run `git -C ~/graphban-src fetch --tags && git -C ~/graphban-src checkout
--detach <cut>`, then `systemctl --user restart graphban-compose-host`.

In the compose project's `.env` (the server's, never rsynced):

```
GRAPHBAN_APPLY_DIR=/home/YOU/.graphban-apply
```

Then recreate the API container so it mounts that directory at
`/run/graphban-apply`. `apply` is true only when `apply.sock` is a unix socket.
A missing helper is a disabled Install, not a green one. Hosted never applies.

`GRAPHBAN_DEPLOY_HOST` and `GRAPHBAN_DEPLOY_DIR` set the same two things, so a box you deploy
to often does not need a flag every time. `--local` is what a Mac Studio or a Linux server
running the stack on itself wants: same worktree, same verification, one fewer hop.

**Ports and the Postgres role are read from the target's `.env`**, not assumed — with
compose's own defaults (`8000`, `8080`, `agentledger`) as the fallback, so an install that
sets nothing still verifies correctly. This deployment overrides them (`API_PORT=8001`), and
the script used to hardcode that: on any other install it polled a port nothing served, and a
perfectly good deploy reported as broken.

**It syncs from a detached worktree at `../agentledger-wt-deploy`, not from your checkout.**
`rsync` ships whatever is on disk, and that stopped being a safe assumption the day agents
began working in the same clone: on 2026-08-20 a deploy was one command from shipping 17 files
and 281 lines of a fleet agent's UNCOMMITTED work to the live box, stamped `b71535f` — a sha
that described none of it. Release identity is the thing this runbook verifies, so a tree that
disagrees with its sha defeats the whole procedure.

The worktree removes both directions of that coupling: nothing can be mid-edit where nobody
works, and a deploy no longer touches the shared checkout at all. It is created on first run.
The script REFUSES if that worktree is somehow dirty rather than shipping it — anything there
means something is wrong that a deploy must not paper over.

It also ends the `GIT_SHA` trap documented in the invariants below: the sha is read from the
worktree instead of exported by hand into two separate statements, which is the step that
silently shipped `git_sha: unknown` on 2026-08-06.

Finally it VERIFIES rather than trusting: it polls `/health`, then fails unless the api and
the web bundle both report the sha it just shipped. A deploy that builds cleanly and serves
the previous revision looks identical to a successful one from the outside.

<details><summary>What it runs, if you need to do it by hand</summary>

```bash
git -C ../agentledger-wt-deploy checkout --detach origin/main
GIT_SHA=$(git -C ../agentledger-wt-deploy rev-parse --short HEAD)

# ALWAYS exclude .env and sync (see invariants).
rsync -az --delete \
  --exclude .git --exclude .env --exclude sync \
  --exclude node_modules --exclude dist --exclude __pycache__ \
  --exclude .venv --exclude .serena \
  ../agentledger-wt-deploy/ ubuntu-srv:~/agentledger/

ssh ubuntu-srv "cd ~/agentledger && GIT_SHA=$GIT_SHA docker compose up -d --build"
```

</details>

Migrations apply on API startup, so a schema change ships with the same command.

## Naming: what is frozen on a deployed box

The product rename does **not** touch anything the existing data is keyed by. On this
server the deploy path, the Postgres role, the database, and the volume all stay
`agentledger` — they predate the rename and live data is keyed by them.

> The tier-4 cosmetic sweep renamed these *in this document* while leaving the box
> untouched, so every command here pointed at a deploy directory and a Postgres role that
> do not exist — including the recovery commands, which would have failed at the worst
> possible moment. The section explaining which identifiers must never be renamed had its
> own identifiers renamed, and nothing caught it for four days.
>
> `test_infra_identity.py` now checks this document too. Freezing the values in
> `docker-compose.yml` was never enough: people follow the runbook, not the compose file.

- The volume is `agentledger_agentledger_pgdata` — `<compose-project>_<volume-key>`.
  Renaming either half orphans it and Postgres comes up empty.
- `POSTGRES_USER`/`_PASSWORD`/`_DB` are baked in at initdb. The server pins all three in
  its `.env`, so it is insulated regardless, but the compose defaults are frozen too for
  clones that never wrote one.
- `docker-compose.yml` pins `name: agentledger`, which decouples the compose project
  name from the directory name. **The repo directory is therefore safe to rename** —
  before that pin it was not, and doing so would have looked exactly like data loss.

`backend/tests/test_infra_identity.py` guards all of this against a future cosmetic sweep.

## Invariants (violating these has broken a deploy)

- **Every shipped install is held to `backend/uv.lock`** (GRPH-1615). The lock is
  what `pip-audit` scans (`scripts/scan_ci.py` exports it), so it has to be what
  runs — otherwise `scans_clean` reads a file nothing installs from. We hold the
  **install** to the lock rather than scanning the installed tree:
  `backend/scripts/lock_constraints.py write` turns the lock into a pip constraints
  file, the install runs under `-c`, and `lock_constraints.py check` fails it if any
  installed package still differs from its pin.
  - **Docker:** `backend/Dockerfile` builds with the constraints and runs
    `check --strict` (no package the lock does not name either). Drift fails the build.
  - **Native:** `scripts/graphban_host.py` install and upgrade refresh `root/venv` with
    `pip install -c <constraints> -e backend`, then `check`. A plain `pip install -e`
    keeps any dependency the venv already satisfies — a box upgraded from 2026.11.20
    kept dnspython 2.9.0 after the lock moved to 2.9.2 for a CVE. A failed check fails
    the venv refresh, and the upgrade rolls back. A release without `uv.lock` is refused.
  - **CI:** the `backend-packaging` job installs the wheel the Dockerfile's way and runs
    the same strict check.

  To move a pin, change `uv.lock` (`uv lock --upgrade-package <name>`); the next build or
  upgrade installs it.

- **`--exclude .env`** — there is no local `.env`, so a bare `rsync --delete`
  would DELETE the server's `.env`. Then compose reverts to default ports (5432
  conflicts with the box's other Postgres) **and** the persisted Postgres volume
  keeps the *old* password, so the API dies at startup with
  `password authentication failed for user "agentledger"` (exit 3; Python's
  block-buffered stdout hides the traceback). Never sync over the server `.env`.
- **`--exclude sync`** — the server's `~/agentledger/sync/` is a root-owned
  container-written mount; rsync fails `exit 23` (`mkdir ... Permission denied`)
  without this exclude.
- **Pass `GIT_SHA`** on both the local `export` and the remote `docker compose`
  so the build arg reaches the image — otherwise `/health` reports
  `git_sha: "unknown"` and you cannot tell what is running.

  It has to be **two statements**, exactly as written above. Collapsing them into
  the one-liner `GIT_SHA=$(git rev-parse --short HEAD) ssh host "... GIT_SHA=$GIT_SHA ..."`
  looks equivalent and is not: the shell expands `$GIT_SHA` inside the quotes
  *before* applying the prefix assignment, so the remote receives an empty value.
  The build succeeds, the deploy looks clean, and release identity is silently
  lost — done exactly this way on 2026-08-06.

- **`git pull` first.** A deploy from a stale tree does not fail. It rsyncs the same
  bytes it sent last time, every Docker layer hits the cache, the containers restart
  cleanly, and the box keeps serving the previous revision. Done exactly this way on
  2026-08-15, one step after being warned about it in the same session.

  **What it looks like** — the tells are in the build output, and both are easy to
  read past:

  ```
  #20 [web stage-1 4/4] RUN echo "99504cf" > .../version.txt   CACHED
  #28 [api 7/7] RUN python /opt/lock/lock_constraints.py write uv.lock ...  CACHED
  ```

  That `echo` bakes the revision into the image. Seeing it `CACHED` **printing the
  sha you already had** means the build arg never changed, which means the source
  never changed. A real deploy rebuilds `COPY app ./app` and re-runs `pip install`;
  if those are cached, nothing shipped.

  This is the same failure as the `GIT_SHA` one-liner above, one step earlier: there,
  release identity is lost; here, release identity is *accurate about the wrong
  revision*. And it is the more dangerous of the two, because `git_sha: "unknown"`
  announces itself while `git_sha: "<the sha from last week>"` is indistinguishable
  from "already up to date" unless you know what you expected it to say. That is why
  Verify compares against `origin/main` rather than against your own `HEAD` — a check
  that compares the deploy to itself cannot catch this.

## Verify (release identity)

`/health` reports the exact running revision — always check it after a deploy. On a
self-hosted box the check is the box's own `/health`:

```bash
# your box
ssh ubuntu-srv 'curl -s http://localhost:8001/health'

# the owner's Railway deployment only (deploy-railway.md) — no ssh there, so the public
# endpoint IS that deployment's check (GRPH-426). Not a step of a customer install.
curl -s https://cloud.graphban.dev/health

# {"status":"ok","service":"graphban-api","version":"YYYY.MM.N","git_sha":"<sha>","db":"ok"}
```

Or run the whole smoke suite against your box, which checks this and more:

```bash
scripts/smoke-deployment.sh            # your box: defaults to the compose stack's API
# the owner's Railway deployment only:
scripts/smoke-deployment.sh https://cloud.graphban.dev
```

**`git_sha: "unknown"` is a FAILED verification, not a quiet default.** It is the sentinel the
API returns when it could not find out — no revision baked in at build time and none supplied
by the platform — so the deploy cannot be compared against `origin/main` at all. The smoke
script fails on it for that reason. On Railway nothing needs setting for this to work
(`RAILWAY_GIT_COMMIT_SHA` is injected and read directly); see
[deploy-railway.md](deploy-railway.md).

- `git_sha` must match **`git rev-parse --short origin/main`**, not merely "what you
  deployed". Checking it against your own `HEAD` compares the deploy to itself and
  passes for whatever you shipped — including the revision you shipped last time.
  See the stale-tree invariant below.
- `db: "ok"` confirms the API reached Postgres (readiness). `status` is `degraded`
  if the DB is unreachable — the API still answers 200 (liveness), so the
  container healthcheck tracks the process, not a DB blip.
- `db_collation.state: "mismatch"` means the database's text indexes were built under a
  different system sort order. `status` stays `ok`; the repair is
  [Collation version mismatch](#collation-version-mismatch) below. `unknown` means the check
  could not compare the versions, not that they agree.
- The web bundle's revision is at `http://localhost:8080/version.txt` on the self-host, and
  at `https://<web-domain>/version.txt` on Railway — the two services deploy separately, so
  an API on the new revision does not mean the bundle is.

Confirm the migration chain landed:

```bash
# self-host
ssh ubuntu-srv 'cd ~/agentledger && docker compose exec -T db \
  psql -U agentledger -d agentledger -tc "SELECT version_num FROM alembic_version;"'
```

**This one does not cover the owner's Railway deployment**, said out loud rather than left to be
discovered at 3am: there is no `ssh` and no `docker compose` there. Use `railway connect
Postgres` (or the database's own console) and run the same `SELECT`. The migrations
themselves do run — the API applies them at startup on both instances — so what this check
tells you is *which* revision landed, which is exactly what you cannot infer from a deploy
platform reporting SUCCESS.

**Post-deploy note:** for the first few seconds after restart the API is warming;
an MCP/REST call may transient-fail once with an `internal` error whose hint says
"safe to retry once" — it is. Retrying succeeds.

## Recover

- **Server `.env` was clobbered / wrong ports:** recreate `~/agentledger/.env`
  with the remapped ports (`DB_PORT=5433 API_PORT=8001 WEB_PORT=8080` + the CORS
  origins and `POSTGRES_PASSWORD`) **before** `up`.
- **Postgres password mismatch** (volume kept an old password): reset it over the
  local socket (no password needed there), non-destructive:
  ```bash
  ssh ubuntu-srv 'cd ~/agentledger && docker compose exec -T db \
    psql -U agentledger -d agentledger -c "ALTER USER agentledger WITH PASSWORD '\''agentledger'\'';"'
  ```
- **Silent API crash at startup:** stdout is block-buffered, so reproduce with the
  traceback visible:
  ```bash
  ssh ubuntu-srv 'cd ~/agentledger && docker compose run --rm -e PYTHONUNBUFFERED=1 \
    --no-deps api python -c "import app.main"'
  ```

### Collation version mismatch

`/health` reports this when the operating system under Postgres sorts text by a different
version of its rules than the one the database was created with:

```json
"db_collation": {"state": "mismatch", "database_version": "2.36", "system_version": "2.41"}
```

`psql` prints the same thing as a warning on every connection. It happens when the Postgres
image moves to a newer base system under an existing volume (`docker-compose.yml` uses the
floating tag `pgvector/pgvector:pg16`), or when a native host upgrades its operating system.
Postgres does not rebuild its text indexes when this happens. If the new order differs for a
stored value, a lookup can miss a row and a unique index can accept a duplicate.

Graphban only reports it. Repair it by hand, in this order. The commands use the default
database name and user; on a native install, run the same SQL with `psql` against your
`DATABASE_URL`.

1. **Stop the API and back up.** `REINDEX` locks each table as it goes, so do this in a quiet
   window. Check that the dump lists before you continue.

   ```bash
   docker compose stop api
   docker compose exec -T db pg_dump -U agentledger -d agentledger -Fc > graphban-pre-reindex.dump
   docker compose exec -T db pg_restore --list < graphban-pre-reindex.dump
   ```

2. **Rebuild every index** under the current sort order:

   ```bash
   docker compose exec -T db psql -U agentledger -d agentledger -c "REINDEX DATABASE agentledger;"
   ```

   `could not create unique index` means duplicates got in while the index was wrong. The
   error names the key. Resolve those rows, then run the command again. Do not go on to step 3
   until it finishes without an error.

3. **Record the new version**, only after step 2 succeeded:

   ```bash
   docker compose exec -T db psql -U agentledger -d agentledger \
     -c "ALTER DATABASE agentledger REFRESH COLLATION VERSION;"
   docker compose start api
   ```

   `/health` then reports `"db_collation": {"state": "match"}`.

**Never run step 3 alone.** `REFRESH COLLATION VERSION` rebuilds nothing. It only overwrites
the recorded version, so the warning and the `/health` mismatch go away while the indexes stay
in the old order, and nothing is left to say that they need a rebuild.

## Rollback

Deploys are just a git revision + a rebuild, so rolling back is redeploying an
earlier one:

```bash
git checkout <previous-good-sha>
export GIT_SHA=$(git rev-parse --short HEAD)
rsync ... ubuntu-srv:~/agentledger/          # same excludes as above
ssh ubuntu-srv "cd ~/agentledger && GIT_SHA=$GIT_SHA docker compose up -d --build"
# verify /health git_sha now shows the rollback target
```

A **backward-incompatible migration** is the one thing a code rollback doesn't
undo — the DB stays migrated. Prefer additive, backward-compatible migrations so a
code rollback is always safe; if a destructive migration must ship, snapshot the
volume first (`docker compose exec db pg_dump ...`).

## The owner's Railway deployment

Moved to **[deploy-railway.md](deploy-railway.md)** — services, required variables, the
pgvector requirement, the first-operator bootstrap, observability, and the scaling policy.

Kept as one document rather than summarised here: a summary of a variable table is a second
variable table, and the two drift (GRPH-424, GRPH-528). Everything in this file — build,
release identity, invariants, recover, rollback — applies to Railway as well.

## Code-graph sync (local → cloud) — the `graphban` CLI

> Renamed from `agentledger` (AL-262/AL-263). **Both console scripts work and the old one
> is kept indefinitely**, so any command already in a runbook keeps running. Config is now
> written to `~/.graphban/config.json` and read from there first, falling back to
> `~/.agentledger/config.json`; override with `GRAPHBAN_CONFIG` (or the older
> `AGENTLEDGER_CONFIG`). Newly minted keys start `gb_sk_`; existing `al_sk_` keys keep
> working and never need re-issuing.

A linked local instance builds its code graph on-box and pushes the *result* to a
cloud tenant (the AL-134 hybrid). The `graphban` console script drives that sync
directly against the instance database, so run it where `DATABASE_URL` points at your
instance — inside the backend container is simplest:

```bash
# Link once. Records the link in BOTH places (AL-281): `~/.graphban/config.json`
# (chmod 600; override via GRAPHBAN_CONFIG) is what the CLI's own commands read, and
# the `sync_link` row is what everything server-side reads. The DB write is required —
# run this where DATABASE_URL points at the instance, or the command exits non-zero
# rather than reporting a link the server can't see.
docker compose exec backend graphban link \
  --cloud-url https://graphban-console-console-production-ascme-labs.unkey.app --api-key gb_sk_… --project core

docker compose exec backend graphban status   # link + last-synced state
docker compose exec backend graphban sync      # incremental push (only changed paths ship)
docker compose exec backend graphban purge --yes   # delete this project's graph from the cloud
```

Air-gapped / no direct connection? Move the graph as a portable, vector-free bundle
(the receiver re-embeds on import):

```bash
docker compose exec backend graphban export --project core --out graph.json
docker compose exec backend graphban import --in graph.json --prune
```

`sync` is incremental and resumable (content-hash manifest per path). The privacy
toggle (`sync_graph=false`) skips that project's code graph only. The box still
posts its org view — rule state, counts, adoption, and effect — for every project
on the box. The push respects the same server-side tenant boundary as the API —
the cloud stamps `org_id` from the credential, never the payload.


## HTTPS port and the Caddy front end (GRPH-1635)

See [https.md](https.md) for the tiers, device trust and the redirect rule.

The `web` image runs **Caddy**, not nginx. It carries over what the nginx front end did: the SPA
with history fallback, the `/api` and `/health` proxy to `API_UPSTREAM` (re-resolved on each
connection, so a redeployed backend is followed), `/version.txt`, and `X-Forwarded-For` appended
so `TRUSTED_HOPS=1` still reads the real client.

- **HTTP is unchanged.** It stays on `${WEB_PORT:-8080}`; an existing install upgraded to this
  image still answers on its old URL with the same SPA, `/api` and `/version.txt`.
- **HTTPS** listens on its own port, `${WEB_HTTPS_PORT:-8443}`. It serves the box certificate the
  API's certificate authority writes (`TLS_DIR`, the shared `box_tls` volume) and asks the API's
  `/api/https/ask` before issuing for any other name. Until the certificate exists the container
  serves HTTP only; when `box.crt`/`box.key` appear or change the entrypoint reloads Caddy through
  its admin API, with no container restart.
- The Caddy **admin API** listens on `localhost:2019` inside the container and is not published.
- **HTTP is redirected to HTTPS only when the API says so**: set `REDIRECT_CHECK_URI` to an API
  path that answers 2xx to serve over http, or a 3xx to the box address (never the request's
  Host). The default is `/api/https/redirect-check` (GRPH-1637): the API redirects only while an
  uploaded or Let's Encrypt certificate is active and the operator's redirect switch is on. Set
  `REDIRECT_CHECK_URI=` (empty) to never redirect.
- **Bring your own certificate / Let's Encrypt** (GRPH-1637): an uploaded chain and key are
  written to `box.crt`/`box.key` and served after a Caddy reload, no restart; the key is stored
  encrypted and never returned. A Let's Encrypt request writes `acme/le.caddy` into the TLS
  directory, which the Caddyfile imports; Caddy's ACME issues and renews it, so the domain must
  reach this box on ports 80/443 for the challenge (publish them on the web container).
- **Hosted** (`HOSTED_MODE=true`, Railway) keeps HTTP-only behind the platform's TLS: no HTTPS
  listener and no redirect. `PORT` and `API_UPSTREAM` behave as before.

`web/verify-upstream-reresolution.sh` rebuilds the image and proves the re-resolution claim.
