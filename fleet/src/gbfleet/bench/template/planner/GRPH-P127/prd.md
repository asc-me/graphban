<!-- graphban-corpus GRPH-P127 baseline v1.0 -->

## Problem

Setting up Graphban on one repository takes about three commands (`gban server install` or `gban login --pair`, then `gban adopt`, then `gban adopt --apply`). Setting it up on several repositories does not scale, and parts of it break as the count grows. Read from main on 2026-12-14:

- Grok and Codex keep one global `mcp_servers` table (`~/.grok/config.toml`, `~/.codex/config.toml`). `gban setup` writes `--repo <checkout> --project <id>` and that project's key into it (`setup.entries`), so each setup in another repository repoints Grok and Codex at that repository. It backs the old file up and prints "replaced" (GRPH-1661), but only the last repository set up works from Grok or Codex. Claude is unaffected because `~/.claude.json` keys its entries by directory.
- A project holds one repository: `Project.repo_url` is a single string, `resolve_project` matches a checkout's remote against it, and a drain pins that one repo (`models/drain.py`). A product split across `web` and `api` repositories has to be two projects, or leave one repository unrecognised.
- Every project gets its own key (`gban setup` mints one per project into `~/.graphban/supervisor.json`), and a person switching between five repositories holds five keys in five places with no single view of which machine and repository is connected.
- First run is one repository wide. `gban server install` hands the checkout it was run in to `gban adopt`; the web quick-start dialog walks one project through Where, Project, Model, Connect, First job and never mentions other repositories. GRPH-2501 and GRPH-2502 (filed as fixes) make `setup --auto` match by remote and add `gban adopt --all`; nothing yet offers that path at first run.
- `gban login` stores a default project only when exactly one is readable, and `gban setup` deliberately ignores the stored default. Correct for safety, but with several projects the reading verbs (`whoami`, `doctor`, `fleet`) fall back to a default that is often the wrong repository's.

## Goals

- Setting up N repositories on a machine takes the same number of steps as setting up one.
- Grok, Codex and Claude each talk to the project of the repository they were started in, for every adopted repository, at the same time.
- One project can own several repositories, and a checkout of any of them resolves to that project.
- First run, from the CLI or the web, offers to set up every repository in a folder, not only the current one.
- A person can see which repositories on which machines are connected to which project.

## Non-goals

- One repository holding several projects (monorepo sub-projects).
- Cross-repository atomic changes: an item still lands as one PR in one repository.
- Changing key expiry, seat minting, or the independence and sign-off rules.
- The hosted console's org-level views.

## Directory-resolved agent config

Harness config stops naming a repository or a project. The `graphban` entry becomes a local stdio command (`gban mcp`) that resolves the project from the directory the harness started in (git remote against the project's repositories, then directory name, the same order as `resolve_project`), takes that project's stored key from `supervisor.json`, and forwards to the server's `/api/mcp`. The `gbfleet` entry drops `--repo` and `--project` and resolves both the same way. One global entry in `~/.grok/config.toml` and `~/.codex/config.toml` then serves every adopted repository, and `gban setup` in a second repository leaves those files unchanged. A directory that resolves to no project, or to several, gets a tool error naming why and the `gban adopt` command, never a silent fallback to another project.

Reading verbs (`whoami`, `doctor`, `fleet`) also resolve by directory first and use the stored default only outside any matching checkout, and say which they used.

Keys stay one per project: `supervisor.json` maps each project to its own key, so setting up repository B adds B's key and leaves A's in place, and an agent started in A keeps using A's key with no re-authentication.

Owner accepted: Only the harness entry changes: the `gbfleet mcp` entry a harness starts resolves its repository and project from that directory, and the machine-wide gbfleet commands (service, drain, ps, doctor) keep working across every project, unchanged.

## Several repositories per project

A project carries a list of repositories (normalized remote URLs). `repo_url` stays as the first entry for older clients. `resolve_project` matches a checkout whose remote is any listed repository. `gban adopt` in a repository that matches no project offers, besides "create project <dir>", "add to project <id>" for projects the person can write; `--project <id>` picks it non-interactively. The project settings page lists, adds and removes repositories.

Items record which repository they build in. A drain pins one repository as today; a project with several repositories runs one drain per repository, and a drain claims only items for its repository. An item with no repository builds in the project's first repository.

A second repository added to a project uses that project's existing key: keys stay one per project, so adding repository B to project X stores nothing new in `supervisor.json` and is idempotent.

## First run for several repositories

`gban server install` run outside a git checkout, and the web Connect step, offer the multi-repository path: name the folder that holds your repositories, and `gban adopt --all` (GRPH-2502) plans every checkout there in one table and applies it with one confirmation. Run inside a checkout, install still hands that one checkout to `gban adopt` and then prints the `--all` line when unadopted siblings exist.

Owner accepted: A failure in `gban adopt --all` keeps the rest: one confirmation, but each repository is adopted separately with its own manifest, the ones that succeed stay, each failure is named in the summary with a non-zero exit, and re-running `--all` retries only the failed ones because adopted repositories are skipped.

A re-run after a partial failure never re-applies a repository already adopted: it has a manifest, so `--all` lists it as skipped and writes nothing to it; adopt creates no remote branch, and `gban adopt --undo` in that repository is the recovery path for its local changes.

Owner accepted: `gban adopt --all` looks one level deep: the folder itself and its direct children, the same set `setup --auto` reads (plus siblings when run inside a repository), with no recursive walk, so vendored copies and worktrees are not picked up.

A checkout nested more than one level below the folder, such as `~/workspace/frontend/packages/shared` when `--all` runs in `~/workspace`, is not scanned, so it is neither adopted nor a conflict with its parent.

In `--all`, a checkout whose remote is already a listed repository of an existing project resolves to that project and is planned as "use", exactly as a single `gban adopt` resolves it; "add to project" is offered only for a checkout no project matches, and a remote matching several projects is refused with both named.

Owner accepted: a symlink in the scanned folder counts as a checkout and is adopted once, keyed by its resolved real path, so a link and its target are one repository; agent config and the manifest name the resolved path, and the plan row shows both the link and the target.

## Connected repositories view

Each `gban setup` / `gban adopt` report (Settings → Machines) carries the repository path and remote it set up. The project page shows, per repository, the machines that have it connected and when each last reported, and a repository on the project's list that no machine has connected shows as "not connected" with the `gban adopt` command.

## Acceptance

### Directory-resolved agent config
- `gban setup` in two fixture repositories for two projects writes one `graphban` and one `gbfleet` entry to a fixture `~/.grok/config.toml`, and neither entry contains a repository path or project id; the second setup reports no "replaced" line. A test pins it.
- `gban mcp` started with cwd in repository A forwards a `tools/list` call with project A's stored key, and with cwd in repository B with project B's key (fake server records the key fingerprint). A test pins it. Sabotage: resolve from the stored default; the B case fails.
- `gban mcp` started in a directory matching no project, or two, returns a tool error naming the reason and `gban adopt`, and sends no request. A test pins it.
- `gbfleet mcp` with no `--repo`/`--project` resolves both from cwd and refuses an unresolved directory the same way. A test pins it.
- `gban whoami` in repository B with stored default A prints project B and says it came from the directory. A test pins it.
- An existing install whose Grok entry still carries `--repo`/`--project` is rewritten to the directory-resolved form by the next `gban setup`, with the old entry recorded. A test pins it.

### Several repositories per project
- A migration adds the repositories list, backfilled from `repo_url`; upgrade and downgrade pass on SQLite and Postgres.
- `resolve_project` matches a checkout whose remote is the second listed repository of a project. A test pins it.
- `gban adopt --project P` in an unmatched repository plans "add to project P" and, on `--apply`, appends the repository to P without creating a project; `--undo` removes it from the list again. A test pins it.
- The project settings page lists, adds and removes repositories; a frontend test pins add and remove.
- A drain pinned to repository R claims an item recorded for R and skips one recorded for another repository; an item with no repository is claimed by the drain of the project's first repository. A test pins all three.

### First run for several repositories
- `gban server install` run outside a checkout, with a fixture folder of two unadopted checkouts, prints the `gban adopt --all` plan for that folder as its next step. A test pins it.
- The web Connect step shows the multi-repository command alongside the single-repository one; a frontend test pins the text.
- Run inside a checkout with an unadopted sibling, install hands the checkout to `gban adopt` and the summary names `gban adopt --all`. A test pins it.

### Connected repositories view
- A machine report from `gban adopt` carries the repository path and normalized remote; the API stores and returns them. A test pins it.
- The project page lists each repository with the machines that reported it and the last report time, and a listed repository with no report shows "not connected" and the `gban adopt` command. A frontend test pins both.
