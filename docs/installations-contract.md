<!-- Read-only copy. The normative file is asc-me/graphban-control docs/installations-contract.md (merged in graphban-control PR #708). Draft 1 is frozen by GRPH-P136 and GBC-P32; change it there first, then copy it here unchanged. -->

# Installations sync — draft 1

**Status:** draft. Nothing in this file is served. `docs/contract.md` stays the
description of routes that already exist, and its served table does not list
these calls. When this draft is implemented, the console's
`GET /api/sync/contract` grows an `installations` field and the served table
gains a row. Until that field is present, a box reads the installations
catalog as `unknown`.

**Normative for:** [GBC-P32](https://github.com/asc-me/graphban-control) The org
integrations marketplace, and [GRPH-P136](https://github.com/asc-me/graphban)
Marketplace installations on the box. Where either PRD and this file differ,
this file wins.

The console stores the catalog and any org-held secret in its own database.
It does not open the product database, and it does not open a connection to a
box. The box pulls.

## Invariants

1. **The box pushes and pulls. The console never reaches in.** No relay, no
   reverse tunnel, no remote exec.
2. **The catalog carries no secret.** A private key, a personal access token,
   a service-account token, and an app credential travel only on
   `POST /api/sync/installations/{id}/credential`. A catalog body that contains
   one is refused and stores nothing.
3. **One holder mints.** `holder` is `org` or `box`. A mint from the console
   happens only when `holder` is `org`. The stored secret is never the token
   that comes back.
4. **Omitted is not empty.** A field an older box does not send, and a console
   that does not serve this draft, is `unknown`. An empty installation list is
   a claim that the snapshot succeeded and the shelf has nothing on it.
5. **A delta is not a snapshot.** `installations: []` on a delta means nothing
   changed. `installations: []` on a snapshot means nothing is installed.
6. **Unknown connector and shelf are refused.** They are not stored as a forge
   and not dropped.

## Auth

Same credential as the other box-facing sync calls. Reach is read again on
every request, never cached.

- A deployment token, `Authorization: Bearer gb_dep_…`. The catalog is the
  installations granted to projects this deployment's engineer can reach.
  `X-Cloud-Project` is not required on the catalog GET. A write that names a
  project the engineer cannot reach is `403 {detail: "no_project_access", projects: [id]}`.
  An unknown project id uses that same answer.
- A legacy `gb_sync_` key, `X-API-Key: <key>`, pinned to its one project. It
  sees and writes only that project. Naming another project is
  `403 {detail: "no_project_access", projects: [id]}`.

| Refusal | When |
| --- | --- |
| `401 {detail: "A sync credential is required."}` | no credential, or one the console does not know |
| `401 {detail: "token_revoked"}` / `401 {detail: "seat_removed"}` | the deployment token is revoked or the seat is gone |
| `503 {detail: "The org was unreachable."}` | the console's database is down |

A refusal stores nothing. `detail` is the code the box branches on. Facts the
box needs are sibling fields. There is no separate `error` field.

`X-Sync-Contract`, when sent, is a version whose major must be `1`, as for
project sync. Any other major is
`422 {detail: "contract", field: "X-Sync-Contract"}` and stores nothing.
Omitting the header means this contract.

## Catalog record

An installation row, in a snapshot or a delta, is:

| Field | Meaning |
| --- | --- |
| `id` | Stable id. Survives a catalog edit. Dies on delete. |
| `shelf` | `forge`, `tracker`, or `destination`. |
| `connector` | `github`, `gitlab`, `origin`, or `linear` in this draft. |
| `account` | Label only. GitHub org, GitLab top-level group, Origin namespace, or Linear workspace. |
| `permissions` | The list the holder was granted. Never a secret. |
| `grants` | `[{project, repo, reach}]`. `repo` is `host/owner/name`. `reach` is `reachable`, `unreachable`, or `unknown`. |
| `holder` | `org` or `box`. |
| `holder_deployment` | Present when `holder` is `box`: the deployment id that holds the key. Omitted when `holder` is `org`. |
| `local_copy` | `true` only when a person kept a copy on a box after the org became the holder. |
| `fingerprint` | Fingerprint of the secret the org holds, or `null` when it does not hold one. |
| `expiry` | Expiry of the stored credential when the connector has one, else `null`. |
| `base_hash` | The catalog version currently stored. |
| `rate_limited` | Omitted when the holder is not in a forge backoff. Otherwise `{reset_at, limit, identity}`. |

`base_hash` is the hash of the whole catalog row: account label, permission
list, grants, holder, and fingerprint. Any change to a row changes its
`base_hash` and raises the catalog revision. The changed row arrives in the
next delta. There is no change to a row that keeps its `base_hash`.

`linear` may appear in the catalog. A credential call for `linear` is refused.
The Linear token stays on the box that completed OAuth.

## `GET /api/sync/installations`

Query: `since` optional, a catalog revision the box already applied.

Answer `200`:

```json
{"revision": 4, "mode": "snapshot", "installations": []}
```

or, when `since` is present:

```json
{"revision": 4, "mode": "delta", "installations": [], "removed": []}
```

- No `since`: `mode` is `snapshot`. `installations` is the full list this
  credential can see. `removed` is omitted. An empty `installations` means
  nothing is installed. The box replaces its cache with this list.
- `since` equal to a revision the console still remembers, and older than
  `revision`: `mode` is `delta`. `installations` are the rows that changed
  after `since`, each the full current row. `removed` is the ids deleted after
  `since`. The box applies those and keeps every other cached row.
- `since` older than `revision`, with `installations` `[]` and `removed`
  `[]`: the catalog version moved and the body shows nothing. The box does
  not apply that body. It discards `since` and snapshots. A row whose
  `base_hash` changed arrives as a full row in `installations`.
- `since` equal to `revision`: `mode` is `delta`, `installations` is `[]`,
  `removed` is `[]`. Nothing changed. The box does not clear its cache.
- `since` that the console does not remember, including one ahead of
  `revision`: `409 {detail: "unknown_revision", revision}`. Nothing in the
  body is a catalog. The box discards `since` and snapshots. There is no time limit on a
remembered revision. A `since` the console still remembers, however old, stays
a delta of the changes since then. A snapshot is the current catalog, so the
edits the box missed are not replayed. A snapshot that fails is `unknown` and
the box keeps the last cache.

A delta without `removed` is malformed. The box does not apply it, keeps its
cache, shows a named `unknown`, and snapshots on the next pull.

A timeout, a `5xx`, or a console that answers `404` because this draft is not
served yet is `unknown`. The box keeps its last cache. It does not show an
empty shelf.

`revision` is a monotonic integer for the org's catalog. It starts at `0`
when the org has never stored an installation. It increments on every stored
catalog write, credential transfer, rotation, and delete.

## `POST /api/sync/installations`

Publishes or updates one catalog row. Body:

```json
{"id": null, "shelf": "forge", "connector": "github", "account": "acme",
 "permissions": ["contents:write", "pull_requests:write", "checks:read",
                 "actions:read", "metadata:read"],
 "grants": [{"project": "prj_…", "repo": "github.com/acme/app"}],
 "parent_hash": null, "base_hash": "…"}
```

`id` is null only for the first publish. `base_hash` is the version being
pushed. `parent_hash` is the version the change was made from, and null only
when the box holds no console version of this id.

Any secret-shaped field (`secret`, `token`, `private_key`, `credential`,
`pat`) is `400 {detail: "secret_not_in_catalog"}` and stores nothing.

| Refusal | When |
| --- | --- |
| `400 {detail: "secret_not_in_catalog"}` | the body carries a secret field |
| `400 {detail: "unknown_connector", connector}` | `connector` outside `github`, `gitlab`, `origin`, `linear` |
| `400 {detail: "unknown_shelf", shelf}` | `shelf` outside `forge`, `tracker`, `destination` |
| `409 {detail: "stale_base_hash", current_hash}` | `parent_hash` is not the current version. The console does not merge |
| `409 {detail: "unknown_parent"}` | `parent_hash` names a version never stored or already purged. The box keeps its copy and does not push it again by itself |
| `422 {detail, field}` | a required field is missing. Stores nothing |

Answer `200 {id, base_hash, revision, stored}`. `stored: false` when this
`base_hash` is already the current version, so a lost response is safe to
retry. A first publish returns the new `id`.

Publishing the catalog does not change `holder` and does not store a secret.
A new row's `holder` is `box`, and `holder_deployment` is the calling
deployment, until a credential transfer.

## `POST /api/sync/installations/{id}/credential`

Transfers the holder to the org, or rotates the org-held secret. Body:
`{secret, fingerprint?}`. `fingerprint` is required when the org already holds
a secret, and it must equal the current fingerprint.

The secret is encrypted at rest. The response is `{fingerprint, holder: "org", revision}`.
The catalog GET still omits the secret. The box deletes its copy after
`200` unless the person set `local_copy` on a following catalog push.

A lost response is retried with the same secret. When that retry finds the
org already holds the secret and the box has not yet stored a fingerprint,
the answer is `409 {detail: "holder_set", fingerprint}` and the stored secret
is unchanged. The box treats that answer as landed: it keeps the fingerprint,
deletes its copy unless `local_copy` is set, and does not send the secret
again. A rotation that sends a wrong fingerprint is the same status and is
not landed. Until the box has stored a fingerprint, every send of the
secret is that retry, including a person starting the transfer again. It
is not a rotation. A rotation happens only after a fingerprint is stored,
and the body includes that fingerprint. A send before a fingerprint is
stored does not carry a new secret. A body whose fingerprint is not the
current one does not land, and the stored secret stays as it is. The person
can send the rotation again with the current fingerprint. The box retries a
lost credential response on the same backoff as its other sync outbox. There
is no separate timeout and no maximum count. A retry that has not landed stays
queued and keeps the secret. It does not switch to another credential.

| Refusal | When |
| --- | --- |
| `400 {detail: "linear_credential_stays_on_box"}` | `connector` is `linear`. Stores nothing |
| `400 {detail: "gitlab_service_account_required"}` | the GitLab secret is a user PAT or a group access token. Stores nothing |
| `400 {detail: "origin_installation_required"}` | the Origin secret is not the app's Ed25519 private key. A user API key or a team admin key stores nothing |
| `409 {detail: "holder_set", fingerprint}` | the org already holds a secret and `fingerprint` is missing or wrong. The stored secret is unchanged |
| `404 {detail: "unknown_installation"}` | the id is not in this org |

## `POST /api/sync/installations/{id}/token`

Body `{repo}` where `repo` is `host/owner/name` and one of the installation's
grants. The console mints from the secret it holds and returns
`{token, expires_at, forge}`. `expires_at` is at most one hour out for
`github` and `gitlab`, and at most 15 minutes out for `origin`. The token
is not the stored secret and is not written into the catalog. The box
mints when its cache has no token or the token is past `expires_at`. A
call inside that window uses the cached token. There is no refresh timer. The call in progress keeps the token it started with. A `401` or `403` on a cached token drops that cache and mints once. If that mint fails, or the forge rejects the new token, the drain fails with that reason and does not switch to another credential.

| Connector | What comes back |
| --- | --- |
| `github` | A repository installation token for the App. Permissions are the row's permissions: Contents read and write, Pull requests read and write, Checks read, Actions read, Metadata read. |
| `gitlab` | A project access token for that project, expiring within one hour, created with the stored service-account token. |
| `origin` | An installation access token (`oit_…`) for that repository, expiring within 15 minutes. The console signs a short-lived app JWT with the stored Ed25519 private key and exchanges it at Origin's create-installation-access-token endpoint. The JWT header is `alg` `EdDSA` and `kid` the app id. The claims are `iss` the app id, `aud` `origin-apps`, and `exp` about five minutes. The installation token expires within 15 minutes and never later than that JWT. |
| `linear` | Not minted. `400 {detail: "linear_credential_stays_on_box"}`. |

| Refusal | When |
| --- | --- |
| `403 {detail: "holder_elsewhere", holder}` | `holder` is `box`. `holder` is that deployment id. The console makes no forge call |
| `403 {detail: "repo_not_granted", repo}` | `repo` is not one of the grants |
| `403 {detail: "gitlab_token_unavailable", reason}` | GitLab will not create a project access token. `reason` is GitLab's reason. The stored service-account token is not in the response |
| `404 {detail: "unknown_installation"}` | the id is not in this org |
| `409 {detail: "org_secret_missing"}` | `holder` is `org` and the org holds no secret. The console makes no forge call |
| `429 {detail: "rate_limited", reset_at}` | this installation is inside a forge backoff. The console does not call the forge again before `reset_at` |

`org_secret_missing` and `unknown_installation` are the answers that tell a
box the org cannot mint. A person starts consent again. The console does not
contact the box.

A forge rate-limit response is stored on the row as `rate_limited` and counts
as one forge call. The next mint before `reset_at` is the `429` above.

## `DELETE /api/sync/installations/{id}`

Removes the catalog row and deletes the org-held secret. Answer
`200 {id, revision, deleted: true}`. A second delete of the same id is
`404 {detail: "unknown_installation"}`.

The id then appears in `removed` for deltas whose `since` is before this
`revision`. A snapshot no longer includes it. Outstanding tokens are not
extended. The next mint is `unknown_installation`.

A deployment that still has `local_copy` keeps the copy it holds. The catalog
no longer claims the org holds it. The box tells that apart from a shelf that
was always empty by the `removed` entry on a delta, or by the id's absence
from a snapshot that still has a `revision` the box has seen increase. A
snapshot the box has never successfully read stays `unknown` even when
`installations` would have been empty.

## What this draft does not serve

Consent (the GitHub manifest callback, the GitLab service-account confirmation,
the Origin App install) is a browser session on the console, for an
installation whose holder is the org. It is not a sync call. A box-held
installation starts consent on that box. It does not send the browser to the
console. An org-held consent is the browser session the person starts on the
console. There is no box-to-console redirect. The console does not request the
box's address.

The GitLab service-account token is created in that confirmation and is sent
only on the credential call. It is never a field of the catalog body. A group
access token and a user PAT are refused. Consent adds the service account to
each granted project. A project it is not a member of is `unreachable`, and
the box learns that from GitLab. The grants are not only a local filter.

Jira, Trello, Confluence, and Slack have no connector value. A catalog push
that names one is `unknown_connector`.
