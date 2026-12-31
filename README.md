# Graphban

**Agent memory. Linear execution.**

An agent-native dev tool: a skinny **linear tracker** + persistent **agent memory**
(pgvector semantic search) + feature/bug **request triage** + a **PRD editor**, with
native **MCP tools** so agents read and write project context through the *same code
path* as the web app.

**Local-Docker-first.** The whole product runs offline on your own computer — no
API keys, no external services required. Start with the two-command trial below. Cloud/local LLM providers and integrations are
opt-in. The hosted multi-tenant service is a separate deployment
([docs/deploy-railway.md](docs/deploy-railway.md)).

> Built from the `Graphban.dc.html` design prototype. Design tokens (dark-only, lime
> `#c6f24e` / purple `#a78bfa`, IBM Plex) and the optional demo dataset mirror the prototype.
> **Full documentation is in [`docs/`](docs/README.md)** — product overview, per-feature
> guides, architecture, API reference, and the phase-by-phase implementation plan.
> Coding agents (and contributors) start at [`AGENTS.md`](AGENTS.md) — operating loop,
> invariants, and per-task-class checklists.

## Try it on a repo

Two tools, then two commands: one puts a server on this computer, one moves a repo onto it.

```bash
uv tool install graphban-cli && uv tool install graphban-fleet
gban server install          # Docker on this computer; opens the web app for your first account
cd ~/code/your-repo
gban adopt                   # the plan: every file, home-config entry and service it would touch
gban adopt --apply           # make those changes, snapshotted first in one manifest
```

`gban server install` needs Docker, git and access to GitHub; it publishes the ports on
127.0.0.1 only. The adopt finds the repo's project on the server, or plans one named after
the directory that `--apply` creates. Run inside a checkout, `server install` runs no
`gban setup` on it: once the server is up and you are signed in, it hands the checkout to
`gban adopt` and prints the plan, so every change the repo gets goes through the adopt's
manifest. Run elsewhere, it ends by naming the next step, `cd <your repo> && gban adopt`.

`gban adopt` writes nothing until `--apply`. The apply records each repo file it writes,
each `.gitignore` line, each `~/.claude.json` / `~/.grok/config.toml` / `~/.codex/config.toml`
entry, each service and the credential it mints in `.graphban/adopt/<UTC time>/manifest.json`.

To back out:

```bash
gban adopt --undo            # restores the repo and home config from the manifest; the server project is kept
gban server uninstall        # stops and removes the server; the database is kept unless --delete-data
```

A file you changed since the adopt is left alone and named. `--undo --delete-project` also
deletes the server project, after a confirmation. To run Graphban another way — Docker
Compose from a clone, a native service, or a deployment — see the options below.

## What's built

Nav areas: Tracker, Requests, Triage, Links, Code, Stack, Rules, Roadmap, Fleet, Outposts, Harness,
Activity, Live, Memory, Lessons, PRDs, Feedback Kit, and Settings. Per-feature guides are listed in
[docs/README.md](docs/README.md).

| Area | Included |
| --- | --- |
| **Tracker** | **Board** is the default layout, **List** the other · 6 states · drag-reorder · inline status · detail panel · quick filters |
| **Agent / Memory** | Memory shards, **semantic search** (pgvector), re-embed on edit, import/export, **auto-extraction** of lessons on `done`, **streaming** agent chat (SSE) |
| **Requests** | Triage queue · votes · link-to-item · **public embeddable feedback form** + **auto-duplicate detection** |
| **PRDs** | List + editor with **live markdown preview**, version history + **diff**, AI commands (expand / risks / summarize), item links |
| **Links** | Interactive force-directed graph of typed relationships (dependency / code / semantic / tag) |
| **Dashboard** | KPI tiles, status distribution, request breakdown, recent activity |
| **Roadmap** | MVP → Post-MVP → Later with progress; shareable read-only public link |
| **MCP catalog** | Per-tool call metering, params, and descriptions. Self-host opens it at Settings → Project → MCP (`/mcp-tools` redirects there). The catalog is [docs/mcp.md](docs/mcp.md) |
| **Feedback Kit** | Themeable embeddable widget generator (accent / radius / types) with live preview + copy-paste snippet |
| **Settings / Profile** | AI provider switch, GitHub/Drive connection config, project config, members, API keys; profile + project access |
| **MCP** | JSON-RPC at `POST /api/mcp`, the same service layer as the UI. Tool names and the live count live in [docs/mcp.md](docs/mcp.md) |
| **Auth** | JWT login (users/roles/memberships) + scoped API keys for agents |
| **Integrations** | Inbound **GitHub issues webhook** → tracker items (live); GitHub/Drive connection config |

## Install options

Beyond the trial above (`gban server install`, which deploys the released stack with Docker),
four ways to run it. Compose is the default of these; the others are not replacements for it.

| | Use when | Starts |
| --- | --- | --- |
| **Docker Compose** | Default. A laptop, or any box that already runs Docker. | `docker compose up --build` |
| **Native service** | A team server on a Mac or a Linux box, no Docker VM. launchd / systemd. | `python3 scripts/graphban_host.py install` |
| **Dev processes** | Hacking on this repo. | `uvicorn` + `pnpm dev` |
| **Self-host / Railway** | An existing deployment. | [docs/deploy.md](docs/deploy.md) · [docs/deploy-railway.md](docs/deploy-railway.md) · [docs/release.md](docs/release.md) |

There is no `.app`. A menu-bar wrapper around a headless team server is a worse version of
a system service. Native means a LaunchDaemon or a systemd unit.

### Docker Compose (default)

```bash
sed "s|^JWT_SECRET=.*|JWT_SECRET=$(openssl rand -hex 32)|" .env.example > .env   # sets your own secret
docker compose up --build
```

- Web app → http://localhost:8080
- API → http://localhost:8000  (`/health`, OpenAPI at `/docs`)
- Public roadmap → http://localhost:8080/embed/roadmap
- Embeddable feedback widget → http://localhost:8080/embed/feedback

On first boot the API creates the pgvector extension and runs Alembic migrations; the database
starts **empty**. Open the web app, **Create an account**, then **Create your first project**.

To explore a populated app instead, set `SEED_ON_START=true` before the first `docker compose
up` — it loads a demo dataset (9 items, 5 requests, 5 memory shards, 3 PRDs with history, a
typed link graph, a roadmap, MCP call counts, and platform config; seeded users share the
password `graphban`). See [Getting started](docs/getting-started.md).

### Native service (macOS / Linux, no Docker)

A team server on hardware you own — typically a Mac Studio or a spare Linux box. Postgres
with `pgvector` is required and verified, never installed.

```bash
# backend/.env must already exist, with DATABASE_URL and a JWT_SECRET you have recorded.
# The installer will not generate a secret.
python3 scripts/graphban_host.py install --root /opt/graphban --from .
```

One process: the API serves the SPA when `web/dist` is present. Upgrade and uninstall:

```bash
python3 scripts/graphban_host.py upgrade --root /opt/graphban --release ./new --sha <rev>
python3 scripts/graphban_host.py uninstall --root /opt/graphban   # never drops the database
```

Full layout, user-domain vs privileged, and what has been walked:
**[Native install](docs/native-install.md)**.

## AI providers (F1)

Every AI capability sits behind a provider interface. The **default is a deterministic,
offline stub** so nothing external is needed. Switch the **chat / extraction** provider
live from **Settings → AI Providers**, or via env:

| | Chat / extraction | Embeddings |
| --- | --- | --- |
| **stub** (default) | deterministic, offline | deterministic hashed vector |
| **local** | Ollama (`llama3.1`) | Ollama (`nomic-embed-text`) |
| **cloud** | Anthropic Claude (`claude-opus-4-8`) | OpenAI-compatible `/v1/embeddings` |

`CHAT_PROVIDER` switches live (chat + auto-extraction + streaming). `EMBED_PROVIDER` is a
**deploy-time** setting — changing it changes the vector dimension, so set `EMBED_DIM` to
match (nomic-embed-text=768, bge-m3=1024, OpenAI text-embedding-3-small=1536). The pgvector
columns follow `EMBED_DIM` automatically on migrate (migration 0019), which **drops existing
embeddings** — so after changing the dimension, `POST /api/memory/backfill` to re-embed all
shards and code nodes with the new provider. See `.env.example`. The `anthropic` SDK is an
optional `cloud` pip extra (lazily imported); stub and Ollama need no extra dependency.

## Using the MCP tools

Issue a scoped API key (Settings → API Keys, or `POST /api/api-keys`), then call the MCP
endpoint over JSON-RPC 2.0:

```bash
curl -s http://localhost:8000/api/mcp \
  -H "X-API-Key: gb_sk_..." -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call",
       "params":{"name":"create_item","arguments":{"title":"From an agent","effort":2}}}'
```

`tools/list` returns the tools this key can call — the 35-tool core manifest for a default
read+write key, or 18 read tools for a read-only key (the manifest is scope- and tier-gated to
keep it lean). Every call is metered and shows up in the MCP catalog (Settings → Project → MCP on self-host). The created item appears immediately in the web Tracker — agents and the UI share
one service layer.

## Embeddable widgets & webhooks

- **Feedback widget** — `GET /embed/feedback?accent=…&radius=…&types=bug,feature` (public,
  themeable, live duplicate detection). Configure + copy the iframe snippet in **Feedback Kit**.
- **Public roadmap** — `GET /embed/roadmap` (read-only). "Copy public link" in the Roadmap view.
- **GitHub issues webhook** — `POST /api/public/github/webhook` turns opened issues into
  tracker items (rate-limited). The HMAC signature is checked when `GITHUB_WEBHOOK_SECRET` is set; an empty
  secret accepts unsigned payloads.

## Local development (without Docker)

**Backend**
```bash
cd backend
uv venv --python 3.12 .venv && source .venv/bin/activate
uv pip install -e ".[dev]"
export DATABASE_URL="sqlite:///./dev.db"     # zero-infra; create_all + seed on boot
# …or Postgres (runs Alembic migrations):
# export DATABASE_URL="postgresql+psycopg://agentledger:agentledger@localhost:5432/agentledger"
uvicorn app.main:app --reload
pytest            # full backend suite
```

**Frontend**
```bash
cd web
pnpm install
pnpm dev          # http://localhost:5173, proxies /api -> :8000
pnpm test         # vitest
pnpm typecheck
```

## Deploying

Two services from one repo — the API (`backend/`) and a Caddy-served SPA (`web/`), each with
its own `railway.json`. The general runbook is **[docs/deploy.md](docs/deploy.md)** (build,
release identity, invariants, recover, rollback); Railway specifics live in
**[docs/deploy-railway.md](docs/deploy-railway.md)**. A native launchd/systemd install (no
Docker) is **[docs/native-install.md](docs/native-install.md)** — different path, same
release-identity check.

**Postgres must have the `vector` extension.** Migration `0001_initial` opens with
`CREATE EXTENSION IF NOT EXISTS vector`, migrations run on API startup, and Railway's stock
Postgres plugin does not ship it — so a plain Postgres restart-loops before serving anything.
Provision the pgvector image (`pgvector/pgvector:pg16` is the pairing CI uses). This is
invisible locally: SQLite dev uses `create_all` and never runs a migration.

Verify a deployment from outside, after every deploy rather than once:

```bash
scripts/smoke-deployment.sh https://your-domain
```

It checks reachability and release identity (a Railway deploy can report SUCCESS while
serving the previous image), the embed page's cross-origin framing headers, that the public
surface is rate limited, and that the MCP endpoint refuses anonymous callers. Exercising
`create_item`/`search_items` needs `GRAPHBAN_API_KEY` and is opt-in, because those write real
rows.

## Schema migrations

Postgres schema is owned by **Alembic** (`backend/alembic/`). Migrations run automatically
on API startup; SQLite (tests / zero-infra dev) uses `create_all`. Evolve the schema with:

```bash
cd backend && alembic revision --autogenerate -m "describe change" && alembic upgrade head
```

## Testing

- **Backend**: `cd backend && pytest` — covers auth + authz, items/reorder, memory search,
  all MCP tools + metering + error taxonomy, requests + public feedback + dedup, PRDs + versions + AI,
  dashboard/roadmap/links, platform provider switch, GitHub webhook. Runs on SQLite offline; CI also runs it on Postgres+pgvector.
- **Frontend**: `cd web && pnpm test` — Vitest + Testing Library (tracker interactions,
  memory search, feedback dedup, markdown/diff).

## Layout

```
backend/   FastAPI app; services shared by REST + MCP; provider abstraction; Alembic; tests
web/       Vite + React 19 + TS SPA; Tailwind v4 tokens; TanStack Query; shadcn-style UI
docker-compose.yml   postgres(pgvector) + api + web
scripts/graphban_host.py   native install / upgrade / uninstall (launchd, systemd)
docs/      PRD · IMPLEMENTATION_PLAN.md · ARCHITECTURE.md · native-install.md
```

## License

[Functional Source License 1.1 (Apache 2.0 future license)](LICENSE.md) — see also
[Product overview → Licensing](docs/product-overview.md#licensing--business-model).

Free to use, modify, and self-host for personal, internal, and development purposes. You may
**not** make it available to others as a commercial product or service that competes with it
(reselling it or offering it as a hosted/SaaS service). Each released version automatically
converts to Apache-2.0 two years after its release.

© 2026 Ascme Labs.
