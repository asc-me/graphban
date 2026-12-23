<!-- graphban-corpus GRPH-P134 baseline v1.0 -->

## Problem

Every GitHub call a drain makes (opening a PR, reading its CI, merging) runs as one person: the `gh` login or `GITHUB_TOKEN` on each drain host. GitHub's primary limits are per user, not per token: 5,000 GraphQL points and 5,000 REST requests an hour, shared by every token that person owns. So every host, every drain and the person's own work draw from one allowance.

On 2026-12-17 our own drains (8 `until` processes across the Mac and ms-s1-ubt, one account) used up the whole GraphQL hour. For ~20 minutes every `gh pr create`, `gh pr view` and merge failed. Builds kept going (they use git and the Graphban server, not the GitHub API), but finished work piled up as pushed branches with no PR, review or merge. The only sign was a raw `gh pr create failed: GraphQL: Something went wrong…` line in a drain log, retried every cycle. A team running drains for several people under one owner's token hits this sooner, and has no way to see why.

GitHub offers no purchase for a higher personal limit. A GitHub App installation gets its own allowance (5,000 GraphQL points an hour, scaling with repositories and org members up to 12,500; 10,000 on GitHub Enterprise Cloud), separate from any person's. An App can also hold the Checks permission, which a fine-grained personal token cannot (see the `github_token` comment in `backend/app/config.py`), so the box's CI pull could read check-runs directly.

Cutting the drains' own call volume (REST with conditional requests, which cost nothing on a 304) is a separate gbfleet fix filed from a measurement. It helps everyone and needs no setup. This PRD is the part that needs setup: a separate identity for drain traffic, and making the limit visible.

## Goals

- An org can connect its own GitHub App to the box once, and every drain host serving that box's projects makes its GitHub calls as that App instead of as a person.
- The App's private key stays on the box. Drain hosts get short-lived installation tokens from the box and never hold the key.
- A drain that hits a GitHub rate limit says which limit, for which identity, and when it resets, in its log, in the hosts view and as a drain notice, and waits for the reset instead of retrying every cycle.
- Without an App, drains behave as today on the person's token, and the rate-limit visibility applies to them too.

## Non-goals

- Raising the personal limit. GitHub sells no such thing.
- Pooling several people's tokens to raise the total. That is the same shape as subscription pooling, and it shares one person's identity with others.
- Replacing the person's identity for things a person does: approving PyPI deployments, pushing release tags, Homebrew tap bumps. Those stay the person's. Drains never push release tags or run a release: a release is a person's act run outside any drain, so a drain needs no fallback credential for it, and the App is never given the permissions a release needs.
- Other forges (GitLab, Bitbucket).

## The org's GitHub App

1. Settings → GitHub on the box starts a GitHub App manifest flow for the org: the box prepares the manifest (name, permissions, no webhook unless one is needed), the person creates the App on GitHub in their own org with one click, and GitHub hands the App's id and private key back to the box. The App belongs to the org, not to Graphban, so a self-hosted box never holds a key someone else owns.
2. The person then installs the App on the repositories the box's projects use. The page lists each project's repository and whether the App can reach it.
3. Permissions are the least drains need: Contents read and write (push branches, merge), Pull requests read and write, Checks read, Actions read, Metadata read. Nothing else.
4. The box stores the private key encrypted at rest, like other box secrets, and shows only its fingerprint. Rotating it is a person's act on the same page.

Code today: `backend/app/config.py` (`github_token`), `backend/app/services/ci_pull.py`, box settings under `web/src/features/settings/`.

## Tokens for drain hosts

1. A drain host asks the box for a GitHub installation token for the repository it is about to act on, using its existing drain credential. The box mints a token scoped to that repository and to the App's permissions, valid at most one hour, and records which host asked and when.
2. gbfleet uses that token for every `gh` and GitHub API call the drain makes for that repository, and asks for a new one before it expires. The person's own `gh` login on the host is not used for drain traffic while an App token is available.
3. A host whose box has no App, or whose repository the App cannot reach, uses the person's token as today, and the drain's start line says which identity it is using and why.
4. Git pushes use the same installation token, so a drain host needs no personal SSH key or PAT for a repository the App covers.
5. PRs, merges and pushes made with the App show the App as their author on GitHub. Graphban's own record of who built, reviewed and merged an item is unchanged, and review independence keeps reading Graphban's record, not GitHub's author.
6. "Unchanged" is Graphban's data contract, not a change to GitHub's interface: Graphban does not and cannot overlay a person onto GitHub's pages. On GitHub the App is the author; in Graphban, built-by, reviewed-by and merged-by name the same agents and people they would without the App.
7. Owner decision (2026-12-17), lost tokens: Revoke with credential. Rely on the 1-hour expiry for a crash or outage. When a person revokes that host's drain credential (e.g. a lost or stolen machine), the box also revokes every token it still has outstanding for that host, so it dies at once. The box keeps minted tokens (encrypted) until they expire to make that possible. Revoking frees no rate-limit allowance (the limit belongs to the installation, not the token); this is only about how long a lost host's token stays usable.

Code today: GitHub calls in `fleet/src/gbfleet/propose.py`, `until.py`, `until_merge.py`, `supervisor.py`; drain credentials and host declarations in `backend/app/services/drains.py`.

## Seeing the GitHub budget

1. When a GitHub call fails on a primary or secondary rate limit, gbfleet reads the reset time from the response and records one `github_rate_limited` event naming the limit (GraphQL or REST), the identity (App installation or person) and the reset time. It does not retry GitHub calls for that identity before the reset. Building continues.
2. The drain record carries the last rate-limit event per identity, so the hosts view shows "waiting on GitHub's GraphQL limit for <identity> until <time>" on every host it affects.
3. A drain notice is raised the first time a drain is held by a rate limit in a run, and clears when the reset passes.
4. Settings → GitHub shows, for the App and for the person's token where a host reports it, the remaining allowance at the last call and when it resets.

Code today: drain notices (GRPH-P99), the hosts view (GRPH-2600), drain records in `backend/app/services/drains.py`.

## Acceptance

### The org's GitHub App
- Settings → GitHub creates an App through the manifest flow and stores its id and private key on the box; the page shows the key's fingerprint, never the key.
- The page lists each project's repository and whether the App's installation reaches it.
- The App's requested permissions are exactly Contents read/write, Pull requests read/write, Checks read, Actions read and Metadata read.

### Tokens for drain hosts
- A drain host with a valid drain credential gets an installation token for a repository the App reaches, scoped to that repository and valid at most one hour; the box records the host and time of each grant.
- A drain host without a drain credential, or asking for a repository the App does not reach, is refused, and the refusal says which.
- A drain on a box with an App makes its PR, CI-read, merge and push calls with installation tokens, and the drain start line names the App as its identity.
- A drain on a box without an App uses the person's token, and its start line says no App is connected.
- With the App in use, an item's built-by, reviewed-by and merged-by in Graphban are the same as without it.

### Seeing the GitHub budget
- A GitHub rate-limit failure records one `github_rate_limited` event with limit, identity and reset time, and no further GitHub call for that identity is made before the reset.
- The hosts view shows the rate-limit wait and its reset time on each affected host, and a drain notice is raised once per run and cleared after the reset.
- A build that needs no GitHub call continues while its drain is rate-limited.
