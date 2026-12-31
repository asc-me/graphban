# graphban-cli

**`gban`** — the client for a human at a terminal.

Five surfaces existed before this and none of them was for a person at a shell prompt:
`graphban` talks to the database from inside the container, `gbfleet` supervises processes,
`gbagent` is a spawned child, the web app is a browser, and `/api/mcp` is for agents. Issuing
a seat, seeing why an agent is stuck, or re-tasking one meant opening a browser.

Specified by [PRD-40](https://github.com/asc-me/graphban/blob/main/docs/prd-40-gb-cli.md).

## Install

```bash
uv tool install graphban-cli
```

or, on macOS:

```bash
brew install asc-me/tap/gban
```

The formula carries no `resource` stanzas — `graphban-cli` has no runtime dependencies, so
there is nothing to vendor and nothing to regenerate when a transitive moves. The supervisor
is deliberately not in the tap; see below.

To try it on a repo: `gban server install` (a server on this computer), then `gban adopt` from
inside the checkout — see [Adopting a repo](#adopting-a-repo-gban-adopt).

Add the supervisor too if you run waves — a separate package, and `gban fleet` hands off to
it. At a terminal, `gban fleet` will offer to run this for you when it finds no supervisor;
it asks first and never installs on a bare return, because a person who typed a read-only
command did not consent to software being installed:

```bash
uv tool install graphban-fleet
```

That also gives you `gbagent`, the first-party coding agent: it is an entry point of
`graphban-fleet`, not a package of its own, because the supervisor resolves it on PATH like
any other vendor binary.

`uv tool update-shell` once, if uv says the bin directory is not on your PATH.
`uv tool upgrade --all` to move both forward.

Two commands rather than one, and an extra (`graphban-cli[fleet]`) is deliberately not
offered: `uv tool install` exposes only the REQUESTED package's executables, so an extra
installs `gbfleet` into `gban`'s environment and puts it on no path at all. Measured — with
the extra, `gban fleet` reported "gbfleet is not installed here" while `gbfleet` sat in the
very environment it was running from.

`gban` pulls **nothing**: `client.py` is `urllib.request` throughout, and the install lands
exactly one distribution. `gbfleet` brings httpx and its transitives, which is why they are
separate packages and not one.

With pip instead, into an environment you already have:

```bash
pip install graphban-cli
```

`gban` looks for `gbfleet` beside its own interpreter before falling back to PATH, so that
shape works with neither on PATH.

To run an unreleased change, install from the repository instead — the same spec the release
builds from:

```bash
uv tool install "git+https://github.com/asc-me/graphban.git#subdirectory=cli"
```

Releasing is [docs/releasing.md](https://github.com/asc-me/graphban/blob/main/docs/releasing.md).

```bash
gban --server https://cloud.agentldgr.dev login   # --server and --project go before or after the command
gban doctor                       # both halves: the ledger, and the local fleet
                                  # (also reports the result to the server; --no-report opts out)
gban agents                       # the roster, and why an agent is stuck
gban agents role SA-A4 planner    # what used to need a browser
gban seats issue worker worker planner                  # one entry per agent
gban keys                                               # which key is that agent on
gban fleet up --seats-file seats.txt --adapter claude   # hands off to gbfleet
```

`seats issue` takes **one role per agent, repeats included**, because that is the server's
own shape: two agents on one seat share a session and cannot review each other. Each code is
printed once and written nowhere — a CLI that helpfully saved them would invent a second
credential at rest that no route and no test knows about.

`agents` prints what an agent was **last refused, and why**. That line is the reason the verb
exists: a roster saying "idle worker" for an agent being told no on every call it makes is
what made the Super-Arc diagnosis take a database query.

`agents role` re-tasks a live agent **within its credential's ceiling** and never past it. A
role the key does not permit is the server's refusal, printed in the server's own words;
widening a ceiling means minting a different credential, and keeping those two acts apart is
the point of having a ceiling. It lands on the agent's next poll.

## Installing a server on this computer

```bash
gban server install              # latest release, this computer only
gban server install --lan        # also reachable from your local network
gban server install --version 2026.12.8 --web-port 9080 --api-port 9000 --https-port 9443
```

One command from `gban` to a running local Graphban (GRPH-P110). It builds a compose box
exactly like ubuntu-srv, so Settings → This box → Updates works on it. Docker with the Compose
plugin, `git` and GitHub are prerequisites; without any of them the command stops before
cloning anything (there is no offline install). macOS and Linux only. It:

1. checks Docker, Compose, `git`, GitHub, and that all three ports are free — web
   (`WEB_PORT`, default 8080, `--web-port`), API (`API_PORT`, 8000, `--api-port`) and the web
   container's HTTPS port (`WEB_HTTPS_PORT`, 8443, `--https-port`);
2. resolves the release (the latest, or `--version`) and reads the tag's commit from the
   GitHub API;
3. clones `https://github.com/asc-me/graphban.git` at that tag into
   `~/.graphban/server/src` (`$GBAN_SERVER_HOME` moves the whole tree) and checks HEAD is the
   tag's commit — a mismatch removes the clone and installs nothing;
4. deploys with that clone's `scripts/deploy.sh --local` into `~/.graphban/server/compose`
   (ubuntu-srv's `~/agentledger`; the clone is its `~/graphban-src`);
5. writes `compose/.env` at mode 600: generated `JWT_SECRET`, `SECRET_ENCRYPTION_KEY` and
   `POSTGRES_PASSWORD` (never printed), `WEB_PORT` / `API_PORT` / `WEB_HTTPS_PORT` (ports live
   only here),
   `GRAPHBAN_APPLY_DIR`, and `COMPOSE_FILE` / `COMPOSE_PROJECT_NAME` so the helper's own
   deploys build the same stack. It is **never rewritten**: a re-run only appends a missing
   generated secret or port. `gban` hands it to Compose with `--env-file`;
6. publishes the web, HTTPS and API ports on `127.0.0.1` (all interfaces only with `--lan`; the
   database port is not published) through `~/.graphban/server/gban-compose.yml`, and waits
   for `/health`;
7. installs the compose update helper (`scripts/graphban_compose_host.py`) as a systemd user
   unit on Linux or a launchd LaunchAgent on macOS, on an owner-only socket in
   `~/.graphban/server/apply`;
8. prints the sign-up URL and tries to open a browser (no browser, e.g. over SSH, is normal),
   then waits up to 10 minutes for the pairing code it prints to be approved;
9. runs the harness bridge step against the new server and sends the machine report, and
   prints the version, directories, bind address and ports, update-helper state and each
   harness;
10. inside a git checkout, runs no `gban setup` on it: it hands the checkout to `gban adopt`
    (the plan, pointed at the new server and session, so adopt never asks for either again;
    on a terminal it then asks whether to apply), and every repo change goes through the
    adopt's manifest. An install that `gban adopt` itself started skips this step. Outside a checkout it runs
    `gban setup` only when exactly one project exists, and names the next step:
    `cd <your repo> && gban adopt`. An install that stops earlier never reaches this step.

Running it again is safe: an existing install is started (repair), not re-cloned, upgraded
or re-keyed. Upgrades go through Settings → This box → Updates.

```bash
gban server status               # containers, health, version, directories, bind:port, helper, bridge
gban server stop                 # stop the stack; data and env file untouched
gban server start                # re-adds a missing WEB_PORT/API_PORT/WEB_HTTPS_PORT, re-checks all three, starts
gban server uninstall            # removes the stack, the update helper and the bridge service
gban server uninstall --delete-data   # …and the database volume and env file (asks first)
```

`status` reads the three ports from the env file only and prints each with its bind address
(`127.0.0.1:8080`, or `0.0.0.0:8080` after `--lan`). `install` and `start` check every port on
every run and treat a port held by this
install's own containers as free; anything else holding it is "Port taken", naming the holder.
`uninstall` keeps the data volume **and** the env file (the database password lives there),
so a later `gban server install` reuses both and says so; `--delete-data` asks first
(`--yes` answers for a script) and then removes them too.

## Adopting a repo (`gban adopt`)

```bash
gban adopt                          # the plan: every file, home-config entry and service it would touch
gban adopt --apply                  # make those changes, snapshotted first in one manifest
gban adopt --undo                   # preview what the undo restores, deletes and leaves
gban adopt --undo --apply           # undo without asking; the server project is kept
gban adopt --undo --delete-project  # …and archive the server project too, after a confirmation
gban adopt --undo --export          # first write the project's rules into AGENTS.md (else CLAUDE.md)
```

This is how a repo is moved onto Graphban: after `gban server install` (above), run it from
inside the checkout. It writes nothing without `--apply`. The apply first writes one manifest,
`.graphban/adopt/<UTC time>/manifest.json` (gitignored), snapshotting every repo file, home-config
entry, `.gitignore` line, service and credential it is about to touch, and then runs `gban
setup` (below) inside it — so everything setup does to an adopted repo is recorded there, and
`gban adopt --undo` reverses it. A manifest that cannot be written stops the adopt before any
change. `--scope`, `--no-install`, `--no-permissions` and `--no-report` mean what they mean for
`gban setup`; `--verbose` lists every skill file in the plan instead of one line; `--yes`
answers every question yes. A repo already adopted is refused until `gban adopt --undo`.

**`gban adopt` on a terminal is guided.** With stdin and stdout on a terminal, `gban adopt`
alone takes a checkout from nothing set up to adopted, asking before each thing it would do:

1. **Server.** With no `--server` and no stored URL it uses the server `gban server install`
   set up on this computer; with none it says so and asks `Install a Graphban server on this
   computer now? [y/N]`. A yes runs `gban server install` in-process — its own sign-up URL,
   its own 10-minute wait for pairing, its own failure modes — and skips that install's
   hand-off to adopt, so the two never recurse. An install that does not finish stops the adopt
   with the install's message and nothing written (no manifest, no repo file, no home entry);
   `gban adopt` again resumes the install at its unfinished step. A no installs nothing and
   prints the command. A configured server that is unreachable stops with its URL and the
   reason; a second server is never installed over a configured one.
2. **Sign-in.** With no session it runs the `gban login --pair` flow and carries on once the
   code is approved; a pairing that is not approved stops with nothing written.
3. **Project.** As below: found from the repo, or planned to be created.
4. **Plan.** It prints the plan, then asks `Apply these changes? [y/N]`. A yes runs exactly what
   `--apply` runs; anything else writes nothing and exits 0.

Without a terminal nothing is asked: `gban adopt` prints the plan and `--apply` applies.
`--json` never prompts. `--yes` answers yes to every question, for a script that wants the
guided path (with `--json --yes` the one document printed is the apply's).

**`gban adopt` creates the project when there is none.** Where `setup` refuses a checkout that
no project answers to (by its `origin` remote or its directory name) and none is named, `gban
adopt` plans to create one: named for the directory, slugged, with the `origin` remote as its
repo URL. `--apply` creates it as its own step, `project`, right after the manifest records the
intent and before anything else is written — so a create the server refuses stops there with
the repo and home configs untouched, and `gban adopt --undo` removes the manifest. A name
already held by a project you cannot read stops with `--project` as the fix; no other name is
tried. `gban adopt --undo` names a project the adopt created and, at a terminal, asks whether
to archive it too (default no); without one it is kept unless `--delete-project --yes`.
`gban adopt` in a repo whose only match is an archived project plans `project: unarchive <id>`
and `--apply` brings it back — same id and tag, no new project; a live match wins over an
archived one.

**`gban adopt --undo` previews first.** Alone it prints what the undo would do and changes
nothing: each repo file it would restore, delete or trim (`.gitignore` loses only the adopt's
lines), each file or home entry it would leave because it changed since the adopt (with the
hash the adopt wrote and the one it has now), each home entry it would restore or remove, each
service it would uninstall, the credential it would revoke and the project's fate. On a
terminal it then asks `Undo these changes? [y/N]`; without one (or with `--json`) it only
previews. `--undo --apply` (or `--yes`) undoes without asking. The preview and the undo read
the same decision per file and entry (`adopt.decide_files` / `decide_entries`), so they cannot
disagree. `--undo --export` first writes the project's rules in plain words into a marked
section of `AGENTS.md` (else `CLAUDE.md`, else a new `AGENTS.md`), so a repo leaving Graphban
keeps them; `--undo --delete-project` also archives the server project, after a confirmation
(`--yes` confirms it for a script). It never deletes it: a delete frees the project's id and
tag to be issued again, so `TAG-1` could come to name another project's item. A permanent
delete is an admin's act on the server (`DELETE /api/projects/{id}`, GRPH-2500).

## Enabling delegation on a project

`gban setup` is the step `gban adopt --apply` runs. A repo adopted with `gban adopt --apply`
already has it done — do not run it again there; its changes would not be in the adopt's
manifest, so `--undo` would not reverse them. Run `gban setup` yourself on a repo that is
**not** adopted.

```bash
gban login          # once, at a terminal
gban setup          # everything mechanical between that and a delegating agent
gban setup --auto   # …or every project whose repository sits here or beside here
```

An agent with the delegation skill runs all of this for you except `gban login`, which it
hands back as a `! gban login` line to type — it needs a terminal, and no agent has one — and
then carries on from where you left it.

**The directory names the project.** Run `setup` from inside the repository the work belongs
to and it matches that directory against the projects you can read. An explicit `--project`
wins; nothing else does. In particular the default `gban login` stores is *not* used here and
is named in the refusal when it exists — logging in once inside one project must not quietly
mint a credential for it while you are standing in another repository, and a key in the wrong
project is not a mistake anybody notices quickly.

`setup` mints a project-scoped credential, writes the `graphban` and `gbfleet` MCP entries
into every parent harness that would actually read them, stores that key next to the login
session (a `gb_sk_…`, never the refresh token), installs the supervisor if it is missing,
drops the shipped skills into `.claude/skills/` and `.agents/skills/`, and then **verifies** rather than
asserting: it asks the new credential what it can actually see. Restart the session that will
call `delegate`/`spawn` afterwards — MCP servers are read at startup.

`gban fleet` and `gban doctor`'s local half then use that minted key. They do not feed the
login session to the supervisor. The order is `$GBFLEET_API_KEY` if you set it, then
`$GRAPHBAN_API_KEY`, then the key `gban setup` stored — and, for a machine that already ran
setup, the one already in the harness dest.

Three properties worth knowing, each of which is a bug this command exists to not have:

- **The credential does not expire.** `gban keys mint` produces a *wave* key, which lasts a
  day (`FLEET_KEY_DAYS`); that is right for a wave and wrong for a project. Only seats expire.
- **It writes where the harness will actually read.** There is more than one. Claude Code
  reads `~/.claude.json`'s per-project `mcpServers` (JSON), which outranks a repository
  `.mcp.json` — writing the repository file under a stale entry leaves the agent on the old
  key, and surfaces as a JSON parse error because the harness is parsing a 401 body. Grok
  reads `~/.grok/config.toml`'s `mcp_servers` (TOML, snake_case; `mcpServers` parses and
  loads nothing). Writing only Claude's file while Grok holds a different key reports
  success and leaves `delegate` unadvertised (GRPH-825). Grok's `gbfleet` MCP also
  gets `--workspace ~/.grok/gbfleet-wt/<repo>`: the sibling default is a path Grok's
  sandbox cannot write, and spawn then dies as `git worktree add` 128 (GRPH-826).
  Claude keeps the sibling default. `--scope user` is the default because a credential
  outside the repository cannot be committed. Re-running a working setup still
  *repairs* a missing `gbfleet` entry and a missing `--workspace`; reuse skips a mint,
  never a write.
- **`--scope project` touches nothing outside the repository** (GRPH-1661). It writes
  `.mcp.json` and `.grok/config.toml` beside the repo and says it left `~/.claude.json` and
  `~/.grok/config.toml` alone. Grok's user file has one `mcp_servers` table for every
  repository, so writing it from a scratch repo repointed the main one. When `--scope user`
  replaces a user-level `gbfleet` entry pointing at a different repository or project, the
  file is first saved as `<file>.bak-<timestamp>` and the line names the old and new targets.
- **`--auto` matches, and says so.** It looks at this directory, what is in it, and its
  siblings — one level, never a recursive walk — and matches each checkout by git remote
  first (a project whose `repo_url` is one of its remotes), then, for a checkout no project
  claims by remote, by your project ids and names. Two checkouts answering to one project,
  or one checkout answering to two, by remote or by name, are **refused rather than guessed**: a
  credential minted into the wrong repository is not a mistake anybody notices quickly.
- **It refuses to write a key into a file git tracks.** `--scope project` on a tracked
  `.mcp.json` or `.grok/config.toml` is refused rather than warned about, because a warning
  attached to committing a credential still commits it.
- **It gitignores the files it and `gbfleet` write into the checkout.** `.mcp.json`,
  `.cursor/mcp.json`, `.grok/config.toml`, `.gbfleet-*`, `.swamp/`, `graphban-swamp/`.
  A warning that said "make sure it is gitignored" still wrote the key; `gban setup`
  now adds the lines, and `gban doctor` FAILs if a credential file would still be
  committed. It asks git (`check-ignore`), so an equivalent pattern already in the
  file is left alone.

## Machine reports

`gban setup` and `gban doctor` send the server a report of their PASS/FAIL/UNKNOWN lines, tagged
with a random machine id kept in `~/.graphban/machine.json` (delete it and you are a new
machine). A report whose every line is PASS turns the dashboard's "Connect your agent" step ✓ (an UNKNOWN is never a pass); the list is
under Settings → Machines. Pass `--no-report` to skip it. When the report cannot be delivered,
the command prints `UNKNOWN report could not report to <server>: <reason>` and still exits on
its own checks — an undelivered report never counts as proof.

## Wiring a checkout to Swamp

```bash
gban swamp setup
```

Steps 3 and 5 of [the Swamp runbook](https://github.com/asc-me/graphban/blob/main/docs/swamp.md):
`repo init`, `extension source add`, `vault create`, and the **gate** credential — minted,
piped to `swamp vault put` on stdin, then checked for the scopes it actually came back with.
Every step is skipped when already done. When the vault secret is already set it is left alone;
`gban swamp setup --replace` mints a new gate credential and overwrites that vault entry.

Two things it will not do. It does not install Swamp, because that install pipes a remote
script into a shell. And it never writes the gate key into an MCP config: `gban setup`'s agent
key must not carry `gate`, or the agent doing the work attests its own completion — which
fails silently, since a gate that always says yes looks exactly like a gate that held.

## `gban stack map`

```bash
gban stack map --dry-run
gban --project <id> stack map
```

Reads this checkout and posts one app-topology record to `POST /api/platform/stack/app`.
`--dry-run` prints that record and posts nothing; it needs no server and no key.
Two runs of the same commit print the same JSON. There is no timestamp in it.

What it reads:

- Compose files (`compose.yml`, `docker-compose.yml`, and the `compose.*` / `docker-compose.*` variants): a service with `build` is a deployable, a service with only `image` is infrastructure, and `depends_on` is an edge. `environment` contributes variable **names** and, when a value is a literal URL, the bare host.
- Dockerfiles (`Dockerfile`, `Dockerfile.*`, `*.Dockerfile`), for the deployable they sit in and for a `FROM` image the table knows.
- Dependency manifests (`package.json`, `pyproject.toml`, `requirements*.txt`, `go.mod`, `Cargo.toml`, `Gemfile`). Every `package.json` and `Cargo.toml` is a component named from the manifest's `name`. The known-SDK table adds edges; it is not what decides whether the component exists. `file:` and `workspace:` dependencies (and a Cargo `path` or `workspace = true`) are internal edges. Other manifests still become a component only when a dependency hits the table, and that edge is attributed to the component whose directory contains the file.
- Deploy manifests (`vercel.json`, `railway.json`, `railway.toml`, `fly.toml`, `netlify.toml`, `render.yaml`) are a platform node. The file body is not stored.
- `.env.example` only. A real `.env` is not a template and is not opened. A commented `KEY=` is read and the edge is `state: documented` rather than `set`. `*_TOKEN`, `*_CLIENT_ID`, and `*_CLIENT_SECRET` count, and so do `*_BASE` and `*_ISSUER` when the value is a URL. A passphrase (`AUTH_SECRET`, `ENCRYPTION_KEY`) is not an edge unless a table row names it. Values stay out of the record.
- Source files (`.py`, `.js`/`.ts` and variants, `.go`, `.rb`; test paths skipped) are scanned for raw HTTP calls (GRPH-1464): a line that calls an HTTP client (`requests.get(...)`, `fetch(...)`, `http.Get(...)`, …) with a literal `http(s)://` URL. Each host the known-SDK table does not match, and that no compose, manifest or env-template rule already put on the map, becomes an external node with an edge from the deployable that owns the file, labelled `HTTP call`, with rule `source.http-call` and the file and line as provenance. Only the host is kept. Example and local hosts are skipped. A URL held in a variable is not followed. stderr always prints a coverage line: files read, files that produced nothing, commented template keys skipped, and how many source files were scanned and calls mapped. Exit 0 means the record was built.

The known-SDK table ships at `cli/src/gban/data/stack_sdks.toml` and is versioned with `gban`. A checkout may add rows in `.graphban/stack-sdks.toml` (same shape); those rows are consulted first.

Compose is parsed by a subset, not by PyYAML: block mappings and lists, single-line `[...]` / `{...}` flow, and `|` / `>` scalars. Anchors and aliases are not expanded (`*name` stays text). A `<<` merge key is ignored. A file the subset cannot read is skipped with a warning on stderr; the rest of the tree is still mapped.

Env values are never stored and never posted. A host taken from a URL is the bare host (`api.stripe.com`), because the posted shape rejects any string containing `://`. An image the table does not know is infrastructure named after the **compose service**, kind `unclassified image` — the image string is not stored. A `depends_on`, `external: true`, or `extends.file` that names something this file does not define becomes an `unresolved` node. It is not dropped and it is not a failure.

A real post needs a git commit (there is nothing to send for a repo with no HEAD) and a project-write API key: `$GBFLEET_API_KEY`, then `$GRAPHBAN_API_KEY`, then the key `gban setup` stored for this project. The login session is a different credential and is not sent. The project is the one this checkout belongs to (its git remote, then its directory name); `--project` or `$GRAPHBAN_PROJECT` names another. The default `gban login` stored is never used, because a write to it from another repository would land in the wrong project. The project is printed on stderr before anything is posted. When the checkout matches none, `--dry-run` still prints a record with no project and a post is refused.

`gban code map`, `gban code map --since` and `gban code map service install` choose the project the same way and print it first. With no login session they ask over MCP with the API key. `service install` writes the project into the unit, so a unit installed before this rule keeps the project it was given: check its `--project`, and `uninstall` then `install` if it is wrong.

`gban code map service` also keeps the stack map current: after a run that mapped something (not a `current` no-op) it builds the record from the run's target sha in a detached worktree (never local HEAD) and posts it to the same endpoint. The result is its own `stack` field in the run record and a `stack map:` line in `service status`; a stack failure never changes the code map outcome.

The nightly (`full`) run also scans: after the code map and stack map steps it runs `gban scan` at the same target sha (never local HEAD). Hourly `since` runs never scan. The result is its own `scans` field in the run record and a `scans:` line in `service status` (`scans: ok, N recorded, M tool_missing at <sha>` or `scans: failed: <reason>`); a scan failure never changes the code map outcome.

## `gban stack export`

```bash
gban --project <id> stack export
gban --project <id> stack export --format json
```

Downloads the project's current Stack map from `GET /api/platform/stack/export`. Markdown (the default) includes a Mermaid diagram with a node for each box and an edge for each connection. JSON carries the same boxes and connections with provenance, how fresh the map is, and the one commit the map was generated from. Needs a project-read API key. An unmapped or stale map says so at the top. Env values and credentials are not in the file: a fact read from server settings or the platform configuration is listed by key and source, marked `withheld`, without its value.

## `gban stack snapshot`

```bash
gban --project <id> stack snapshot
```

Saves the project's current Stack map as the next version (`1.0`, `2.0`) with `POST /api/platform/stack/snapshot`. Needs a project-write API key. An unchanged map — same boxes and connections, liveness left out — returns the newest snapshot and stores nothing. Prints the saved document as JSON.

## `gban stack verify-specs`

```bash
gban --project <id> stack verify-specs [--repo DIR]
```

Checks the commit each live system spec was accepted against (GRPH-3457): it must exist in this checkout and be on the default branch (origin/HEAD, else origin/main or origin/master). Posts each result to `POST /api/specs/commit-check`; until a run has checked it a spec reads `commit_unverified`, and a commit that is missing or off the default branch stays `commit_unverified` with that reason on the box. Reports only — nothing is refused. Needs a project-write API key. Prints one `{slug, spec_version, commit, result, reason}` per spec as JSON.

## `gban scan`

```bash
gban scan --dry-run
gban scan [--sha <sha>] [--repo DIR]
```

Runs the installed deterministic scanners at a commit and records each result with `record_scan`, so the Stack page's security, dead-code, refactor, secrets, inventory, config and branch-protection cells stop reading `never_scanned`. gban bundles no scanner: install the ones you need. Stdlib only; a project-write API key, like `gban code map`.

- Target: `--sha`, default origin's default branch after a fetch. Scans run in a temporary `git worktree add --detach`, removed afterwards (also on failure). No clone and no install.
- Components: the paths the server keys its cells on (read from `scans_due`).
- Per component, installed scanners only: `pip-audit` and `bandit` (security) and `vulture` (dead code) and `radon cc` (refactor) for Python; `pnpm audit` (security, recorded as `npm-audit` like CI, reads the lockfile) for a pnpm component. `pip-audit` audits the component, never gban's own environment: with a `uv.lock` it audits `uv export --frozen` output (`--disable-pip --no-deps`, so `uv` must be installed or the row is `tool_missing`), otherwise the project in local-project mode (`pip-audit .`); `knip` (dead code) for TS/JS from `node_modules/.bin`, so it is `tool_missing` without node_modules. knip unused exports and types are one rollup finding each, with `kind` and `count`.
- Also per component: `npm audit` for a `package-lock.json` component; `osv-scanner` (dependency audit) and `semgrep` (static security) for yarn, JVM, Rust, PHP, Ruby, Go and .NET components; `staticcheck` (dead code) for Go; `lizard` (refactor, recorded as `complexity`) for JS/TS, JVM, Go, Rust, PHP, Ruby and .NET.
- Once for the whole repository (the `.` cell): `gitleaks` (secrets, 8.19 or later), `syft` (inventory, 1.0 or later) and `checkov` (config, 3 or later).
- `config` skips `node_modules` and nothing else by default. To leave out more (sample files, fixtures), list the folders under `skip-path` in a `.checkov.yaml` or `.checkov.yml` at the repository root; only the file in the scanned commit counts, so a change to it is reviewed like any other. gban ignores the runner’s home config and removes its `CKV_*`, `CHECKOV_*`, `BC_*` and `PRISMA_*` variables, along with unprefixed checkov 3.4.20 settings such as `HELM_NAMESPACE` and `DOWNLOAD_EXTERNAL_MODULES`. It then sets `CKV_IGNORED_DIRECTORIES=node_modules` and `CKV_IGNORE_HIDDEN_DIRECTORIES=false` so checkov scans hidden folders, including `.terraform` and `.serverless`. The record names the skipped paths and every check turned off (`skip-check`, `check`, `skip-framework`, inline `checkov:skip` comments), and the Stack page shows them beside the result; the stack report to the console does not carry them. A list of more than 500 names, or a name longer than 500 characters, is not shortened to fit: the run is incomplete and that list is left unnamed. A config file gban cannot read (it reads plain scalars and lists only) makes the run `incomplete`; when everything recognised is skipped the result is `not_applicable`.

  ```yaml
  skip-path:
    - tests/fixtures
  ```
- Branch protection, also once for the repository, is read by the box with its own GitHub credential and needs no local tool. A box too old to serve the reader gets a `tool_missing` row.
- A tool that is not installed is recorded `tool_missing`. A crash, unreadable output or a timeout (`--timeout`, default 600s per scanner) is `incomplete`. Only a scanner that finished is `complete`, and only a finished one with no findings is clean.
- Each row is independent: no rollback when a later scanner fails.
- `--dry-run` prints component, scanner and whether it is installed, and records nothing.
- Prints `scans: N recorded, M tool_missing, K incomplete at <sha>`. Exit is non-zero only when the step itself fails (fetch, worktree, server).

## `gban clean`

```bash
gban clean                 # dry run: lists, changes nothing
gban clean --apply [--base origin/main] [--repo DIR] [--backup-dir DIR]
```

Prunes local branches and worktrees whose work is already on the remote (PRD GRPH-P120). Reads git, `gh pr list --state all` and gbfleet's live-children ledger; never deletes a remote branch and never a branch with no remote copy.

- **Dry run by default.** Lists every candidate with the reason it is safe, every kept branch and worktree with its reason, local-only branches with age and last commit (`git branch -D` stays yours), and the totals. It does not fetch, so `git for-each-ref` and `git worktree list` read the same afterwards.
- **Branches:** removable when an ancestor of the remote base (`origin/HEAD`, else `origin/main`; `--base` overrides), or when its merged pull request's head equals or contains the local tip. Kept when checked out, with an open PR, commits beyond the merged PR, a PR closed unmerged, or no PR. If `gh` fails, only ancestor-merged branches are candidates and the output names the failure.
- **Worktrees:** removable when clean and detached on the base, or on a removable branch (which is then deleted too). Kept when dirty, locked, under a scratchpad root (built-in agent patterns plus `clean.scratchpad_roots` in `~/.graphban/gban.json`), or named by gbfleet's ledger as a live child's worktree; an unreadable ledger keeps every worktree. An invalid `clean.scratchpad_roots` glob stops the command before anything is read or removed.
- **`--apply` backs up first.** The name and commit of every branch it will delete are written to `<git dir>/gban-clean/backup-<time>.txt` (or `--backup-dir`) and fsynced before the first removal; if that fails, nothing is removed and the exit is 1. The path is printed with the restore command, `git branch <name> <sha>`. A removed worktree comes back with `git worktree add <path> <branch>` after its branch is restored.
- Worktrees go through `git worktree remove` (never `--force`), each re-judged just before removal. Branches are deleted with `git update-ref -d <ref> <sha>`, so a branch that moved since the scan is kept, not deleted.

## `gban login` wants a real terminal

It refuses without one, rather than prompting. `getpass` falls back to a plain **echoing**
read when it cannot turn echo off — it warns, but the warning arrives after the person has
decided to type — so a login through a pipe, a heredoc or an editor's command runner would
put the password in the scrollback. `gban login --pair` is the alternative with no password prompt: it prints a short code, and a person signed in to the web app approves it in the quick-start dialog (step ③). The session you get is the approver's, and the code is single-use and expires after 10 minutes. There is no unattended login yet (PRD-40 open
question 2: an API key cannot reach the JWT routes, so CI would need a service session).

## Why not `gb`

Because `gb` is already `git branch` on a large share of developer machines, and **an alias
beats a binary on `PATH`**. The deployed walk hit it on the very first command and got git's
usage text; nothing inside the process can detect that, because by the time `gb` would have
run, the alias did not.

It is not one alias but a whole namespace. oh-my-zsh's git plugin — which is where most of
these come from — defines sixteen `gb*` aliases and ten `grb*`, so `gb`, `gba`, `grb` and
`gbl` are all spoken for. `gban` is outside it, still short, and still says which product it
belongs to.

## Licence — Apache-2.0, deliberately not the repository's FSL-1.1

The repository is [FSL-1.1-Apache-2.0](https://github.com/asc-me/graphban/blob/main/LICENSE.md). This directory is
[Apache-2.0](https://github.com/asc-me/graphban/blob/main/cli/LICENSE), for the reasons PRD-22 §8 gives for `fleet/` — every one of which
applies here identically. `gban` is inert without a Graphban server and holds no authority of
its own, so FSL's Competing Use clause protects the server and protects nothing here. It is a
laptop-installed developer CLI, which is exactly the kind of dependency that has to clear a
corporate licence policy scanner.

## Why it is in this repository

**Not a second repository**, for the reason [`fleet/README.md`](https://github.com/asc-me/graphban/blob/main/fleet/README.md) gives for
the supervisor, with more force: the client↔server contract has no schema anywhere, and a
cross-repo break would present as absence reading clean — `gban` still runs, nothing errors, the
verb quietly stops meaning what it said. The evidence is recent and specific: `ROLES` lost
`reviewer` in one PR while another added a test naming it, and CI caught the pair inside
seventeen minutes because both lived in one repository. Split across two, that lands as a bug
report from somebody whose `gban agents role ... reviewer` started refusing.

**Not inside `backend/`**, because `graphban-api` pulls fastapi, sqlalchemy, pgvector, psycopg,
alembic, redis and cryptography, and this installs on a laptop. `tests/test_packaging.py`
derives its forbidden set from the backend's own dependency list rather than a denylist
somebody maintains.

## What it is not

It is **not a second web app**: no board, no PRD editor, no search. Every verb is either
something a human currently opens a browser for, or a diagnosis nothing else gives.

It is **not `graphban`**, which talks to the local database from inside the container and
stays exactly as it is. Mixing "against the DB in the container" and "over HTTP from a laptop"
into one command is an ambiguity that ends with somebody purging the wrong instance.

It **holds no state the server does not** and computes nothing the server computes. Every verb
is one endpoint, called once (PRD-40 D11); an ordering between two calls would be a rule, and
a rule in the client is a second definition of something the server already enforces.
