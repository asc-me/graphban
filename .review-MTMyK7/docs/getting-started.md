# Getting started

## Try it on a repo (one command)

Two tools, then one command, at a terminal, inside the repo:

```bash
uv tool install graphban-cli && uv tool install graphban-fleet
# no `gban server install` needed first: with no server, the adopt offers it
cd ~/code/your-repo
gban adopt                   # guided: offers a server, signs you in, plans, asks before it applies
```

On a terminal `gban adopt` asks before each thing it would do. With no server configured and
none installed on this computer it asks `Install a Graphban server on this computer now?
[y/N]` and, on a yes, runs `gban server install` (below) for you — the sign-up URL, the wait
for pairing and all. With no session it pairs this computer. Then it prints the plan — every
file, home-config entry, service and rule it would touch — and asks `Apply these changes?
[y/N]`; a yes is exactly `gban adopt --apply`, anything else writes nothing. If the install
does not finish, the adopt stops with nothing written; run `gban adopt` again to resume.

Without a terminal (a script, a pipe) nothing is asked, and the two steps are explicit:

```bash
gban server install          # Docker on this computer; opens the web app for your first account
cd ~/code/your-repo
gban adopt                   # the plan: every file, home-config entry and service it would touch
gban adopt --apply           # make those changes, snapshotted first in one manifest
```

`--json` never prompts; `--yes` answers yes to every question.

`gban server install` needs Docker, git and access to GitHub; it publishes the ports on
127.0.0.1 only. The adopt finds the repo's project on the server, or plans one named after
the directory that `--apply` creates. Run inside a checkout, `server install` runs no
`gban setup` on it: once the server is up and you are signed in, it hands the checkout to
`gban adopt` and prints the plan, so every change the repo gets goes through the adopt's
manifest. Run elsewhere, it ends by naming the next step, `cd <your repo> && gban adopt`.

`gban adopt` writes nothing until `--apply`. The apply records each repo file it writes,
each `.gitignore` line, each `~/.claude.json` / `~/.grok/config.toml` / `~/.codex/config.toml`
entry, each service and the credential it mints in `.graphban/adopt/<UTC time>/manifest.json`.

Several repositories at once, from the directory that holds them (or from inside one):

```bash
gban adopt --all             # one plan: a row per git checkout here, in it or beside it — use, unarchive, create or skipped
gban adopt --all --apply     # adopts each in turn, each with its own manifest in that repo's .graphban/adopt/
```

Each checkout is resolved as a single `gban adopt` would resolve it (git remote, then
directory name, then an archived match, else a new project named after the directory). One
already adopted is listed as skipped; an ambiguous one is refused and named. The server offer,
the sign-in, the supervisor and the harness bridge happen once for the batch. One checkout
failing does not stop the others: the summary says how many of how many were adopted, names
each failure, and exits non-zero. Because each repo has its own manifest, `gban adopt --undo`
in one repo reverses that repo alone. After a single `gban adopt --apply`, when unadopted
checkouts sit beside it, the adopt says so and names `gban adopt --all`.

To back out:

```bash
gban adopt --undo            # shows what the undo restores, deletes and leaves; on a terminal asks "Undo these changes? [y/N]"
gban adopt --undo --apply    # restores the repo and home config from the manifest without asking; the server project is kept
gban server uninstall        # stops and removes the server; the database is kept unless --delete-data
```

Like `gban adopt`, `--undo` alone changes nothing: it lists each repo file it would restore
or delete, each home entry it would restore or remove, each service it would uninstall, the
credential it would revoke and what happens to the project. Without a terminal it only
previews; `--undo --apply` (or `--yes`) undoes. A file you changed since the adopt is left
alone and named, with the hash the adopt wrote and the one it has now. `--undo --delete-project` also
archives the server project, after a confirmation; `gban adopt` here again brings it back. To run Graphban another way — Docker
Compose from a clone, a native service, or a deployment — see [Run it from a clone](#run-it-from-a-clone-docker-compose) below and
[Native install](native-install.md).

## Run it from a clone (Docker Compose)

```bash
sed "s|^JWT_SECRET=.*|JWT_SECRET=$(openssl rand -hex 32)|" .env.example > .env   # sets your own secret
docker compose up --build
```

The stack is **Postgres (pgvector) + FastAPI + an nginx-served SPA**. On first boot the API
enables the `vector` extension and runs Alembic migrations. The database starts **empty**.

To run a team server on a Mac or a Linux box **without Docker**, see
[Native install](native-install.md). Compose stays the default.

| Surface | URL |
| --- | --- |
| Web app | http://localhost:8080 |
| API | http://localhost:8000 (`/health`, OpenAPI at `/docs`) |
| Public feedback widget | http://localhost:8080/embed/feedback |
| Public roadmap | http://localhost:8080/embed/roadmap |

## Forgot the password?

Without email set up (`SMTP_HOST` unset) no reset link is ever sent; the sign-in page says
so. Anyone with a terminal on the server can set a password directly:

```bash
docker compose exec api graphban admin reset-password --email you@example.com --generate
```

`--generate` prints a new password once; omit it to be prompted, or pass `--password`. Every
existing session of that account is signed out. `./start.sh` prints this command when run
on an already set-up server.

## First run — create your account

Open the web app and, on the sign-in screen, choose **Create an account**. Register with a
name, handle, email, and password. Use an email address that can receive mail: a reserved
placeholder domain (`example.com`/`.net`/`.org`, or a `.example`, `.test`, `.invalid` or
`.localhost` address) is refused, because password resets, invites and alerts could never
reach it. A local demo can turn the check off with `ALLOW_PLACEHOLDER_EMAILS=true`
([configuration](configuration.md)). A new account lands in the **Quick start** dialog:

0. **Where is Graphban running?** *(self-host only)* — on the computer you code on, or on a
   dedicated server (with its address). The dialog pre-selects an answer from the address you
   opened it at and says so; you can change it. "Reachable from this browser" proves only that
   the browser can reach the server, not your dev machine.
1. **Project** — name a project (tag and accent are under Advanced), or confirm the one that
   already exists, and tick **This is the workspace I want agents writing to**. That tick is
   the same human confirmation `setup_project` asks agents to wait for.
2. **Model** — stay **Offline** (the stub: chat is canned and nothing is graded; staying
   offline is recorded as your decision), point at **Ollama**, or paste a **Claude** key.
   Set `SECRET_ENCRYPTION_KEY` before pasting a key, or it is stored unencrypted.
   If this server can reach **Claude Code** or the **Grok CLI** on its own host, each also
   shows here as **Local · Claude Code** / **Local · Grok CLI**. It needs no API key and no
   Ollama, and choosing it stores a local-harness credential in one click. A harness that is
   installed but not signed in, or whose bridge isn't running, is listed greyed out with its
   reason and the command that fixes it (for example `gban harness serve`). Harnesses appear
   only after `gban setup` (step ③) has reported this computer with the harness bridge running.
   So on a fresh install, step ② says so, and step ③ leads you back to ② once one is reported.
4. **First job** — a prompt to paste into your agent, and live counts of code nodes, memories
   and items as it works. You don't have to wait for them.

Step ③, connecting your agent, is in the dialog: it shows the pairing code to approve and the
command to run. [Talk to it as an agent](#talk-to-it-as-an-agent-mcp) below has the rest.

A step shows ✓ only when the server can show it: clicking **Next** never ticks anything, and a
check that could not run shows **?** with its reason. **Finish later** (or Esc) closes the
dialog and leaves a **Finish setup n/N** chip in the top bar that reopens it on its list of sections.
**Finish** is always available, lists anything still open, and clears the chip.
Accounts that existed before the quick start shipped are treated as finished. Add more projects
later from the switcher at the top of the left nav.

Ports and credentials are configurable via `.env` — see [Configuration](configuration.md).

## Optional: load the demo dataset

To explore a fully-populated app instead of starting empty, set `SEED_ON_START=true` in `.env`
**before the first `docker compose up`** (seeding only runs on an empty database). It loads a
dataset mirroring the design prototype:

- 3 projects (Core Platform, Web App, Infra), 4 users with roles/memberships.
- 9 tracker items across all six states (with tags, effort, PR metadata).
- 5 requests, 5 memory shards, a typed link graph, a roadmap, PRDs with version history.
- Seeded MCP call counts and a platform config (offline stub provider; GitHub shown connected).

The seeded users share the password `graphban` (e.g. sign in as `alex@ascme-labs.com`) —
change it for any real deployment. To clear demo data later, set `SEED_ON_START=false` and
either truncate the tables or run `docker compose down -v` to reset the volume, then sign up
fresh.

## A guided tour

The quick start's Finish offers **Take the 2-minute tour**: coach marks on the real nav
(Dashboard, Tracker, Specs, the Agent sidebar, Memory review, Code graph, Fleet, Activity) that
open each view as they go. A stop whose nav entry isn't shown is skipped, and a stop on an
empty view says so instead of showing sample data. Esc leaves it at any point. The longer
walk-through below covers the same ground at your own pace.

1. **Dashboard** (`/home`, where `/` lands on self-host) — project health. The **Tracker**
   is under Plan. Board is the default layout; List is the other. → [Tracker](tracker.md)
2. **Agent sidebar** (right, toggle with **Agent**) — semantic **Memory** search and a
   streaming **Chat** grounded in project state + memory. → [Memory & chat](memory-and-chat.md)
3. **Requests** — the triage queue. The public form that feeds it lives at
   `/embed/feedback`. → [Requests & feedback](requests-and-feedback.md)
4. **PRDs** — open one to see the split markdown editor, live preview, version diff, and AI
   commands. → [PRDs](prds.md)
5. **Roadmap** is under Plan. **Links, Code graph, and Stack** are under Build. On self-host
   the MCP catalog is **Settings → Project → MCP** (`/mcp-tools` redirects there); on the
   hosted service it is also a Build page.
6. **Settings** (bottom of the nav) — switch the AI provider, connect integrations, manage
   members and API keys. → [Settings & profile](settings.md)

## Sign in to a cloud org (optional)

Linking is a sign-in, not a key. In a terminal on the box:

```bash
graphban link --cloud-url <console>
# Open <console>/link and enter ABCD-EFGH. Expires in 10 minutes.
```

Open that address, enter the code and approve. The command then prints the org and your
email and asks which local projects to sync. Scripts can skip the prompt with
`--project LOCAL=CLOUD` (repeatable), e.g. `--project core=CORE`.

Signing in again keeps the projects you already mapped: each prompt offers the current
cloud project, a blank answer keeps it and `-` makes the project local only. `--project`
changes only the projects it names, and a local project that does not exist is refused
before the sign-in starts.

It exits **0** when approved, **1** when the console refuses (the reason is printed and
nothing is stored), and **2** when the console cannot be reached (`UNKNOWN could not reach
<console>: …`, nothing stored). `graphban sync` then pushes each mapped project and prints one
line per project: done with counts, refused with the reason, or unknown with the reason. It
exits non-zero if any project was refused or unknown. The same flow is in the app under
Settings.

## Talk to it as an agent (MCP)

1. In **Settings → API Keys**, create a key and copy it (shown once).
2. Call the MCP endpoint:

```bash
curl -s http://localhost:8000/api/mcp \
  -H "X-API-Key: gb_sk_..." -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"create_item","arguments":{"title":"From an agent","effort":2}}}'
```

The item appears immediately in the Tracker. → [MCP tools](mcp.md)

## Turn on a real LLM (optional)

By default all AI runs on an offline **stub**. To use a real model, open **Settings → AI
Providers** and pick **Local (Ollama)** or **Cloud (Claude)**, or set `CHAT_PROVIDER` in the
environment. → [AI providers](ai-providers.md)

## Develop locally (without Docker)

See [Development](development.md) for backend (`uvicorn` + `pytest`) and frontend
(`pnpm dev` + `vitest`) workflows.
