<!-- graphban-corpus GRPH-P136 baseline v1.0 -->

# Marketplace installations on the box

Box half of the org integrations marketplace. The console half is GBC-P32. The wire contract is `docs/installations-contract.md` (draft 1). Where this PRD and that file differ, the file wins.

## Problem

A deployment has several forge jobs and one pretend connection. Settings stores an account string, a repo string, and the fixed label `repo · read/write`, and both the box and the console call that connected. The real GitHub credential is a box-wide `GITHUB_TOKEN`. Drains open pull requests as whoever ran `gh` on that host. On 2026-12-17 those drains shared one account's GraphQL budget and stopped opening pull requests. GitLab has no client. A repository whose `repo_url` is `cursor.com/codebase/…` fails inside `gh`. Linear is a separate org OAuth link, so the screen that should become the marketplace cannot show it as the same kind of installation.

A second deployment cannot receive any of this. Linking a box publishes projects, specs, and the code graph. It does not publish an installation, and the console never dials a box, so a new deployment has nothing to pull.

## Goals

- One installation record covers every connector. A shelf is `forge`, `tracker`, or `destination`. This PRD builds the forge shelf and shows the existing Linear link on the tracker shelf.
- One holder mints. The box holds the key, or the org does. Every other caller receives a short-lived token. A drain host never receives the private key.
- Publishing is a separate choice from linking the box. A new deployment pulls the catalog. It can act only when the org holds the key, or when this box holds the key.
- `unknown` stays distinct from an empty catalog. A failed pull is not "no integrations."
- `ci_pull` and `gbfleet` call the holder. A missing token writes nothing and names the reason.

## Non-goals

- Jira, Trello, Confluence, and Slack connectors. The record has a shelf they can use later. This PRD does not install them.
- A marketplace in which an outside developer publishes a connector.
- A Graphban-owned GitHub App or Origin App whose private key ships in the box.
- Webhooks as the way a box learns CI. A box GitHub cannot reach keeps pulling.
- Deciding whether an Origin repository is a mirror of GitHub. The person keeps `repo_url` on the host that is the source of truth. A `repo_url` of `cursor.com/…` is Origin: the box does not call GitHub or `gh`, and with no Origin installation the call fails before `gh`.
- Moving Linear's webhook, or transferring the Linear token to the org. Linear is shown on the shelf from the link that already exists. The tracker stays authoritative. Write-back stays status, comments, and assignee. Description is never written back.
- The console opening a connection to a box.
- A second copy of a private key on every deployment. Keeping a local copy after the org becomes the holder is a separate act, and the page names both holders.

## The installation

<!-- buildable -->

An installation is one connector on one shelf for the org, granted onto projects. It replaces `connect_github` in `backend/app/services/platform.py` and the per-project account string. `repo_url` stays the name of the repository.

The box stores, encrypted, only a key it holds. A catalog cache may remember a short-lived token until that token expires. The private key of an org-held installation is not written on the box.

Fields the box keeps for each installation:

- `shelf`: `forge`, `tracker`, or `destination`.
- `connector`: `github`, `gitlab`, `origin`, or `linear` in this PRD. Any other value is refused with the connector name. It is not stored as a forge.
- Account label, permission list, and fingerprint of the key when this box has seen one.
- Grants: project id and `repo_url` (`host/owner/name`, the spelling `normalize_repo_url` already produces).
- `holder`: `box` or `org`. When the holder is a box, the deployment id that holds the key.
- `local_copy`: true only when a person kept a copy after the org became the holder. The page names both holders.
- `reach` per grant: `reachable`, `unreachable`, or `unknown`.

`unknown` means this box has not had a successful pull, or the other side omitted the field. A snapshot whose `installations` list is empty means the org has no installations. A delta whose list is empty means nothing changed, and the cache stays. A timeout, a 5xx, or an older console that does not serve the route leaves the previous cache and a named `unknown`. It does not clear the cache and show an empty marketplace. The shapes are `docs/installations-contract.md`.

A delta without `removed` is malformed. The box does not apply it, keeps its cache, shows a named `unknown`, and snapshots on the next pull.

A catalog row whose connector this box does not know is kept in the cache and shown read-only. The row is labelled as a connector this version does not support. The box never mints or calls for it. The refusal stays as it is for a local save.

The console validates a publish. The contract file refuses a connector or a shelf the console does not know, with `unknown_connector` or `unknown_shelf`, and stores nothing. A pulled row with a connector this box does not know comes from a console newer than this box.

The `connector` column is a plain string. The known list is checked in code. An unknown value from the console is stored without a migration and never rejects the row.

The token function looks the connector up in the list of known connectors and refuses before any HTTP call. No stored flag is involved, so a row cannot be switched on by its data.

Unsupported is worked out when the row is shown and is never stored. After an upgrade the same cached row is treated as a normal installation, with no re-link and no refresh.

The Settings page lists installations by shelf. The account-and-repo form is removed. A row that only has an account string is not shown as connected.

### Acceptance

- A project whose only GitHub data is `github_connected`, `github_account`, and `github_repo` does not show a GitHub installation.
- A pull that fails leaves the previous installations on screen and says why the pull failed.
- A snapshot with an empty `installations` list shows an empty forge shelf. A delta with an empty list leaves the shelf as it was.
- A response that omits `shelf` is `unknown`, and the box does not invent `forge`.
- Saving a connector the box does not know is refused, and the refusal names the connector.
- A delta that has rows and no `removed` field changes nothing in the cache, and the next pull sends no `since`.
- A pulled row whose connector is `jira` is shown read-only as unsupported, and a token request for it makes no call.
- A cached row whose connector is added to the known list is shown as a normal installation with no change to the stored row.

## Publishing and pulling

<!-- buildable -->

The box talks to the console with the deployment's sync credential. The console never opens a connection to the box. The wire contract is `docs/installations-contract.md` in the console repo (draft 1, written for GBC-P32). This section states the same calls so the box can be built against them. Where they differ, the file wins.

- `GET /api/sync/installations` returns the catalog for this deployment's granted projects. It never returns a private key or a long-lived token. No `since` is a snapshot, and `installations: []` means the shelf is empty and the box replaces its cache. A `since` at the current revision is a delta with an empty `installations` and an empty `removed`, and the cache stays. A `since` older than the current revision, with both of those lists empty, is not applied. The box discards it and snapshots. A row whose `base_hash` changed arrives as a full row in `installations`. One uninstall arrives as that id in `removed`, and the box drops that installation and keeps the rest. A timeout, a 5xx, or a console that does not serve the route is `unknown` and keeps the last cache.
- `POST /api/sync/installations` publishes or updates a catalog row. The body has no secret. `base_hash` is the version being pushed. `parent_hash` is the version the change was made from, or null when the box holds no console version. A repeat of a `base_hash` the console already holds returns `200` with `stored: false`.
- `409 {detail: "stale_base_hash", current_hash}` means the console moved. The box keeps its local change, tells a person, and does not overwrite either side.
- `409 {detail: "unknown_parent"}` means the console never held that version or has purged it. The box keeps its copy, tells a person, and does not push it again by itself.
- `409 {detail: "unknown_revision", revision}` means `since` is not a revision the console remembers. The box snapshots. There is no time limit on a remembered revision. A `since` the console still remembers, however old, is a delta of the changes since then. A snapshot is the current catalog, so the missed edits are not replayed. A snapshot that fails stays `unknown` and keeps the last cache.
- `POST /api/sync/installations/{id}/credential` is the transfer. The box sends the secret it holds, once. The response is the fingerprint. On success the box deletes its copy unless the person set `local_copy`. A later upload is a rotation and includes the current fingerprint. A wrong fingerprint leaves the stored secret as it is (`409 {detail: "holder_set", fingerprint}`) and the rotation is not landed. A lost response is retried with the same secret. When that retry finds the org already holds the secret and this box has not yet stored a fingerprint, `holder_set` carries the fingerprint and counts as landed. The box keeps that fingerprint, deletes its copy unless `local_copy` is set, and does not send the secret again. Until this box has stored a fingerprint, every send of the secret is that retry, including a person starting the transfer again. A click before a fingerprint is stored is the same retry. It is not a rotation. A rotation happens only after a fingerprint is stored, and it includes that fingerprint. A send before a fingerprint is stored does not carry a new secret. A body whose fingerprint is not the current one does not land, and the stored secret stays as it is. The person can send the rotation again with the current fingerprint. A box that has lost its copy, while the org still holds the key, pulls short-lived tokens and does not run consent again. A lost org secret is a new consent.
- `POST /api/sync/installations/{id}/token` with `{repo}` asks the org to mint. The response is `{token, expires_at, forge}`. `expires_at` is at most one hour out for GitHub and GitLab, and at most 15 minutes out for Origin. The box caches it until `expires_at` and does not write it as a key. It mints when the cache is missing or past `expires_at`. A call inside that window uses the cached token. There is no refresh timer. The call in progress keeps the token it started with. One rejection mints once. A `401` or `403` on a cached token drops that cache and mints once. If that mint fails, or the forge rejects the new token, the drain fails with that reason and does not switch to another credential. `403 {detail: "holder_elsewhere", holder}` means the org does not hold the key. `403 {detail: "repo_not_granted"}` means this repo is outside the grants. `409 {detail: "org_secret_missing"}` means the holder is the org and the org holds no secret. `404 {detail: "unknown_installation"}` means the row is gone. Either one stops further pulls and says the org secret is gone. A person starts the new consent. The box does not start it, and the console does not dial the box.
- `DELETE /api/sync/installations/{id}` unpublishes the catalog row and deletes the org-held secret. It does not delete a key the box still holds. The id comes back in `removed` on the next delta.

`base_hash` is the hash of the whole catalog row: account label, permission list, grants, holder, and fingerprint. Any change to a row changes its `base_hash` and raises the catalog revision. The changed row arrives in the next delta. There is no change to a row that keeps its `base_hash`.

Pulls, as answered in the grill. A `since` equal to the current revision, with empty `installations` and empty `removed`, leaves the cache. A `since` older than the current revision, with both lists empty, is not applied. A `since` it does not remember is `unknown_revision`, and the box snapshots. The snapshot is the current catalog, so the missed edits are not replayed. An empty `installations` list on that snapshot is an empty shelf. A failed pull is not an empty catalog. The next call after `expires_at` mints.

The transfer, as answered in the grill. The box retries a lost credential response with the same secret. If the console already stored it and the box has not yet stored a fingerprint, the retry returns `holder_set` with the fingerprint. The box treats that as landed, drops its copy unless `local_copy` is set, and does not send the secret again. A rotation that sends a wrong fingerprint is not landed. Until this box has stored a fingerprint, every send of the secret is a retry of the transfer, including a person starting the transfer again. `holder_set` on that retry is landed. The box stores the fingerprint and does not send the secret again. A wrong fingerprint does not land. Until this box has stored a fingerprint, every send is the retry, including another click, and it does not carry a new secret. Once a fingerprint is stored, a rotation must include it.

A lost org secret, as answered in the grill. The box learns on the next token pull, when the org answers `org_secret_missing` or `unknown_installation`, and then stops pulling and says the org secret is gone. The box does not start consent by itself, and the console does not dial the box.

`docs/installations-contract.md` wins wherever it and this PRD differ, including while that file is draft and nothing in it is served.

Publishing the catalog does not transfer the key. Transfer is the credential call. Unlinking the deployment leaves the org record in place. The box drops org-minted tokens and keeps a key only when it is the holder or `local_copy` is set.

Code today: `backend/app/services/project_sync_client.py` and `backend/app/services/project_sync_outbox.py`. The installation outbox uses the same backoff as project sync. There is no separate timeout and no maximum count. A retry that has not landed stays in the outbox and keeps the secret. It does not switch to another credential. A lost response is retried. A `stored: false` counts as landed.

### Acceptance

- A published catalog row contains no secret. The credential call is the only request that sends one.
- After a transfer with `local_copy` false, the box cannot mint from a local key, and a later token call is how it acts.
- After a transfer with `local_copy` true, the settings page names the org and this box as holders.
- A credential upload with a wrong or missing fingerprint leaves the stored secret unchanged.
- A box that has lost its copy, while the org holds the key, obtains a short-lived token and does not start consent.
- A lost org secret starts a new consent.
- A `stale_base_hash` leaves both versions intact and names `current_hash`.
- A failed token call names `holder_elsewhere` or `repo_not_granted` or the transport failure. It does not fall through to `GITHUB_TOKEN` or `gh`.
- A snapshot with an empty `installations` list shows an empty forge shelf. A delta with an empty `installations` and an empty `removed` leaves the shelf as it was. A successful snapshot is the catalog, including when that list is empty. A transport failure is `unknown` and keeps the last cache. There is no checksum on the list. The box does not invent a second check.
- A delta whose `removed` lists one id drops that installation and keeps the rest.
- A row the box publishes with one grant removed carries a different `base_hash` from the row before the change.

## GitHub

<!-- buildable -->

GRPH-2631 is the GitHub App and GRPH-2633 is the rate-limit event. Both stay. This section seats that App on the installation record. It does not build a second App.

The App belongs to the customer's GitHub org. The manifest names Contents read and write, Pull requests read and write, Checks read, Actions read, and Metadata read. Nothing else. The private key is stored encrypted by whichever side is the holder. The page shows the fingerprint. Rotation is a person's act and sends the current fingerprint.

When the holder is this box, Settings starts the manifest and the callback is this box. When the person transfers the holder first, the callback is the console and this box only pulls tokens.

The box mints, or pulls, a repository-scoped token valid at most one hour. `ci_pull` uses it for check-runs and, on a non-rate-limit 403, for Actions runs, which is the fallback GRPH-P134 already specifies. With no token, `ci_pull` writes nothing and says the holder is missing or refused. It does not spend the unauthenticated budget.

A rate-limit response records one `github_rate_limited` event with the limit, the identity, and the reset time. No further GitHub call for that identity runs before the reset. A build that needs no GitHub call continues.

The inbound issues webhook stays a separate optional route for a box GitHub can reach. It is not how CI is read.

### Acceptance

- The installation's connector is `github`, its shelf is `forge`, and its grants are the repositories the App installation reaches.
- A drain on a box that holds the App, or that can pull a token, does not call `gh` with a person's login.
- `ci_pull` with the token removed from the holder writes no `suite_green` and names the missing holder.
- A 403 that is a rate limit does not fall through to another GitHub route.
- The issues webhook still creates an item from an opened issue when the repository matches a grant, and a missing webhook secret still refuses a signed delivery when `github_webhook_secret` is set.

## GitLab

<!-- buildable -->

The GitLab connector is a service account on the top-level group, added only to the projects this installation grants. A person confirms that service account during consent. Consent runs on the console when the org will hold the key, and on this box when this box will hold it. A box-held consent does not send the browser to the console. An org-held consent is the browser session the person starts on the console. There is no box-to-console redirect. The person is already on the side that holds the key. The token arrives on the credential call. It is never in the catalog body. Consent adds the service account to each granted project. Membership is checked with GitLab. A project it is not a member of is `unreachable`, and the box learns that from GitLab. The grants are not only a local filter. Consent is not a catalog write. The person confirms it. The person confirms it. The box stores that account's token encrypted when it is the holder. The page shows expiry and offers rotation. A group access token is not this connector. A person's PAT is not this connector.

A person confirms the GitLab service account during consent. Consent runs on the console when the org will hold the key, and on the box when the box will hold it. The token arrives on the credential call, never in the catalog body. A group access token and a user PAT are refused. Consent adds the GitLab service account to each granted project. The grants are not only a local filter over a group-wide membership. A box-held consent stays on that box and does not send the browser to the console.

A box-held consent is a Settings form on this box. The person names the top-level group and the projects, pastes the service-account token, and confirms. The box checks membership with GitLab before it saves.

The consent form is a new build. The group, the projects, and the token are all mandatory. There is no token-format check. GitLab's answer is the validation. The box asks GitLab what kind of token it is and whether the account is a member of each named project. A refusal saves nothing.

`gbfleet` opens, updates, and merges with the holder's token. When the org holds the key, the box pulls a project access token that expires within one hour. When the org answers `gitlab_token_unavailable`, the box does not receive the stored token and the drain names that detail. A box that holds the key uses it directly. `ci_pull`'s GitLab path reads pipelines for the commit SHA and writes the same `suite_green` attestation under a `gitlab` adapter. A repository whose host is `gitlab.com`, or any other GitLab host the person named on the installation, uses this connector. A missing token names the holder. It does not try `gh`.

The org creates a new project access token on every token call, with the stored service-account token. The box caches that token until `expires_at`, so one box asks at most once per repository per hour.

The account label is the top-level group. Reach is per granted project. A project the service account is not a member of is `unreachable`, with that reason, not an empty pipeline list presented as a green absence.

### Acceptance

- Creating the installation with a group access token or a user PAT is refused, and the refusal names which kind was offered.
- A granted project the service account cannot see is `unreachable`.
- A pipeline read with the token removed writes no attestation and names the missing holder.
- An org mint that returns `gitlab_token_unavailable` is not replaced with the stored service-account token.
- The token expiry is visible, and rotation requires the current fingerprint.
- The box-held consent form saves nothing when GitLab says the service account is not a member of a named project, and names that project.
- The consent form refuses a submit with the group, the projects, or the token missing, and names the missing field.
- Two drain calls for one repository inside one `expires_at` window make one token call to the org.

## Origin

<!-- buildable -->

The Origin connector is an Origin App installed in the customer's namespace. The holder stores the app's Ed25519 private key. Minting signs a short-lived app JWT with that key, then calls Origin's create-installation-access-token endpoint. The token that comes back starts with `oit_`, expires at most 15 minutes after creation, and never later than the app JWT, and is what drains use. The JWT header is `alg` `EdDSA` and `kid` the app id. The claims are `iss` the app id, `aud` `origin-apps`, and `exp` about five minutes. The box does not invent a second claim set. A user API key and a team admin key are refused. The page says those credentials do not act as the installation.

The holder stores the Origin App's Ed25519 private key. The token that comes back starts with `oit_`, expires at most 15 minutes after creation, and is what drains use. A user API key and a team admin key stay refused. The wire contract names the Origin app JWT. The header is `alg` `EdDSA` and `kid` is the app id. The installation token expires within 15 minutes and never later than that JWT.

Origin verifies the app JWT, as GitHub does for a GitHub App. The person creates the Origin App in their Cursor namespace. Origin generates the key pair and keeps the public key. The person uploads the private key and the app id to the holder. The holder mints one test token before it saves the installation.

After a failed test mint the form keeps the app id and never the key. The person uploads the key again on each attempt. Each attempt is judged alone, so a different key on a retry is a new attempt. Nothing is stored until a test mint succeeds.

Before it calls Origin, the box checks that the upload parses as an Ed25519 private key. An upload that does not parse is refused, and the refusal says the key is malformed. Once the key parses, a failed test mint shows Origin's own error text.

After any failure the form keeps the app id. A timeout or a 5xx says Origin could not be reached and to try again. That message is different from a rejection.

Origin token expiry and refresh: the same on-demand rule applies to Origin as to GitHub and GitLab. The box mints when the cache is missing or past `expires_at`. There is no refresh timer. The call in progress keeps the token it started with. A drain that runs longer than 15 minutes does not abort. Its next Origin call mints a new token.

Drains call the Origin API at `https://api.cursor.com/v1/origin` for pull requests, commits, and checks. The CI pull reads Origin check runs. It does not read GitHub Actions for a `cursor.com` repository. A `repo_url` of `cursor.com/codebase/{owner}/{repo}` with no Origin installation fails before `gh` runs, and the failure says the remote is hosted on Cursor Origin.

A repository that Origin mirrors from GitHub keeps its `repo_url` on `github.com` and uses the GitHub connector. This box does not detect the mirror. A person who changes `repo_url` from `github.com/…` to `cursor.com/…` has named Origin as the source of truth. The box does not call GitHub or `gh` for that repository. With no Origin installation the call fails before `gh`.

A person who sets `repo_url` to `cursor.com` has named Origin as the source of truth. Deciding whether that repository is a GitHub mirror is a non-goal, and the person keeps `repo_url` on the host that is the source of truth. The box does not call GitHub or `gh` for it. A `cursor.com` repository with no Origin installation fails before `gh`.

A rate limit records `origin_rate_limited` with the reset, and no further Origin call for that identity runs before it.

### Acceptance

- A `cursor.com` repository with no Origin installation never invokes `gh`.
- Changing `repo_url` to `cursor.com` does not make the box call GitHub or `gh`.
- The stored Origin secret is an Ed25519 private key. The minted token starts with `oit_` and expires within 15 minutes.
- A user API key is refused at install.
- Check runs are read from Origin. A green GitHub Actions conclusion does not attest a `cursor.com` head.
- A mirrored GitHub repository whose `repo_url` is still `github.com` stays on the GitHub connector.
- A drain whose Origin token expires mid-run mints a new token on its next Origin call and does not abort.
- An install whose test token mint fails saves no installation and names Origin's error.
- After a failed test mint the box holds no copy of the uploaded key, and the form still shows the app id.
- An upload that does not parse as an Ed25519 private key is refused as malformed, and no call to Origin is made.
- A test mint that times out or gets a 5xx says Origin could not be reached, and a rejection shows Origin's error text.

## Drains and CI

<!-- buildable -->

`gbfleet` and `ci_pull` are the callers. A correct token function that nothing calls is not done.

The drain asks this box for a token for the repository it is about to touch. The box mints from a key it holds, or returns a cached org token, or pulls one. The drain start line names the connector and the holder. Built-by, reviewed-by, and merged-by on the item stay the Graphban agent and the Graphban reviewer.

Two drains that need a token at the same moment each mint their own. Both tokens are valid. The cache keeps whichever arrived last. The box does not make them take turns.

When the holder cannot be reached, the drain does not fall back to a person's `gh` login, `GITHUB_TOKEN`, or `CURSOR_API_KEY`. The refusal names the holder and the last error. Work that needs no forge call continues.

`backend/app/services/rules_recommend.py` reads pull-request titles with the same token. An unauthenticated `GET /repos/{repo}/pulls` is no longer the GitHub source. A missing token reports the source `not_available` with the holder reason, not an empty title list presented as "no pattern."

### Acceptance

- Removing the token call from `ci_pull` fails a test that expects `suite_green` from a faked green check.
- Removing the token call from the drain's pull-request path fails a test that expects the pull request to open.
- A drain whose holder returns 403 does not shell out to `gh`.
- The start line of a drain that used an org token names the org as the holder.
- `rules_recommend` with no token reports `not_available` and proposes nothing from GitHub.
- Two token requests for one repository that overlap with an empty cache both return a token, and neither waits for the other.

## Linear on the record

<!-- buildable -->

The existing Linear link becomes a tracker installation. `backend/app/services/linear.py` keeps the OAuth client, the encrypted token, the webhook, and the constrained write-back. The marketplace reads that row. The person does not reconnect.

The shelf is `tracker`. The connector is `linear`. The holder is the box that completed OAuth. Grants name the Linear team and the Graphban projects that already receive issues from it. The fingerprint is the token fingerprint the status route can already show without returning the token.

The tracker stays authoritative. Status, comments, and assignee write back. Description does not. Unlink still leaves mirrored rows, as `DELETE /api/linear/link` does today.

The console can publish the catalog row (workspace, teams, fingerprint, grants) so a new deployment sees that the org has Linear. This PRD does not copy the Linear token to the org and does not move the webhook. A new deployment shows that row and does not call Linear. Showing the row is not a connect. It does not start consent. The token stays on the box that completed OAuth.

A new deployment shows the Linear catalog row and does not call Linear. This PRD shows Linear from the link that already exists and does not transfer that token to the org, and a deployment acts only when it holds the key or the org does.

On a deployment that does not hold the token, the Linear row is read-only. It names the deployment that holds the token and offers no actions. That deployment makes no Linear call.

Losing the box that completed OAuth is an accepted risk. The org holds no backup of the Linear token. Recovery is a new Linear OAuth on another box, and that box becomes the holder. Mirrored rows stay. A person removes the old catalog row on the console.

A new OAuth does not invalidate mirrored rows and does not mark them stale. The rows stay as they are, as unlink leaves them today. The new link matches them by Linear issue id, and they sync again. The page shows no stale marker.

### Acceptance

- An org that already completed Linear OAuth shows a `linear` installation on the tracker shelf without a new consent.
- The marketplace status call returns the fingerprint and never the token.
- A status write-back still maps Linear's state type through `LINEAR_STATE_TYPE_TO_STATUS`.
- A description edit in Graphban is not sent to Linear.
- Publishing the catalog does not add a credential row on the console.
- On a deployment that does not hold the token, the Linear row names the holding deployment, renders no action, and makes no Linear call.
- A new Linear OAuth on another box makes that box the holder and keeps the mirrored rows.
- After a new Linear OAuth, a mirrored row whose Linear issue id matches an incoming issue is updated in place and no second row is created.

## Acceptance criteria

<!-- framing -->

- The forge shelf can hold a GitHub App, a GitLab service account, and an Origin App, each with one holder.
- A new linked deployment pulls the catalog and acts only by minting locally or by pulling a short-lived token.
- The credential call is the transfer. The box sends the secret it holds, once. A later upload is a rotation and includes the current fingerprint. A wrong or missing fingerprint leaves the stored secret as it is. A box that has lost its copy, while the org still holds the key, pulls short-lived tokens and does not run consent again. A lost org secret is a new consent.
- A failed pull is `unknown` and keeps the last catalog. No `since` is a snapshot, and `installations: []` means the shelf is empty and replaces the cache. A `since` at the current revision is a delta with an empty `installations` and an empty `removed`, and the cache stays. One uninstall arrives as that id in `removed`.
- `ci_pull` and `gbfleet` use the holder and do not fall back to a person's forge login.
- Linear appears on the tracker shelf from the existing link, and its token stays on that box.
- Jira, Trello, and Slack are absent from the installed list, and the record's shelf field still accepts `destination` so a later connector is not a new table.
- The wire contract is `docs/installations-contract.md` (draft 1). Draft 1 is the contract. That file wins wherever it and this PRD differ, including while the file is draft and nothing in it is served. This PRD is not a second contract.
- An Origin token starts with `oit_` and expires within 15 minutes. GitHub and GitLab tokens expire within one hour.
- `org_secret_missing` or `unknown_installation` on a token pull stops further pulls and says the org secret is gone. A person starts the new consent. The box does not start it, and the console does not dial the box.
