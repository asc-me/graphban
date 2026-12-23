# API reference

**This names every path the app serves** — 481 of the 481. The OpenAPI schema at **`/docs`**
is the schema (bodies and status codes). This page is where a route's *authority* is
explained, which a schema has no field for: why `code/health` accepts an agent key and
`fleet/presence` does not, why a share token is the only accepted credential in hosted mode.

A route added without a line here fails in CI on the PR that adds it.
`docs/completeness-baseline.json` records any path this page does not name, and that list
can only shrink.

Most endpoints are under `/api` (proxied by the web tier and served directly by the API).
Five public surfaces are mounted on the org host: `/{path_id}/feedback`,
`/{path_id}/issues`, `/{path_id}/requests`, `/{path_id}/roadmap`, and
`/{path_id}/t/{track_token}`.

**Auth legend:** **JWT** = `Authorization: Bearer <access-jwt>` · **MCP** = API key via
`X-API-Key` / `Authorization: Bearer gb_sk_…` · **public** = no auth (rate-limited).

## Health

| Method | Path | Auth |
| --- | --- | --- |
| GET | `/health` | none |

## Config

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/config` | none | Hosted mode and whether signup is open. The two switches the SPA needs before login. No secrets |

## Playbook pack (GRPH-1491, PRD GRPH-P65)

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/playbooks` | JWT or project API key | The skills, loops and playbooks this deployment publishes, as one payload: `version`, `git_sha` (the same `settings.resolved_git_sha` `/health` reports) and `files`, one `{path, kind, sha256, body}` per entry with `kind` skill\|loop\|playbook. Baked at build time into the image and the native release from `backend/scripts/gban_playbooks.json` (`scripts/gen_playbooks.py`). `AGENTS.md` and `CLAUDE.md` are never entries. 503 when the pack is missing or a body does not hash to its `sha256` — nothing is served rather than a half-trusted pack. Unauthenticated is 401: the bodies are not on the open endpoint |

## Auth

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/auth/login` | none | Email + password → access + refresh tokens. Writes one session row (GRPH-P137). Optional `machine_id` / `label`: present = a `cli` session naming that machine; absent = a `browser` session. Both tokens carry the session id as `sid` |
| POST | `/api/auth/register` | none | Create a user → tokens. `accept_license: true` is required (GRPH-2107): without it 422 `{detail: {field: "accept_license", code: "license_required", message}}` and no account is made. Records the current license version and time on the account. The invite-accept sign-up comes through here too. Queues the account's registration with Ascme Labs in the same transaction (GRPH-2108; sent in the background, never waited on) |
| GET | `/api/auth/license` | none | The shipped license text (`text/plain`) the sign-up box links to; `X-License-Version` names the version agreeing records |
| POST | `/api/auth/refresh` | none | Refresh token → new tokens. The `sid` stays the same across refreshes. A revoked or idle-expired session is 401 (`session revoked` / `session expired`). A token minted before sessions carries no `sid` and still refreshes on `tv` alone |
| POST | `/api/auth/password-reset` | none | Ask for a reset link. **Always 202 with the same body**, registered address or not — otherwise it is an account-enumeration oracle. Rate-limited on its own bucket so reset attempts cannot lock the account out of `login` |
| POST | `/api/auth/password-reset/confirm` | none | Spend the link once and set a new password → tokens. Every prior session is revoked |
| POST | `/api/cli/pair` | none | Start a `gban login --pair` device-code sign-in → `{device_code, user_code, expires_in, interval}`. `device_code` is the CLI's secret (stored hashed); `user_code` is what the human types. 10-minute life |
| POST | `/api/cli/pair/approve` | session | `{user_code}` — a signed-in human binds the code to **their own** user. 404 for unknown, expired, used or already-approved codes |
| POST | `/api/cli/pair/token` | none | `{device_code, machine_id?, label?}` → `{status: "pending"}` until approved, then `{status: "approved", access_token, refresh_token, email}` for the approving user, once. Redeeming writes one `cli` session naming `machine_id`. 400 for unknown, expired or spent codes |
| POST | `/api/machines/report` | session | `gban setup` / `gban doctor` report (GRPH-1442): `{machine_id, label, os, gban_version, gbfleet_version, bridge_token, harnesses[{name, installed, version, state: available\|not_signed_in\|bridge_not_running\|error\|not_probed, detail} or a bare name], project, lines[{status: PASS\|FAIL\|UNKNOWN, name, detail}]}, repo{path, remote}}`. `repo` (GRPH-2692, from `gban setup` / `gban adopt`, absent from `gban doctor`) is kept under the project's `repos`, keyed by its normalized remote (its path when it has none); a report without one keeps the repositories already recorded. Upserts the caller's machine by `machine_id` (the label never merges machines). Any FAIL line makes the report `failed`; no FAIL but any UNKNOWN (or no lines) makes it `unknown`; only an all-PASS report is `clean`, the second proof for quick-start step ③, which also lists every reporting machine under `machines[]`. 403/404 for a project the caller cannot read |
| GET | `/api/machines/harnesses` | session | What AI settings and the wizard may offer (GRPH-P106 Detection): per offered harness (`claude`, `grok`) reported installed on one of the caller's machines that is the server's own host (loopback, or the container's host address), its best state — `{name, label, installed, version, same_host, state: available\|not_signed_in\|bridge_not_running\|error, available, command, detail, machine}`. Selectable only when `available`; `bridge_not_running` carries the `command` that starts the bridge. Machines on other hosts offer nothing. Each row carries `token_held` (bool): whether a same-host report left a bridge token for one-click use; the token itself is never returned |
| POST | `/api/machines/harnesses/{name}/use` | session | One-click local harness (GRPH-2084), `?project_id=`: builds or reuses the `local_harness` credential from the bridge token a same-host `gban` report left (stored encrypted, never returned) and sets it on the project. 422 unless the harness is `available` or no token is held (the client falls back to pasting it), 403/404 for a project the caller cannot write |
| GET | `/api/machines/repos` | session | The project page's connected repositories (GRPH-2692), `?project_id=`: `{project_id, command, repos[{repo, listed, connected, machines[{id, machine, path, at}], command}]}` — each repository on the project's list (`repo_url` first) with every machine whose setup/adopt reported it, freshest first; a listed one nobody reported is `connected: false` with `command` (`gban adopt --project <id>`). A reported checkout not on the list (or with no remote, `repo: ""`) follows as `listed: false`. Every user's machines count. 403/404 for a project the caller cannot read |
| GET | `/api/machines` | session | The caller's machines, newest report first, with `state` (`clean`\|`failed`\|`unknown`), `fail_count` and per-project latest reports |
| DELETE | `/api/machines/{id}` | session | Remove one of the caller's machines (404 for anyone else's) |
| GET | `/api/auth/sessions` | JWT | The caller's sign-ins, newest first: `kind` (`cli`\|`browser`), machine, last activity (including use of any live key the session owns), `live_keys`, `state` (`active`\|`revoked`\|`expired`), and `current` for this token's session |
| POST | `/api/auth/sessions/{session_id}/revoke` | JWT | Sign out ONE of the caller's sessions (Settings' Sign out on a row). 404 for a row that is not theirs. A refresh of that session is then refused |
| POST | `/api/auth/session/logout` | JWT | Sign out the caller's CURRENT session only — what `gban logout` calls. The session is read from the access token. A token with no `sid` falls back to the `token_version` bump |
| POST | `/api/auth/logout` | JWT | Bump `token_version` and revoke every session the person has, so every access AND refresh token issued so far — on any device — stops validating immediately. Sign-out-everywhere; one machine's sign-out is `POST /api/auth/session/logout` |
| POST | `/api/auth/me/password` | JWT | Change the caller's password. Bumps `token_version`, so every previously issued token stops working, including the caller's, and returns a fresh pair so the caller stays signed in |
| GET | `/api/auth/me` | JWT | Current user: `id`, `name`, `handle`, `email`, `avatar`, `avatar2`, `avatar_pattern`, `initials`, and `api_keys` (`{count, projects}`: how many keys the caller holds and the names of the projects they are bound to), and license acceptance (GRPH-2107): `license_version_accepted`, `license_accepted_at`, `license_version_current`, `license_current` (false sends the web app to the accept screen) |
| POST | `/api/auth/me/license` | JWT | Agree to the license version that ships now: records the version and time, returns the `GET /api/auth/me` body. An account never registered (one that predates registration, or the `start.sh` / `graphban init` operator) is registered on this acceptance; the demo seed accounts never are (GRPH-2108). A session token only — API keys and agent credentials are never gated on acceptance. Declining has no route; the web app signs out |
| PATCH | `/api/auth/me` | JWT | `{name?, handle?, initials?, avatar?, avatar2?, avatar_pattern?}`, all or nothing (GRPH-1788). A refusal is 422 `{detail: {field, code, org?}}`: `handle_taken` (carries the org name, never a user id; an in-use handle and a held one answer identically), `handle_reserved`, `handle_invalid`, `name_required`, `initials_invalid`, `avatar_invalid`, `avatar2_invalid`, `avatar_pattern_invalid`. Hosted mode checks a new handle against every org the caller belongs to and writes 30-day holds on the old one; self-host checks the box. An unchanged handle is never re-validated. `avatar2` equal to `avatar` is stored null |
| GET | `/api/auth/me/handle-check` | JWT | `?handle=` returns `{handle, available, code, org}` for the caller's own orgs only. Rate-limited per user (429 past 30 a minute) |
| GET | `/api/auth/me/memberships` | JWT | Current user's project access |
| GET | `/api/me/alerts` | JWT | The caller's open alerts (GRPH-1527, P75 D4): `{unread, alerts: [{id, kind, project, project_tag, title, impact, drain, question, body, wait, ticket, prd, asked_by, created_at, read}]}`, newest first. `title` is the wait item's own title and `project_tag` its project's tag; `question` is the agent's full question. `impact` is derived, not stored: `drain_waiting` when `drain` is `live` for the item's PRD, else `blocks` when a ticket depends on the wait (`ticket` is non-null), else `question`. `drain` is `live`, `not_live` or `unknown`; `unknown` never yields `drain_waiting`. The only `kind` is `response_needed`: a decision wait was handed to a person (`needs_person=true`, or unanswered past `QUESTION_GRACE_SECONDS`). Answering the wait clears its alerts, so they drop out of this list and the count |
| POST | `/api/me/alerts/{alert_id}/read` | JWT | Mark one of the caller's alerts read and return the same body as `GET /api/me/alerts`. 404 for an id that is not the caller's |
| GET | `/api/me/push` | JWT | Whether browser push is set up on this deployment (GRPH-1528): `{configured, public_key}`. `configured` is false only when no key pair resolved: neither both `VAPID_*` keys nor the pair the server generates and stores on first start (GRPH-1582) |
| POST | `/api/me/push/subscribe` | JWT | Register this browser's Web Push subscription (`{endpoint, keys: {p256dh, auth}}`); the same endpoint is one row. 503 when push is not configured. Returns the `GET /api/me/push` body |
| POST | `/api/me/push/unsubscribe` | JWT | Remove the caller's subscription for `{endpoint}`. Returns the `GET /api/me/push` body |
| GET | `/api/https` | JWT | The box's own certificate authority (GRPH-1634): `{tier: "box-ca", ready, names: [{name, source: auto\|operator, origin}], outside_constraints (names the CA's Name Constraints, fixed at creation, do not permit), max_names, covered_names, leaf_not_after, ca_not_after, ca_certificate_path}`. Never a private key |
| GET | `/api/https/ca.crt` | none | The public CA certificate (PEM) to install on a device |
| POST | `/api/https/names` | JWT (self-host operator) | Add an operator name `{name}`; 422 with the reason for loopback, invalid, or the 33rd name. Returns the status body |
| DELETE | `/api/https/names/{name}` | JWT (self-host operator) | Remove an operator name; 422 for an automatic name, 404 if absent |
| GET | `/api/https/ask` | internal only | Caddy on-demand TLS `ask` (`?domain=`): 200 if the name is on the allowlist, else 404. 404 from a non-private client or a proxied request (`X-Forwarded-For`), as if it did not exist |
| POST | `/api/https/certificate` | JWT (self-host operator) | Bring your own certificate (GRPH-1637): `{certificate, key, box_address}` (PEM). 422 `{message, reasons: [{code, message}]}` naming each failed check separately — key does not match, address not covered, expired. An address that does not resolve here and a wildcard are accepted with `warnings`. Served with no restart. The key is stored encrypted and never returned. Returns the status body, whose `custom` block is the tier 2/3 state |
| DELETE | `/api/https/certificate` | JWT (self-host operator) | Stop using the uploaded or Let's Encrypt certificate: files and key removed, back to the box's own certificate, redirect off. 404 when neither is in use |
| POST | `/api/https/letsencrypt` | JWT (self-host operator) | Ask for a Let's Encrypt certificate for a public `{domain}` through Caddy ACME: `custom.state` pending, failed (with `reason`, current certificate still served) or active. 422 for a domain that is not public |
| PUT | `/api/https/redirect` | JWT (self-host operator) | `{enabled}`: the plain-http redirect to the box address. 422 `redirect_unavailable` while the box serves its own certificate |
| GET | `/api/https/redirect-check` | none (Caddy `forward_auth`) | 204 to serve a plain-http request; 307 to the stored box address (never the request's Host) while the redirect is on
| GET | `/api/auth/me/onboarding` | JWT | `{onboarding}`: the caller's quick-start progress (`quickstart_finished_at`, `quickstart_dismissed_at`, …), readable before any project exists. `null` is a new user, which is what opens the quick-start dialog; existing users were backfilled as finished. UI progress only — no setup step reads it (GRPH-1361) |
| PATCH | `/api/auth/me/onboarding` | JWT | `{mark: quickstart_finished\|quickstart_dismissed\|tour_completed\|tour_offered}` stamps `<mark>_at` and returns the merged document. Finish clears the top-bar chip; Finish later stops the dialog opening by itself. `tour_completed` (the app tour's Finish) also takes `skipped_stops`, the `data-tour` ids that user's nav had no anchor for, stored as `tour_skipped_stops` (at most 20 ids of 1–40 characters; GRPH-1363). `tour_offered` records that the one-time "Take the tour" toast was shown to a backfilled user (GRPH-1444). Any other mark or field, or `skipped_stops` with another mark, is 422 (GRPH-1361) |
| POST | `/api/auth/me/org-request` | JWT | `{name, email, note?}` — Request an org from a self-host deployment (GRPH-1364). Emails the operator (`ORG_REQUEST_TO`, else `PLATFORM_ADMIN_EMAILS`), then stamps `org_requested_at` and returns `{onboarding}`; a repeat overwrites the date. 422 for a blank name or an invalid email; 503, with nothing stored, when no operator address is configured or the relay fails |
| GET | `/api/auth/me/preferences` | JWT | This user's UI preference document (PRD-60 D1): `{saved, preferences}`. `saved: false` means the server has never held one — **not** the same answer as `saved: true` with `{}`, which means an empty document was written on purpose. The document comes back exactly as stored, with no server-side defaults filled in |
| PUT | `/api/auth/me/preferences` | JWT | Replace the whole document; last write wins across devices. Keys: `nav.collapsed`, `plan.condensed`, `tracker.layout` (`board`\|`list`), `tracker.board.columns` (`{status: shown\|collapsed\|hidden}`, keyed by real item statuses), `views.{tracker,prds}.saved[]` (`{id,label,status,window,hide}`) and `views.{tracker,prds}.default`. An unknown key — at any depth — or a value outside its vocabulary is 422 naming the field. A key not sent stays absent rather than materialising as a default. **Migration contract for clients:** the server copy wins. If `saved` is false, upload your localStorage values once and then stop writing them locally; if it is true, upload nothing and read the server copy — which is what stops a second device flattening the first one's layout. Not reachable with an agent API key: these are a human's UI settings |

## Projects

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/projects` | JWT | List projects (each carries its `tag`) |
| POST | `/api/projects` | JWT | Create a project. `tag` is optional — derived from `name` when omitted, refused with 422 when taken or malformed |
| POST | `/api/projects/{id}/links` | JWT (write) | Create a one-way link from this project to another on this deployment (GRPH-2575). Body `{to_project_id}`. 201 with the row (`id` `pjl_…`, both project ids, who created it, `created_at`, null `removed_*` while live, `rule_spec_ids` and `contract_spec_ids` as lists — empty means none attached, and `filing`: `open`). A repeat of a live direction is 200 with the original row and no second audit. One `create_project_link` event is written on each project's ledger. 422 when the project links to itself or `to_project_id` is blank; 404 when the caller cannot write the source or the target project does not exist. 403 `missing membership: write on project {id}` when the caller cannot write the target (GRPH-2576). Reopening a removed direction is 201 and writes the create again |
| GET | `/api/projects/{id}/links` | JWT (read) | `{results}` of links this project is an end of, including a removed one, each the row plus `direction` `out` (this project is the source) or `in` and `filing`. `filing` is `open`, or `the link from {from} to {to} is gone`. Not transitive. Empty `results` means this project has no link rows, which is not a removed link. 404 when the caller cannot read it |
| DELETE | `/api/projects/{id}/links/{link_id}` | JWT (read) | Remove a link this project is an end of (GRPH-2576). A person on either project may, including a read-only member. 200 with the row; `filing` says the link is gone. A repeat is 200 and writes no second `remove_project_link` event. The first removal writes one event on each project's ledger. Items already in the target stay. 404 for a stranger, a missing link, or a link that does not touch this project |
| GET | `/api/projects/summaries` | JWT | Project switcher rows for every project the caller can read: `item_count`, `agent_count` (roster, dismissed excluded), `live_agents` (heartbeat inside the presence TTL, not quarantined), `default_branch` (gitops `base_branch`; `null` is unset, never `main`) and `last_activity_at` (latest item change or audit event; `null` when there is none). Fixed statement count, whatever the item count. Archived projects are left out unless `?include_archived=true`, and each row carries `archived_at` (GRPH-1955) |
| GET | `/api/projects/tag-suggestion` | JWT | A free tag derived from a project name (`?name=`). Prefills the creation form |
| GET | `/api/projects/tag-check` | JWT | `{tag, available, reason}` for live form feedback (`?tag=`) |
| GET | `/api/projects/{id}/counts` | JWT | The badge numbers the shell renders, a few integers instead of the four full lists |
| GET | `/api/projects/{id}/setup` | JWT | The quick-start checklist, steps ⓪–④ plus step 5 (③ Connect your agent: ✓ only when a live `quickstart`-origin key for the project has `last_used`, with `proof: first_call`; `setup_project` still shows ①–④ only), each as `{step, status, detail, how}` with `status` done\|pending\|unknown (a check that could not run is `unknown` with a `reason`, never `done`), plus `offline`, `established_at` (GRPH-2342: set once, the first time the project has a reported machine, more than 20 items and an independent sign-off; never cleared, so Home stays graduated after a lapse) and the caller's `onboarding`. Ticks are server state; `onboarding` is dialog progress only (GRPH-1360) |
| GET | `/api/projects/{id}/waiting-on-you` | JWT (read) | Home's "Waiting on you" entries the counts read does not carry (GRPH-2342): `review_unsigned` (items in `review`, the Tracker's Review column) and `stalled_drains` `{count, drains, watcher}` — the open `drain_stuck` notices, one row per drain (`drain`, `reasons`, `prd_id`, `since`), `count` the list's length. While the stuck watcher has not reported within its own `every` plus the restart margin, `count` and `drains` are null: unknown, not zero. Triage and memory come from `/counts` (`triage_waiting`, `memory_to_review`) |
| GET | `/api/setup/instance` | JWT (instance admin) | Step ①'s "Is this box safe to expose?" read: booleans only (`jwt_secret_set`, `jwt_secret_strong`, `signup_open`, `secret_encryption_key_set`, `app_base_url_set`, `request_on_loopback`), never a value. Admin is the platform operator when hosted, otherwise anyone who owns a project; anyone else gets 403 with `rule_id: setup.posture_needs_instance_admin`. Warnings, not blockers (GRPH-1365) |
| POST | `/api/projects/{id}/setup/confirm` | JWT (write) | Stores one human decision: `{decision: workspace}`, `{decision: offline}` or `{decision: server, where: this_computer\|dedicated_server, address}`. Anything else is 422. Each is audited as a `setup_confirm` event (GRPH-1360) |
| POST | `/api/projects/{id}/retag` | JWT (write) | Move the project's tag. One UPDATE + one tag-history row + one audit event; **no other row in the database changes**. Retired tags are never reusable |
| PATCH | `/api/projects/{id}` | JWT | Update project config. **Not** the tag — changing that has to record tag history |
| PUT | `/api/projects/{id}/memory-write-mode` | JWT (write, person only) | The Rules page's change of `memory.write_mode` (`review`\|`auto`\|`trusted`). `{mode, reason}`; an empty reason is 422, an agent key is refused (`rules.person_adopts`). Recorded in the rule history as a `set_rule_toggle` event with old and new values (GRPH-1497). A `memory_write_mode` change through the PATCH above is recorded the same way, its `memory_write_mode_reason` optional |
| PUT | `/api/projects/{id}/publish-to-org` | JWT (owner or admin) | What a linked box publishes to the org for this project: `{specs?, item_digests?}` (bool, either or both; both default on). Any other member is 403. Each change is a `publish_to_org` activity event naming who changed which flag. An unlinked box publishes nothing whatever these say (GRPH-1674) |
| PUT | `/api/projects/{id}/watcher-opt-in-on-approval` | JWT (owner or admin) | `{on}` (bool, default off): PRDs that reach `approved` from now on start opted in to the standing watcher (`watcher_opt_in` true, `watcher_opt_in_source: "project_setting"`), unless a person already set that PRD's opt-in by hand. Never turns on `watcher_merge`. Turning it on or off changes no existing PRD. Any other member is a 403 naming `project.watcher_opt_in_on_approval_needs_admin`; an agent key is a 401. Each change is a `watcher_opt_in_on_approval` activity event (GRPH-2406) |
| POST | `/api/projects/{id}/archive` | JWT (owner or admin, person only) | Archive the project: `{reason}` (1–500 chars; empty is 422). It leaves `GET /api/projects`, the summaries and MCP `list_projects` unless `include_archived`; its tag, items, events and history stay readable by id. Claim, delegate, create and update on its items are 409 `project.archived_refuses_writes`, and its custom and adopted rules stop holding and recording. An agent key is 403 `project.archive_person_only`; another member is 403 `project.archive_needs_admin`. Idempotent; audited as `archive_project` (GRPH-1955) |
| POST | `/api/projects/{id}/unarchive` | JWT (owner or admin, person only) | Bring an archived project back; same gates as archive. Audited as `unarchive_project` (GRPH-1955) |
| DELETE | `/api/projects/{id}` | JWT (admin only, person only) | Permanently delete the project and everything scoped to it — the data is wiped, and the project's id and tag can be issued again to a new project. Admin only (GRPH-2500): the caller must hold owner or admin on the project AND be an admin of the deployment (hosted: an owner or admin of the project's org, or a platform operator; self-host: the box operator, or someone the operator made owner/admin of a project the operator owns). A project owner who is not one is 403 `project.delete_needs_admin`, told to archive instead. Deletes: its items, PRDs, memory, keys scoped to it, events, and the rows that hold its id without a foreign key (search chunks, sync state, alerts, watcher reports). Not reversible; archive is the reversible one. Returns `{deleted: true, id, tag, cloud_project_id}`. `cloud_project_id` is null unless the project was mapped to a linked console; when set, the console still holds its copy, which a local delete does not reach. Kept on purpose: LLM cost spans, and the `spec_publish` rows the next sync uses to withdraw published specs. An agent key is 403 `project.archive_person_only`; another member is 403 `project.delete_needs_admin`; a person with no seat is 404. Audited as `delete_project` on no project (GRPH-2421) |
| GET | `/api/projects/{id}/members` | JWT | List members (role/access) |
| GET | `/api/projects/{id}/triage` | JWT | Unified triage inbox: untriaged requests (bug/feature/enhancement, with likely duplicate and suggested PRD), blocked items (decision question/options or `waiting_on`) and unanswered collision clusters (`id` keyed by member set, `risk` serialize\|blocked). Blockers sort first; `counts` per tab (all/bugs/requests/blockers/collisions). Snoozed and decided rows are absent. A failing source is named in `failed_sources` while the others still return |
| GET | `/api/projects/{id}/gitops` | JWT | Live delivery contract (fetches the org when this box is linked). Unset is unmeasured, not `main` |
| PATCH | `/api/projects/{id}/gitops` | JWT | Project overlay / local columns. Omit = no change; JSON `null` = clear. Linked self-host is **403** |

## Gitops

Sparse process: org house + project overlay. Agents consume the resolved contract on `get_context`.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/orgs/{id}/gitops` | JWT (org member) | House process + every org project (identity only). Calls `resolve_org` |
| PATCH | `/api/orgs/{id}/gitops` | JWT (org admin) | House process. Overlay is the project PATCH |
| GET | `/api/orgs/{id}/entitlements` | JWT (org member) | Capacity-routing registry (PRD-62 S2): each entitlement with `headroom` (S3: derived `state`, verbatim `vendor_text`, `in_flight`, `spend` with `unreported` a count) and `declared_by`, the runners that declared it at `register_agent` — self-declared, not verified, and `declaration` says so. 402 / `quota_exceeded` off `team`/`enterprise` |
| POST | `/api/orgs/{id}/entitlements` | JWT (org admin) | Register one: `vendor`, `kind` (`subscription`/`api_key`/`cloud`/`local`), `owner_user_id` (required for a subscription), `runner`, `plan_label`, `reset_cadence`, `token_budget`, and `secret_ref` for `api_key`/`cloud` only — the NAME of the secret on the runner, never the key. Unknown fields are refused, never dropped; a secret on a subscription is refused here and by a CHECK constraint. 402 off `team`/`enterprise` |
| PATCH | `/api/orgs/{id}/entitlements/{entitlement_id}` | JWT (org admin) | Patch one; omitted fields unchanged, `null` clears. The result is re-validated, so a kind change cannot leave a subscription holding a `secret_ref` |
| GET | `/api/orgs/{org_id}/link-oversight` | JWT (org member) | Human oversight of PRD links (GRPH-P104 S5). Runs the stale sweep first, then lists every pending link request and open pair thread in the org: both PRDs (metadata only), their projects, `latest_kind`, `age_seconds`, each `suggested_item`'s outcome, unanswered questions, a `stale` flag and `can_decide`. An org owner or admin sees every link in the org; a member sees links touching a project they read. `stale_after_hours` is the org's setting |
| PUT | `/api/orgs/{org_id}/link-oversight/stale-age` | JWT (org owner/admin) | Set `{hours}` (at least 1, default 72): how long a pending request, unanswered question or undecided suggestion may sit before it is flagged and a `link_stale` alert is raised to the receiving PRD's owner (P75 rule), else the org's owners |
| POST | `/api/prd-links/{link_id}/accept` | JWT (write on the receiving project) | A person accepts a pending link request. Audited as `prd_link_accept` |
| POST | `/api/prd-links/{link_id}/decline` | JWT (write on the receiving project) | Decline with `{reason}`. Audited as `prd_link_decline` |
| POST | `/api/prd-links/{link_id}/messages/{message_id}/answer` | JWT (write on one side) | Answer a `question` with `{body}`: a reply on the thread. 422 when the thread is read-only |
| POST | `/api/prd-links/{link_id}/messages/{message_id}/file` | JWT (write on the receiving project) | File a `suggested_item` as an item in the receiving project, with the person's own access. Audited as `prd_link_suggestion_filed` |
| POST | `/api/prd-links/{link_id}/messages/{message_id}/decline` | JWT (write on the receiving project) | Decline a `suggested_item` with `{reason}`. Audited as `prd_link_suggestion_declined` |
| GET | `/api/sync/gitops` | MCP (sync key) | Cloud receiver. `resolve_local` of `targets[0]` — never outbound, never a query-string project |

## Cloud link and the Organization window (GRPH-1223)

Linking acts on the whole deployment, so it is a **box admin** act: on a self-host, the box's
first account (its operator) or someone they made owner/admin of a project they own; on a hosted
box, a platform operator. Anyone else is refused `403` with `rule_id: sync.link_needs_box_admin`
(`code_sync.is_box_admin`). Owning a project you created yourself does not count.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/sync/link` | JWT (box admin) | Link this box to a cloud org with a `sync` key (encrypted at rest; a blank key on a re-link keeps the stored one) |
| DELETE | `/api/sync/link` | JWT (box admin) | Unlink — stops all sync; deletes the deployment token and every `sync_project` mapping, so each project is local only again; local data untouched |
| POST | `/api/sync/link/start` | JWT (box admin) | Sign this deployment in (GRPH-1517, P67 L2). Body `{label?, console_url?}` (`SYNC_CLOUD_URL` wins when set). Relays the console's `POST /api/sync/device/start` with `{label, host}`, plus `legacy_key_id` (the migrated key's public prefix, never the secret) only while the link has a `legacy_key`. Returns `started {user_code, verification_url, expires_at, interval}`, `refused {reason}` or `unknown {reason}` (network error, timeout, 5xx). Stores only the sign-in in flight. `422` with no console URL |
| GET | `/api/sync/link/poll` | JWT (box admin) | The console's answer to the sign-in in flight: exactly one of `approved {org, email}`, `pending`, `refused {reason: declined \| expired \| not_member \| no_seat}` (a code the console does not know is `expired`), `unknown {reason}`. **Only approved writes anything**: the token (encrypted), `org`, `linked_email`, and it clears `legacy_key`; mappings are kept. A network error, timeout or 5xx is unknown, never refused, and stores nothing. `404` when no sign-in is in flight |
| GET | `/api/sync/projects` | JWT (box admin) | The cloud projects the linked engineer can reach, read live from the console with the token: `{status: ok, projects: [{id, name}]}` (possibly empty), `refused {reason}` (a definite 4xx) or `unknown {reason}` (network error, timeout, 408/425/429, 5xx) — never an empty `ok` for an unreachable console. Also returns `mapping`, the stored local → cloud map with each project's last push result, and `local`, one row per local project: `sync_level` (`sync`, `digests`, or `local` — no row is `local`, never digests), `cloud_permission`, `backfill` (`{state: off}` when `sync_level` is `local` or `digests`, so a cleared manifest is not reported as `running`; at `sync`, `total`, `confirmed`, `parked`, and `state` of `running`, `done`, `parked`, or `refused`), `queued`, `parked` (`count` and `reasons`), `backlog_bytes`, `backlog_full` (`true` when the outbox table is at its 100 MB cap, `false` when that table was measured under it, null when this read did not measure it — null is not under the cap), `held_by` (`budget`, `retry_after`, `contract`, or null), `last_push_at`, `last_push_result` (`ok`, `refused`, `unknown`, or null). `unknown` stays `unknown`. `409` when not signed in |
| PUT | `/api/sync/projects` | JWT (box admin) | Store the local → cloud mapping `{mappings: [{local_project_id, cloud_project_id}]}`, replacing the old one: a project left out is local only. `404` for an unknown local project, `422` for a blank cloud id (except on a legacy key link). Mappings survive a new sign-in; each is re-checked by its next push |
| PUT | `/api/sync/projects/{id}` | JWT (box admin) | Set one project: `{sync_level?, cloud_permission?, create_in_org?, purge?, cloud_project_id?, cloud_project_tag?}`. `cloud_project_id` maps only this project to an existing cloud project (with `sync` or `digests`, not with `create_in_org`); re-pointing a syncing project is `422`. `sync_level` is `sync`, `digests`, or `local`. `cloud_permission` is `read_only`, `comments`, or `proposals`. `create_in_org` registers the local tag when the project has no cloud id and starts the backfill. `409` `{detail: tag_taken, owner_label}` stores no mapping and leaves an existing one in place. A non-admin is `403` (`sync.link_needs_box_admin`) before the body is judged. `404` unknown project, `422` for a level or permission the project cannot take |
| POST | `/api/sync/projects/{id}/retry-parked` | JWT (box admin) | Put this project's parked outbox rows back on the queue. Returns `{retried}` — how many were parked. `0` means the project was read and nothing was parked. A non-admin is `403`. `404` unknown project |
| GET | `/api/sync/budget` | JWT | The live flush budget `{bytes_per_min, requests_per_min}`. The env values (`SYNC_FLUSH_BYTES_PER_MIN` default 262144, `SYNC_FLUSH_REQUESTS_PER_MIN` default 30) are what the process started with. Any signed-in user can read it |
| PUT | `/api/sync/budget` | JWT (box admin) | Replace the live budget `{bytes_per_min, requests_per_min}` for this process. Negative is `422`. Zero is a real ceiling. A non-admin is `403` and the running budget is unchanged. Restart returns to the env defaults |
| GET | `/api/sync/org` | JWT | The Organization window: org `name`/`host`/`plan`, the linking credential's org `role`, `counts` (members, teams, org policy rules, deployments) and every deployment with `projects`, `here` and `last_sync_at`. Fetched from the cloud and cached 30 s. Unreachable → `reachable: false`, `unreachable_since` (first failure), the last known identity, **`counts: null`** and null deployment figures — never stale numbers shown as current — except this box's own `last_sync_at`. Linked answers also carry `can_unlink` — whether the *viewer* is a box admin (`role` is the linking credential's, not theirs). Unlinked → `{"linked": false}` and nothing else |
| GET | `/api/sync/org-overview` | MCP (sync key) | Cloud side of the above. The org is resolved from the credential's project, never the request; `404` for a non-sync key or a project in no org. Deployments are sync keys grouped by name ("one key is one deployment") |
| GET | `/api/sync/rule-decisions` | MCP (sync key) | Cloud side of the rule pull (GRPH-1297): the org's toggles with params, locks and applied profile as one versioned record (the version is a hash of the decisions). `404` for a non-sync key or a project in no org |
| POST | `/api/sync/rule-decisions/applied` | MCP (sync key) | The box reports the version it applied; the cloud's "last synced" is only ever this report. Deployments in `/api/sync/org-overview` carry `rules` (applied vs published version, `pending`, `overdue`) |
| POST | `/api/sync/pull-rules` | session (box admin) | BOX side: pull the org's published rule decisions, apply them as the org layer (project → org → platform, locks hold), then report the version applied — on demand; every `POST /api/sync/push` (and `graphban sync`) already does this as part of the sync, never failing the push. `409` when not linked, as `/push` |
| GET | `/api/orgs/{org_id}/destination` | JWT (org member) | The publish destination the org admin saved (GRPH-1761): `{url, branch, state, code_remote_match}`. `state` is `configured` only when both strings are set, otherwise `unconfigured`. Any org seat can read, including a role named `viewer`. Empty strings are unconfigured — there is no default remote or branch |
| PATCH | `/api/orgs/{org_id}/destination` | JWT (org admin) | Save `{url?, branch?}`. Owner or admin only; a member or a role named `viewer` is `403` and the stored pair is unchanged. A URL equal to a project's `repo_url` (the normalized `host/owner/name` form) is allowed. The console stores the pair and does not reach into a box |
| GET | `/api/sync/destination` | MCP (sync key) | Cloud side of the pull: `{url, branch}` for the credential's org. `404` when the credential has no org. An unconfigured org answers with empty strings — `404` means no org, not an empty pair |
| PUT | `/api/sync/destination` | JWT (box admin) | Box side, unlinked only: save `{path, branch}`. One pair for the deployment. Empty either field is `unconfigured` and no commit is attempted. A linked box is `403` (`the org admin owns the destination`) and the stored pair is unchanged. A non-admin is `403` and the pair is unchanged |
| POST | `/api/sync/destination/pull` | JWT (box admin) | Box side: pull the org pair now. The same pull runs on every sync and never fails the push. No answer (network, timeout, 5xx, 408) leaves the destination and the publishing flag as they were and records `pull.state: unknown` with a reason. A 4xx is `refused` and does not clear the pair. The same pair pulled again does not turn publishing off |

## Rules (PRD-61)

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/rules` | JWT (project reader) | The rule registry (`services/rules.py`): every delivery rule with its enforcement, typed enforcer and truth. Gitops rows carry the effective value and `source` from `gitops.resolve`; a gitops rule is `advisory` (or `unmeasured`), never `enforced` |
| GET | `/api/rules/contract` | JWT or agent API key (`X-API-Key` / `Bearer`) | The rule primitive contract this server runs (`rule_pack.contract()`): `api_version`, then each primitive's `id`, `level` and `params` (`name`, `type`, `required`). Read-only; the same JSON as the generated `docs/rule-primitive-contract.json` (`scripts/gen_rule_contract.py`) |
| GET | `/api/projects/{project_id}/paths/count` | JWT (project reader) | `?path=` repeated: prefixes or globs, read as the rules read them (a trailing glob on a prefix is ignored). Returns the number of files each matches in the project's indexed code graph; a project with no index answers `null`, never 0 (`code_graph.path_counts`). Read-only |
| GET | `/api/rules/exclusive_areas/preview` | JWT (project reader) | `?project_id=&path=` repeated: candidate `exclusive_areas` prefixes. Returns the open items they would serialise, computed by `collision.collision_clusters` with the candidate value. Read-only; writes no rule |
| GET | `/api/rules/flow` | JWT (project reader) | The registry placed on the Rules map's seven fixed stages (`rules.flow`): each stage's `state` is the weakest of its used rules, `not_used` only when every rule on it is unused under the project's gitops `model`, and `unmeasured` when no rule is registered. Unused rules stay listed with `used: false` |
| GET | `/api/rules/refusal-coverage` | JWT (project reader) | The "N of M refusal sites name their rule" number the build of this package published (`rules.refusal_coverage`, GRPH-1192): `{published, n, m, commit, published_at}`. Read from package data, never computed at request time; a build that did not publish returns `published: false` with null `n`, `m`, `commit` and `published_at` — not zero |
| GET | `/api/rules/recommended` | JWT (project reader) | Recommended-rules suggestions (`services/rules_recommend.py`): `suggestions[]` (`kind` value\|code\|rule\|proposal, `evidence[]`, `fingerprint`; `rule` adds `score`, `replay`, `effect` from the pack's observation mapping, `proposal` a redacted `report` for the library) and an always-present `sources[]` (`read` or `not_available` + reason such as `not_connected`). Computed on open, cached ~60s per project; never writes a rule, and a saved value suggestion is advisory |
| POST | `/api/rules/recommended/{id}/dismiss` | JWT (project writer) | Dismiss a suggestion for the project, keyed on id + evidence fingerprint; it returns when the evidence changes. 204, or 404 for an unknown id |
| GET | `/api/rules/recommended/dismissed` | JWT (project reader) | Suggestions currently dismissed against their present evidence, for the panel's "Show dismissed (N)" |
| DELETE | `/api/rules/recommended/{id}/dismiss` | JWT (project writer) | Restore a dismissed suggestion. 204, or 404 when it was not dismissed |
| GET | `/api/rules/observations` | JWT (project reader) | The fleet observations ledger (PRD-63 S1, `services/observations.py`), newest first: `observations[]`, `total`, and `counts` by kind for the whole filtered set. Filters `stage`, `kind` (422 on an unknown value), `limit`, `offset`. Rows hold ids and counts, never text |
| POST | `/api/rules/observations/backfill` | JWT (project writer) | Derive observations from the project's history (events, evidence, attestations). Idempotent; returns what it added by kind. Sabotage verdicts, reopenings and bounces are live-only — history cannot attribute or date them |
| GET | `/api/orgs/{org_id}/rules/observations` | JWT (org member) | The same ledger across the org's projects the caller can read |
| GET | `/api/rules/toggles` | JWT (project reader) | Library rule toggles (`services/rule_toggles.py`, PRD-P63 D4): `{library_loaded, toggles[]}`, each `{rule_id, stage, title, on, params, locked, locked_by}` where `on` and `params` are `{value, source}` and `source` is `project`, `org` or `platform default`. `library_loaded: false` means no rule pack is loaded — an empty list then is no library, not nothing adopted |
| PUT | `/api/rules/toggles/{rule_id}` | JWT (project owner/admin) | `?project_id=`. A project's own `on` and/or `params` (null clears, so it inherits); `reason` is required (422 without) and every change is a `set_rule_toggle` event with who and why. Every plan. 409 refusal `rules.org_lock_holds` when the org locked the rule; 403 `rules.toggle_needs_admin` for a member. JWT only, never an API key: a person adopts (D10) |
| PUT | `/api/rules/toggles` | JWT (project owner/admin) | `?project_id=`. Several of a project's own values at once (GRPH-1594): `{toggles: [{rule_id, on?, params?}], reason}`, applied all-or-nothing in one transaction. A params write keeps the params it does not name. One refusal rolls the whole batch back — nothing is applied — and the response names the rule it refused, prefixed `<rule_id>: ` in the server's words (409 `rules.org_lock_holds` with `refused_rule` in the refusal's meta; 404 an unknown rule; 422 a bad param). An empty list, a rule named twice or a missing `reason` is refused whole. Each rule gets its own `set_rule_toggle` event carrying the shared reason. An optional `gitops` patch (the `PATCH /api/projects/{id}/gitops` body) is applied in the same transaction (GRPH-1632): a refusal on the patch or on any rule writes neither. Returns `{toggles[]}` in the order written. The single-rule PUT stays |
| GET | `/api/projects/{id}/rules/custom` | JWT (project reader) | The project's custom rules (GRPH-1774, P91 D1): each `{rule_id: "custom.<slug>", primitive, stage, title, why, claims, params, state (observing\|active), author, reason, created_at, on, source: "custom" \| "org", scope: "project" \| "org", locked, override, unmeasured_reason}`. Includes the org's rules the project does not override (GRPH-1779, see docs/rules.md). Never another project's. `unmeasured_reason` is set when the primitive no longer loads (API major break, primitive gone): the rule is drawn UNMEASURED and resolves off |
| POST | `/api/projects/{id}/rules/custom` | JWT (project owner/admin) | A person authors a custom rule `{slug, primitive, title, why, reason, params?, claims?}`; validated by `rule_pack.validate_draft` (stage from the primitive contract), saved `active` at once. 422 on an invalid draft or a duplicate slug in this project (the same slug in another project is allowed). An agent API key is refused 403 naming `rules.person_adopts`. Resolves through `rule_toggles.resolve` / `/api/rules/toggles` with `source: custom` |
| GET | `/api/projects/{id}/rules/proposals` | JWT (project reader) | The project's rule proposals (GRPH-1775, P91 D2), optional `?status=open\|adopted\|dismissed\|superseded`: `{id, kind, rule_id, primitive, draft, params, citations, proposer, proposer_kind, direction, loosens, status}` |
| POST | `/api/projects/{id}/rules/proposals` | JWT (project writer) or agent key | Propose a rule change `{kind: new_rule\|turn_on\|tighten, citations, rule_id?, slug?, primitive?, title?, why?, params?, import_run?}`. A person's request is `proposer_kind: person`; with `import_run` it is an import run (`proposer: import:<run>`), and either may propose a loosening, returned flagged `loosens: true`. An API key is always an agent: only tightening. 201 with the proposal; a duplicate folds into the open one (citations appended, its id returned, `folded: true`). 422 when no citation, a citation does not resolve (a file absent at the cited commit, or a forge that could not be read, is a refusal), the draft fails `validate_draft`, the param has no comparator, the rule is an invariant, or `kind` turns a rule off / removes it; 404 when a `turn_on`/`tighten` names a rule that is not a library or custom rule of the project; 403 naming `rules.person_adopts` for an agent's loosening. A proposal dismissed with the same citations cannot be re-filed (422); a new citation reopens it |
| POST | `/api/projects/{id}/rules/proposals/adopt` | JWT (project owner/admin) | A person adopts proposals `{proposal_ids: [..], reason}` (GRPH-1776, P91 D4), all-or-nothing. A `new_rule` creates the custom rule in state `observing`; a `turn_on`/`tighten` applies to the library or custom rule (a custom rule turned on is `observing`). History (`adopt_rule_proposal` event) records `proposed by X (cited …), adopted by Y` and the reason; a batch adds one `adopt_rule_proposals` event. A batch containing a `loosens` proposal is 422 naming it; adopt it alone with its own reason. An agent key is 403 naming `rules.person_adopts`; there is no MCP tool |
| GET | `/api/projects/{id}/rules/import-runs` | JWT (project read) | Import runs, newest first (GRPH-1951, P92 D3): `[{id, commit, created_by, created_at, unread, unread_prose}]`, `unread` counting the sources the run could not read and `unread_prose` those still awaiting the customer's agent (GRPH-1952) |
| POST | `/api/projects/{id}/rules/import-runs` | JWT (project write) | Record an import run `{commit, sources_read, sources_unread, findings, files?, branch?}` (201, returns its report). `files` (path → text at `commit`) are the repo's structured sources; the server's parsers read them, read `branch`'s protection from the project's GitHub repo (unread when it cannot), and add their findings to the run (GRPH-1950, P92 D2). An agent's `external` through `propose_rule` is filed as guidance: only a parser records an EXTERNAL rule. Each finding has `bucket` (`proposed`\|`external`\|`gap`), `stage`, `quote`, `source {path, url?}`; a `proposed` one carries a `proposal` filed through the pipeline with proposer `import:<id>`, a `gap` one files guidance. A malformed finding is 422 and nothing is written; a finding the pipeline refuses (uncited, invariant, dismissed) is kept with `refused` and the rest are filed. A prose source (`CONTRIBUTING.md`, ADRs, `docs/architecture*`, `AGENTS.md`, `CLAUDE.md`, `.cursorrules`, `.github/copilot-instructions.md`) is always recorded unread with `reader: agent`, even if listed as read: only an agent attached through MCP `propose_rule` (`import_run`, `sources_read`) marks it read (GRPH-1952, P92 D4). `gban rules import --prose` opens such a run; `gban rules import` sends `files` through `/scan` (below) |
| POST | `/api/projects/{id}/rules/import-runs/scan` | JWT (project write) | `gban rules import` (GRPH-1953, P92 D5): `{commit, files, branch?, sources_unread?}`, the structured sources as the CLI read them at `commit` (`files` maps path to text). The server's parsers read them, branch protection is read from the project's GitHub repo (unread, naming the permission, when it cannot be), and the findings are compared with what the project holds: only new and tightened requirements are filed. A finding that says what an adopted rule says but cites another file is a `notice` finding labelled `source moved`; an adopted import rule no finding still supports is a `notice` labelled `source gone`. Notices file nothing, change no rule and cannot be adopted. 201, returns the run's report |
| GET | `/api/projects/{id}/rules/import-runs/{run_id}` | JWT (project read) | The run's report: `clean` (nothing unread, nothing refused), `sources_unread` first, then `findings` ordered by stage, then bucket (`proposed`, `external`, `gap`, then a rescan's `notice`), each with its quote, source, `refused` and its proposal |
| POST | `/api/projects/{id}/rules/import-runs/{run_id}/adopt` | JWT (project owner/admin) | Adopt the ticked findings `{finding_ids, reason}` as one batch through `rules/proposals/adopt` (pipeline D4): each rule starts `observing` and its history (`adopt_rule_proposal`, `meta.import_run`) names the run. A finding with no proposal (`external`, `gap` or refused) is 422; an agent key is 403 |
| GET | `/api/projects/{id}/rules/recommendation` | JWT (project read) | What the latest import run (or `?run_id=`) implies (GRPH-2415, P123): `level` is the usable pack profile whose `on` pins the run's filed proposals already hold the most of (a tie goes to the looser; `held`, `missing`, and `keep_current` for pins the project already beats, so the level never loosens them), with every profile's `scores`; `tightenings` are held values stricter than the rule would be under that level, plus custom rules a finding drafts, each with its file `citations`; `kept_outside` names `external` and `guidance` (a run's `gap`) findings; `conflicts` lists a rule two sources set differently, keeps the stricter value and cites both files; `detected` is every finding with its file citation, for the setup wizard. `level` is null with `reason` when no pack is loaded or the project has no run. Reads only; a run of another project is 404 |
| POST | `/api/projects/{id}/rules/import-runs/preview` | JWT (project write) | What `gban adopt` (plan, and `--apply` before it writes) shows (GRPH-2438, P124): the same body as `.../import-runs/scan`, the same parsers and comparison, and `/rules/recommendation`'s answer for them (`level`, `tightenings`, `kept_outside`, ...), plus the scan's `findings`, `commit`, `clean`, `sources_read`/`sources_unread` and `expect` (`{profile, tightenings: [{rule_id, params}]}`, what `adopt-trial` takes). Also `governed`, `in_force` and `would` (GRPH-2439): on a project with rules in force (below) `governed: true` names those rules and `would` lists what the trial would have set; otherwise `governed: false`, `in_force: []`, `would: []`. **Persists nothing**: no import run, no finding, no proposal — the scan runs in a transaction that is rolled back, so `run_id` and row ids are null. Same authz and the same refusals (status and message) as the scan, never an empty success |
| POST | `/api/projects/{id}/rules/adopt-trial` | JWT (project owner/admin, a person) | `gban adopt --apply`'s last step (GRPH-2416, P123): `{run_id?, reason?}` applies what `/rules/recommendation` names for that run (the latest when omitted) — the level's `on` pins, bar `keep_current`, and the library `tightenings` — with **every rule observing**, and adopts the run's open custom-rule proposals (which start observing). Nothing it applies blocks a claim, a review or a merge. Returns `applied` (= `observing`), `custom_rules`, `left` (each with `why`: kept stricter, an off pin, or a rule that cannot observe), `skipped_locked`, `kept_outside` and `drift: false`. All-or-nothing for the library rules; an `apply_rule_profile` event carries `observe: true`. `expect` (GRPH-2438: the preview's `{profile, tightenings: [{rule_id, params}]}`) applies only when the run's recommendation equals it; otherwise nothing is applied and it returns 200 `{applied: false, drift: true, previewed, now}` — a rule the person was not shown is never applied. **A governed project is never changed** (GRPH-2439, P124): when any rule the project itself turned on is enforcing — a library rule whose `on` is the project's own and is active, or an active project custom rule; rules always in force, org-locked rules and rules the org turned on do not count — it writes nothing and returns 200 `{applied: false, governed: true, in_force: [rule_id], would: [{rule_id, now: {on, params, state} \| null, trial: {on: true, state: "observing", params?}}]}`. Not an error: the adopt still completes. Otherwise the answer carries `governed: false` |
| POST | `/api/projects/{id}/rules/proposals/{proposal_id}/dismiss` | JWT (project owner/admin) | A person dismisses an open proposal `{reason}`; same refusals as adopt |
| GET | `/api/orgs/{id}/rules/proposals` | JWT (org admin, premium) | Open proposals from every project in the org (GRPH-1808, P91 D7), each with `project_id`, `project_name` and `overrides` (projects already holding their own value for the rule). Default `?status=open` leaves out what an org admin dismissed for the org; `?status=dismissed` is the org's Dismissed list; other statuses filter on the project's status. 402 naming the entitlement on a non-premium org; 403 for a project admin who is not an org admin; an agent key is 403 naming `rules.person_adopts` |
| POST | `/api/orgs/{id}/rules/proposals/adopt` | JWT (org admin, premium) | Adopt at org scope, for every project: `{ids, reason, dry_run?}`, all-or-nothing in one transaction. A `loosens` proposal is 422 in a batch (adopt alone). Each result lists `overrides` (projects that already have their own value, whose value wins) and `projects_changed`; `dry_run` returns that without adopting. One `adopt_rule_proposals` event names every project changed. Also adopts what a project dismissed |
| POST | `/api/orgs/{id}/rules/proposals/{proposal_id}/dismiss` | JWT (org admin, premium) | Dismiss for the org only `{reason}`: records `org_dismissed_by`, `org_dismissed_reason`, `org_dismissed_at`; the proposal leaves the org's open list but stays `open` in its project, whose admins can still adopt it. The project's proposal list carries the three fields |
| GET / POST | `/api/orgs/{id}/rules/custom` | JWT (org admin, premium) | List / create the org's custom rules (same body as the project route). Locking an org rule that is still `observing` is 422 naming `observing`; promote it first |
| GET | `/api/projects/{id}/rules/guidance` | JWT (project reader) | Guidance filed for the project (GRPH-1780, P91 D8), optional `?status=open\|adopted\|dismissed`. Guidance is filed with `kind: guidance` (`stage`, `label`, `text`, `citations`) on the proposals POST |
| POST | `/api/projects/{id}/rules/guidance/{gid}/{decision}` | JWT (project writer, a person) | `decision` is `adopt` or `dismiss`. Adopted guidance is advisory text in the delegation brief of an item in its stage. An agent key cannot reach it (`rules.person_adopts`) |
| POST | `/api/projects/{id}/rules/custom/{rule_id}/remove` | JWT (project owner/admin) | A person removes the project's own custom rule `{reason}`, observing or active (GRPH-1939, P91 D3/D5). Returns `{rule_id, project_id, removed, state, reason, org_rule_holds}`. The rule leaves the custom lists and toggles and holds and records nothing after; its would-have rows (`GET /api/projects/{id}/rules/{rule_id}/observations`) and history (a `remove_custom_rule` event with the reason and what was removed) stay. An agent key is 403 naming `rules.person_adopts`; another project's caller is refused; 404 for an unknown custom rule; 422 for a missing reason, a library rule (turn it off with its toggle), or an org-owned rule (an org admin's); 409 naming `rules.org_lock_holds` when the org has locked it. Removing a project override of an org rule leaves the org's rule holding (`org_rule_holds: true`) |
| POST | `/api/projects/{id}/rules/{rule_id}/promote` | JWT (project owner/admin) | A person promotes an observing rule `{reason}` to `active` (GRPH-1777, P91 D5); returns the rule's toggle. 422 when the rule is not observing; an agent key is 403 naming `rules.person_adopts`. Would-have history is kept |
| GET | `/api/projects/{id}/rules/{rule_id}/observations` | JWT (project reader) | The rule's would-have outcomes `{id, rule_id, outcome: would_hold\|would_refuse, item_id, commit, detail, at}`, kept for the life of the project |
| GET | `/api/rules/pack` | JWT | The installed rule pack: `{installed, loaded, name, version, sha256, installed_at, installed_by, reason}`. `reason` is the server's own words for an empty or refused state (nothing installed, or the persisted pack no longer verifies or needs a newer server); `/api/rules/toggles` carries the same as `library_reason` |
| GET | `/api/rules/pack/available` | JWT (person) | The newest published pack this server can load, read from the releases feed (`RULE_PACK_FEED_URL`, default the GitHub releases of `asc-me/graphban-rules-releases`; releases tagged `pack-v<version>` with `graphban-rules-<version>.tar` and `.tar.sig` assets). Returns `{state, version, notes, installed_version, feed_error}`. `state` is `current` (nothing newer), `available`, or `unknown` with `feed_error` set: a failed feed is never `current`. A pack whose `min_server` is above the running server, or whose primitive API major differs, is not offered. Cached a minute; `?refresh=true` bypasses. Reads only. Hosted: platform admins only; never an API key (401) |
| POST | `/api/rules/pack/offer` | JWT (person) | Body `{artifact_b64, signature_b64}` or `{version}` (the server downloads that release's tar and signature from the feed; 502 when the feed cannot be read). Verifies the signed pack and returns its diff against the pack in force plus the artifact `sha256`. Applies and persists nothing. 422 `pack signature does not verify against any trusted key` for a tampered artifact. Hosted: platform admins only; never an API key (D10) |
| POST | `/api/rules/pack/accept` | JWT (person) | Body `{artifact_b64, signature_b64, sha256}` or `{version, sha256}` (refetched from the feed and verified again). Installs the pack, pinned to the offered `sha256` (409 if the artifact differs), persists it (`installed_rule_packs`) and writes one `install_rule_pack` event with who, old and new version and sha256. Every worker reloads it at startup. A refused pack leaves the previous one in force |
| GET | `/api/rules/effect` | JWT (project reader) | Measurement per library rule (`services/rule_measure.py`, PRD-P63 D9): `caught` (refusals naming the rule, with item links), `escape_rate.before/after` (escapes per sign-off in equal windows either side of adoption, labelled an observed change), `cost` and `retirement`. Every value is `{status, value, n, n_band, min_n, reason}`; `status` is `measured` (a 0 is a real zero), `insufficient` (value null; "not enough data (n of min_n)") or `unavailable` (reason says what is missing). At project and org scope `n` is the exact int and `n_band` is null. The escape rate is **project-wide** (`escape_scope: "project"`, with `escape_scope_note`): every escape kind surfaces at merge and no record says which stage's check it got past, so all rules in a project share the same escape counts for the same adoption time. A rule on by default that never went off→on counts in `projects_on` and in `projects_on_without_adoption_time`: no record says when the pack made it so, so its escape rate and `retirement` are `unavailable` with that reason, and a measured rate across other projects says it leaves them out. `?rule_id=` narrows to one rule |
| GET | `/api/orgs/{org_id}/rules/effect` | JWT (org owner/admin) | The same summed across the org's projects. `team`/`enterprise` only: 402 `quota_exceeded` otherwise |
| GET | `/api/orgs/{org_id}/rules/contribution` | JWT (org owner/admin) | Exactly the counts the org contributes if it opts in (`telemetry_share`): per rule, projects on, caught, and sign-offs and escapes before/after. Counts only. `team`/`enterprise` |
| GET | `/api/orgs/{org_id}/rules/platform-effect` | JWT (org owner/admin) | Platform escape rates per rule (PRD-P63 D8 on PRD-38 D13): hosted only, and only for an org that opted in. Served only with ≥3 contributing orgs, n≥20 per side and no org past 60%; rates to two decimals, no ids. Each side stands on its own floor: a short side is `insufficient` with a reason naming it (before or after), and the other side stays measured. Same value shape as `/api/rules/effect`, but `n` is **always null** at this scope and `n_band` carries the band (`"20–49"`, …, or `"<20"` when a side is `insufficient`; null when `unavailable`), on every branch, because an exact platform total would let a contributor subtract its own counts. `team`/`enterprise` |
| POST | `/api/rules/profiles/{profile_id}/apply` | JWT (project owner/admin, a person) | Apply the profile's rules to one project, every plan (D11, D13): project toggle and params only, with a required `reason`. 409 `rules.org_lock_holds` and nothing written when the org has locked a rule it names; 422 naming the rule and param, nothing written, when the profile pins `plan.exclusive_areas`, `build.generated_files`, `plan.path_classes` or `params.engines` on `build.test_scope`; 403 `rules.person_adopts` for an API key. One `set_rule_toggle` event per rule and one `apply_rule_profile` event |
| GET | `/api/rules/profiles/{profile_id}/drift` | JWT (project reader) | How the project differs from the profile, a rule counted once (`differs from Regulated in 1 rule`); `weakening` when a pinned-on rule is off |
| GET | `/api/orgs/{org_id}/rules/profiles/{profile_id}/drift` | JWT (org owner/admin) | Per project and rule, where the live value differs from the profile's pin: `weakening` (loosens the pin: pinned on and now off, or no longer locked), `changed` (any other difference, such as an off pin turned on or different params), or `unmeasured`; `state` is `clean` or `drifted` |
| GET | `/api/orgs/{org_id}/rules/profiles/updates` | JWT (org owner/admin) | Applied profiles whose loaded pack version differs from the version last applied (GRPH-1328): `applied_version`, `offered_version`, and a per-rule `diff` (`added`, `removed`, `state_changed`, `params_changed`; loosening is `kind: weakening`, as drift is). A never-applied or up-to-date profile is not listed. `diff` is null for an apply recorded before pins were kept. Reads only: loading a pack writes no toggle. `team`/`enterprise`: 402 otherwise |
| POST | `/api/orgs/{org_id}/rules/profiles/{profile_id}/updates/accept` | JWT (org owner/admin, a person) | Accept the offered version: the ordinary org apply (one `apply_rule_profile` event naming the new version, required `reason`), all-or-nothing. Optional `version` must match the offer, else 422; 404 when nothing is on offer; 403 `rules.person_adopts` for an API key or the engine |
| GET | `/api/rules/profiles` | JWT (project reader) | With `?project_id=`, every profile of the loaded pack (`id`, `title`, `summary`, `version`, `pins[]` with `rule_id`, `state`, `params`, `enforceable`; `usable`/`unusable_reason`: false when the level pins a repo-specific rule), `order` (exploratory < standard < regulated, then others by id), and `applied`: the latest `apply_rule_profile` for the project (profile, version, exceptions, skipped, by, at) or null if never applied |
| GET | `/api/rules/profiles/updates` | JWT (project reader) | With `?project_id=`, the same offered updates for one project, every plan |
| POST | `/api/rules/profiles/{profile_id}/updates/accept` | JWT (project owner/admin, a person) | With `?project_id=`, accept the offered version for one project, required `reason`. Carries the exceptions of the last apply that the new version still pins, and skips a rule the org has locked rather than refusing: 200 with `excepted` and `skipped_locked`, and the one `apply_rule_profile` event records both as `exceptions` and `skipped`. Optional `version` must match the offer, else 422; 404 when nothing is on offer; 403 `rules.person_adopts` for an API key |
| GET | `/api/orgs/{org_id}/rules/recommended` | JWT (org owner/admin) | Library rules implied in at least `org_min_projects` projects (the larger of 2 and 20% of active projects; active = an item moved in 30 days). Computed weekly, returned with `computed_at` and `age_seconds`; `?refresh=true` recomputes. A rule the org already has on is left out at read time, so adopting one takes it off the list at once; a dismissed suggestion is likewise left out at read time. `projects_without_observations` lists projects that contributed nothing |
| POST | `/api/orgs/{org_id}/rules/recommended/{id}/dismiss` | JWT (org owner/admin) | Dismiss an org suggestion (`org.rule.<rule_id>`), keyed on id + an evidence fingerprint over the contributing projects' evidence; it returns when that evidence changes. `team`/`enterprise` only (402 otherwise). 204, or 404 for an unknown id. Never writes a rule toggle |
| GET | `/api/orgs/{org_id}/rules/recommended/dismissed` | JWT (org owner/admin) | `{suggestions[]}` dismissed against their present evidence, for Restore |
| DELETE | `/api/orgs/{org_id}/rules/recommended/{id}/dismiss` | JWT (org owner/admin) | Restore a dismissed org suggestion. 204, or 404 when it was not dismissed |
| GET | `/api/rules/refusals/unmapped` | JWT (project reader) | `?project_id=&days=7` (1–90). `refusal_unmapped` events grouped by `where`+`status` over the whole window, no row cap, ranked by count: `groups[]` `{where, status, platform, count, last_at, daily[days]}` plus `recording_since` (earliest refusal event in the same scope as the groups; null = none ever recorded there). Attribution: an event belongs to the project it was recorded against (MCP: the calling key's project or the call's `project_id`); one naming no project is the platform bucket, returned with `platform: true` only to a platform admin, or on a self-hosted instance to the project's owner — never to a hosted owner who is not a platform admin |

## Items (tracker)

| Method | Path | Auth |
| --- | --- | --- |
| GET | `/api/items` (`?status=`, `?project_id=`) | JWT |
| POST | `/api/items` | JWT |
| PATCH | `/api/items/reorder` | JWT |
| GET | `/api/items/collision-clusters` | JWT | Non-colliding clusters over a project's items: sets whose touch-areas do not overlap |
| GET | `/api/items/collision-triage` (`?project_id=`) | JWT | Colliding clusters with no live decision (GRPH-1138). |
| GET | `/api/items/collision-decisions` (`?project_id=`) | JWT | Live decisions: serialize, parallel, hold, override, snooze. |
| POST | `/api/items/collision-decisions` | JWT (override: project owner) | Body: `{project_id, members, decision, order?, snooze_until?}`. Serialize/hold add dependency links in `order`; override is refused (403) for non-owners. Writes a `collision_decide` event. |
| DELETE | `/api/items/collision-decisions/{id}` | JWT | Undo: removes exactly the links the decision added. Writes `collision_undo`. |
| GET | `/api/items/{id}` | JWT |
| PATCH | `/api/items/{id}` | JWT | `touchpoints` unions with the stored list; `touchpoints_remove: [paths]` (GRPH-1388) is the only way off it — drops those exact entries, releases any area reservation on them and records a `note` receipt. |
| GET | `/api/items/blockers` | JWT (read) | Blocked items for triage, snoozed ones hidden; decision waits carry `decision: {question, options, answer?}` (GRPH-1137). |
| POST | `/api/items/{id}/answer` | JWT (write) | Answer a decision wait. Body: `{option?, text?}`; stores the answer, marks the wait done and returns the blocked item to `next`. 409 if already answered, 422 if `option` is not one of the options. |
| POST | `/api/items/{id}/unblock` | JWT (write) | Clear the blocker: `next`, or `in_progress` while the lease is live. Writes one `blocker.*` event (as do the rest below). |
| POST | `/api/items/{id}/release-claim` | JWT (write) | Drop the lease and return the item to `next` with no holder. |
| POST | `/api/items/{id}/escalate` | JWT (write) | Record an event and email the project owner when SMTP is set. |
| POST | `/api/items/{id}/snooze` | JWT (write) | Body `{until}`; hides the blocker from triage until then. |
| POST | `/api/items/{id}/undo` | JWT (write) | Undo the newest blocker action on the item; 409 once anything else changed it. Escalate's email cannot be unsent. |
| POST | `/api/items/{id}/owner-close` | JWT (project owner) | Close a hand-merged item. Body: `{commit, pr_url?, kind?, note?, url?}`. `kind` is `merged` (default) or `verified`. Merged writes an `on_base` predicate and takes `pr_url`. Verified needs `note` (one line, at most 200 characters, naming where the check happened) and takes an optional `url` to the walk log or artifact (never recorded as the PR); it writes `walk_verified` and no `on_base`. `commit` is 7–40 hex and not the branch's cut-from commit for both kinds; a bad `commit`, `kind` or `note` is a 422 naming the field. Writes an `owner.close` attestation, not `fleet.sign_off`. A `done` item is a 422, with one exception (GRPH-2574): a merged close on an item signed off while its PR was open, with no merge receipt, records `on_base` on the done item and changes nothing else. That releases the items whose blocker names it. |
| POST | `/api/items/{id}/resolve` | JWT (project owner) | Close an item as a duplicate or superseded, with no attestation. Body: `{kind: duplicate\|superseded, of, reason?}`. A duplicate's `of` must be a done item in the same project; superseded may name an item or PRD and needs `reason`. Stored as `resolution`; the item is done but never counted as delivered. 409 `close.resolution_points_at_the_work` names why. |
| GET | `/api/projects/{project_id}/line` | JWT (project reader) | The project's maintenance line `{id, title}`, or `null` when it has not been created — null does not mean the project has no bugs (GRPH-1681). |
| POST | `/api/projects/{project_id}/line` | JWT (write — the permission that accepts a request) | Create the project's one maintenance line. Body: `{title?}`, default "Maintenance". 409 `line.one_per_project` names the existing line on a second create. |
| GET | `/api/projects/{project_id}/line/unscoped_fixes` | JWT (project reader) | Open fixes with no PRD and no line: `{ids, count}`; `count` is `0`, never omitted, when there are none. A `done` fix, including one resolved as duplicate or superseded, is not listed (GRPH-2071). Nothing moves them — setting `line_id` on one is the move (GRPH-1686). |

## Requests

| Method | Path | Auth |
| --- | --- | --- |
| GET | `/api/requests` (`?type=`) | JWT |
| GET | `/api/requests/triage` | JWT | What is waiting to be triaged, each row carrying its closest duplicate |
| POST | `/api/requests` | JWT |
| POST | `/api/requests/{id}/vote` | JWT |
| POST | `/api/requests/{id}/link` | JWT |
| POST | `/api/requests/{id}/accept` | JWT. Body `{status: backlog\|next, prd_id?}`; returns `action_id` for undo |
| POST | `/api/requests/{id}/merge` | JWT. Body `{target_id}` (item or request); carries votes, follows merge chains, 409 on a cycle |
| POST | `/api/requests/{id}/decline` | JWT. Body `{reason?}`; emails the submitter when an address is held |
| POST | `/api/requests/{id}/snooze` | JWT. Body `{until}`; hidden from triage until then |
| POST | `/api/requests/{id}/undo` | JWT. Body `{action_id}`; 409 with the reason if the record changed since |

## Memory & agent chat

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| GET | `/api/memory/shards` | JWT | (optional `?status=candidate\|published\|rejected`) |
| GET | `/api/memory/lessons` | JWT | Published catalog with computed effectiveness; empty is "no published lessons", not a score |
| GET | `/api/memory/lessons/{id}` | JWT | Lesson detail: history, origin path, readable cluster, unread-project chips, outcomes, events. Project-local of another project 404s; org-reach sibling 200s |
| POST | `/api/memory/lessons/{id}/outcomes` | JWT | Record caught / missed / contradicted. Human only |
| POST | `/api/memory/lessons/{id}/promote-org` | JWT | Promote `reach` to org. Unverifiable cannot be overridden. X-API-Key → 401 |
| GET | `/api/memory/candidates` | JWT | The review queue — agent shards awaiting publish (AL-49) |
| GET | `/api/memory/candidates/scored` | JWT | The review queue with advisory accept/reject suggestions |
| GET | `/api/memory/auto-actions` | JWT | Shards the scorer published or rejected on its own |
| POST | `/api/memory/shards/{id}/undo-auto` | JWT | Return an auto-action shard to the candidate queue |
| GET | `/api/memory/candidate-clusters` | JWT | Candidate shards grouped by similarity, so a recurring lesson is one cluster |
| POST | `/api/memory/promote-cluster` | JWT | Publish the representative of a cluster and reject the rest |
| GET | `/api/memory/judge-status` | JWT | Which judge will grade this project's next candidate (`decider` / `chat` / `similarity` / `off`) and whether that was imposed rather than chosen — `falling_back` with a `reason` naming the credential that could not be reached (GRPH-995). Read-only: resolves the pointer, never calls a model |
| POST | `/api/memory/shards` | JWT | Human-authored → published immediately |
| PATCH | `/api/memory/shards/{id}` | JWT | Edit `text` (re-embeds) and/or `shard_class` (`pitfall`/`convention`/`principle`; `""` or null clears; other values 422; never re-embeds). Rows carry `shard_class`, `""` = unclassified |
| POST | `/api/memory/shards/{id}/publish` | JWT | Promote a candidate into the trusted retrieval path |
| POST | `/api/memory/shards/{id}/reject` | JWT | Reject a candidate (kept for provenance, never searched) |
| POST | `/api/memory/shards/{id}/judge` | JWT | On-demand LLM judge for a candidate. Advisory — never mutates status. A missing verdict is a cause, not quality 0 |
| GET | `/api/memory/queues` | JWT | The five triage-queue counts (`needs_decision`, `conflicts`, `duplicate_clusters`, `stale_or_wrong`, `published_unreviewed`) in one call. A queue whose source failed is `state: failed` with `count: null`, never 0 (GRPH-1175) |
| GET | `/api/memory/stale` | JWT | Published shards that are stale or reported wrong, each with `why` and the judge's `recommendation` `{action: keep\|revise\|retire\|verify, confidence, reason}`. Judge off/unreachable/capped → `ungraded: true` with `ungraded_reason`, no recommendation |
| POST | `/api/memory/shards/{id}/retire` | JWT | Retire a published shard; restorable for 14 days. 409 if not published |
| POST | `/api/memory/shards/{id}/keep` | JWT | Confirm a stale published shard is still right: stays published, staleness clock resets, records a `keep_shard` event. 409 if not published |
| POST | `/api/memory/shards/{id}/restore` | JWT | Undo a retire; 409 once the 14-day window has closed |
| POST | `/api/memory/apply-recommendations` | JWT | `{shard_ids, min_confidence=0.85}`: apply each shard's recommendation at/above the floor. `retire` mutates (`undo: restore`) and `keep` calls the keep path; `revise`/`verify` are left for a person. Per-id result |
| POST | `/api/memory/search` | JWT | Published-only semantic search |
| POST | `/api/memory/backfill` | JWT |
| GET | `/api/memory/export` | JWT |
| POST | `/api/memory/import` | JWT |
| POST | `/api/agent/chat` | JWT |
| POST | `/api/agent/chat/stream` | JWT (SSE) |
| POST | `/api/agent/code` | JWT |
| POST | `/api/agent/code/stream` | JWT (SSE) |
| GET | `/api/agent/code/map` | JWT |
| GET | `/api/agent/code/analysis` | JWT — hubs, components, and optionally a path (PRD-20 D8) |
| GET | `/api/agent/code/health` | **JWT or API key** — is the graph still true: coverage, stale nodes open work still claims, touchpoints resolving to nothing. Retires nothing; `ever_described` distinguishes "nothing stale" from "nothing described" |
| POST | `/api/agent/code/map/pin` | **JWT or API key** — the map's pinned revision and the nodes at `paths`, without the map (GRPH-2177): what the hourly `gban code map --since` reads instead of `get_code_map limit:0`. Same project scoping as `code/health` |
| GET | `/api/agent/code/neighbors` | JWT |
| GET | `/api/agent/code/for` | JWT — code linked to an item/request (work→code) |
| POST | `/api/agent/code/link` | JWT — link an item/request to a code path |
| POST | `/api/agent/code/unlink` | JWT |

`code/health` and `code/map/pin` are the `/api/agent/*` reads an **agent key** may make, and
neither is a widening (GRPH-405; `code/map/pin` returns only fields `get_code_map` already does). Every input it computes is already agent-readable — `get_code_map`
returns each node's `fresh` flag and `get_backlog(fields="full")` returns `touchpoints` — so
an agent could always join the two and reach these numbers. The gate withheld the
convenience of the answer and charged two round trips for it, which is the wrong toll on an
agent deciding whether the graph is worth trusting before a refactor. A key is scoped by
`key_readable_ids`, so another project's health is a 404.

**`/api/fleet/presence` stays JWT-only and this is not a precedent for it.** Presence names
which *human* is editing which file, and its inputs are not already agent-readable — that
pair of facts is what makes health different.

`/api/agent/code` is the code-graph consumer: it grounds the configured ChatModel in the
code structure the coding agent described via MCP (`search_code` + `code_neighbors`), so the
connected LLM can answer "what depends on X" from real edges — never from a checkout it
doesn't have. Returns `{reply, nodes:[{node, score}]}`; the `/stream` variant emits a `nodes`
SSE event, then `delta`s, then `done`. Body is `{message, project_id?}`.

## Learning loop (PRD-16)

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| POST | `/api/learning/run` | **API key** | Drive the loop. `{stage, project_id?, limit_sources?}` (GRPH-353) |
| GET | `/api/artifacts/recommendations` | JWT | The review queue — superseded rows excluded |
| GET | `/api/artifacts/recommendations/{id}` | JWT | One recommendation, its draft, and its install plan |
| POST | `/api/artifacts/recommendations/{id}/review` | JWT | `{decision: approve\|reject}` — the human boundary |
| GET | `/api/artifacts/usage` | JWT | Population + uses; `uses` is `null`, never `0`, for an unmeasurable tier |
| GET | `/api/artifacts/stale` | JWT | Measurable artifacts with no observed use in 30 days |
| POST | `/api/artifacts/inventory` | **API key** | A client reporting what is installed on its machine (GRPH-354) |
| GET | `/api/artifacts/inventory` | JWT | What is installed, with `forked` and `orphaned` named |
| POST | `/api/artifacts/{id}/used` | **API key** | A generated hook reporting that it fired |

`stage` is `ingest`, `artifacts`, or `all`. The two stages sit either side of **human
triage** and that is the design, not a limitation: ingest writes `candidate` shards,
classification reads `published` ones. So a single pass on a fresh install does nothing
downstream, and the artifact stage picks up whatever was approved since the last run —
however long ago that was. An unknown stage is a 422 rather than a silent run of everything.

Both run stages are safe to re-run and cheap when nothing changed: the ingest watermark only
advances after events are written, classification skips lessons already classified, and
drafting is keyed on a hash of the lesson text. A second pass over unchanged input makes
**zero** provider calls.

The API-key routes are the odd ones out and for the same reason: their callers are cron, a
generated hook, or a scanner running on somebody's machine, none of which can hold a session.
The equivalent of the run endpoint for a local Docker install is
`docker compose exec api graphban learn run --stage ingest`, which calls the same service
function.

### The inventory is a client-side scan

`usage_report` used to read only `artifact_recommendations` — artifacts *this pipeline
generated* — so every skill, hook, agent and rule a human wrote by hand was invisible, and a
fresh install reported a population of zero while the operator's `.claude/` directory held
dozens. The scan therefore runs where the files are and posts its findings up:

    graphban learn inventory --root ~/.claude --api-url https://cloud.example --api-key gb_sk_…

A *server-side* walk would find nothing under `hosted_mode` and nothing inside the compose
container either — and would report zero without erroring. Three properties are load-bearing:

- **Read-only.** Nothing on the scanned machine is written, moved or deleted, under any input.
- **A discovered artifact is never measurable**, whatever its tier. Graphban meters its own
  MCP calls and instruments the hooks it renders; it has no instrumentation inside a
  hand-written skill, so `uses` stays `null`. Discovered artifacts never become stale and can
  never be retired.
- **Orphaning is scoped to the `root` posted.** A scan of `~/.claude` says nothing about
  `~/work/.cursor`; an artifact missing from a scan that never looked for it is flagged
  `orphaned`, never deleted.

`forked` is the state that matters most: a *generated* artifact whose contents on disk no
longer match what was rendered has been edited by a human, and `install_plan` refuses it.
Updates are full re-renders, so writing would silently discard that edit — the exact trust
failure the propose-only boundary exists to prevent.

## Fleet (PRD-17)

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| GET | `/api/fleet` | JWT | Roster + review queue + cluster board in one read. A review-queue row carries `reviewed_by` (the LIVE claim, not the verdict), `held_for_seconds` and `holder_state` — a hold rendered identically to progress until GRPH-771, so a stalled review and one under way were the same row. `review_takes` counts how many times it has been picked up WITHOUT a verdict — a loop that re-takes an item each time its hold lapses is indistinguishable from a fresh review on any single read. `null` for the first three when nothing holds it. `lapsed_holder` (GRPH-991) names who held a claim that has since lapsed — on the clock, or because its holder stopped heartbeating — and `holder_state` then carries the presence state that released it, so the row is not silent about a reviewer that died: `reviewed_by` is `null` for both "nobody has opened this" and "its reviewer is gone", and those are not the same claim. `matrix` is the committed harness × model × tier catalog (GRPH-866); `mix` is `{n, by_harness, unreported}` over the last 20 launches (n=0 unmeasured). `agents` carries online agents, anything holding a lease, review claim or orphaned branch, and agents seen in the last hour; every other offline agent is folded into `collapsed` (`count`, `by_state`, `by_role`, `by_kind` = `quiet`/`orphaned`) — an offline agent holding nothing but an orphaned branch is folded too (GRPH-1237); `len(agents) + collapsed.count == total`, exact (GRPH-1229). `seats` carries unused and expired seats; consumed and revoked ones are counted in `seats_collapsed`. The MCP `fleet_status` is unchanged |
| GET | `/api/fleet/agents/collapsed` | JWT | One page (`offset`, `limit` ≤ 500, optional `kind` = `quiet`\|`orphaned`) of the offline agents holding nothing that `/api/fleet` folds into `collapsed.count`; `total` is exact |
| POST | `/api/fleet/keys` | JWT | Mint a credential narrowed to one role and tagged to a wave. `also` adds further roles to the CEILING (GRPH-780), which is what makes an agent on the key re-taskable later — a role change cannot climb past the credential the agent already holds, so a one-role key can never be promoted without restarting the agent. One role stays the default; `all-in-one` is a posture and cannot be combined (422). Scopes and tool tiers follow the widest role permitted |
| POST | `/api/fleet/seats` | JWT | Issue a wave of seats — `roles` is ONE ENTRY PER AGENT, repeats included (`["planner", "worker", "worker"]`), because two agents sharing a seat share a session and cannot review each other. A blank `wave` means the next one, computed server-side. Each enrolment code is returned **once** and is not stored anywhere in plaintext |
| POST | `/api/fleet/seats/{seat_id}/reissue` | JWT | Replace a spent seat. The dead row stays, as the record that something died |
| POST | `/api/fleet/seats/revoke-unused` | JWT | Throw away seats nobody redeemed, for a `wave` or the whole project. Consumed seats are untouched — they record which agent took what, and ending the wave is what stops live sessions |
| POST | `/api/fleet/keys/revoke-expired` | JWT | Revoke credentials that have already expired. Expired only: a live key is somebody's running agent |
| PUT | `/api/fleet/agents/{agent_id}/role` | JWT | Re-task a live agent as the human who owns the credential (GRPH-774): `{role, reason}`. Takes the project's WRITE gate. The credential ceiling still decides — a role the key does not permit is 409, and an all-in-one posture refuses; widening a ceiling means minting a different credential. Lands on the agent's next poll. A refusal is 409 with `{message, hint}` — the hint travels, because the same refusal was actionable over MCP and a dead end over REST |
| POST | `/api/fleet/agents/{agent_id}/dismiss` | JWT | Hide an agent from the roster. Never deletes the row |
| GET | `/api/fleet/end-wave` | JWT | What ending the wave would destroy, for the confirm |
| POST | `/api/fleet/end-wave` | JWT | Revoke the wave's keys and release everything they hold |
| GET | `/api/fleet/profile` | JWT | The caller's harness preferences (PRD-37 / PRD-41 D20 / GRPH-865): default and per-project override side by side, plus which one is in force. Includes `budget_tokens` (soft per-sign-off target, null = none) and `mix` (harness→share of recent launches, null = winner-take-all). `project_id` optional |
| PUT | `/api/fleet/profile` | JWT | Write the caller's own profile — `defaults` (ordered allowlist of harnesses or `harness:model` keys), `weights` (0–1 per axis), `excludes`, `budget_tokens`, `mix`; `project_id` makes it an override. 422 names the field it refuses. Empty `mix` stores null |
| DELETE | `/api/fleet/profile` | JWT | Remove the caller's default (no `project_id`) or their override for a project |
| GET | `/api/fleet/policy` | JWT | The project's fleet policy (PRD-37 D4 / PRD-41 D20): `local_only`, `reviewer_cross_vendor`, `allowed_harnesses`, `caps` (`per_attempt_tokens`, `per_item_tokens`, `per_period_tokens` + `period`), `cluster_ceiling` (`{frontend, backend, mixed}` → most items one `claim_cluster` may lease; `frontend: 1` when unset, and a `mixed` cluster is held to it too); `null` = no constraint. Also returns `writable`: whether the caller may PUT it (the project's write gate), so a client can show read-only text instead of an editor |
| PUT | `/api/fleet/policy` | JWT | Write the policy; takes the project's write gate. Every constraint off stores `null`. A cap is a filter: unreporting rows are dropped. Capacity routing (GRPH-1713): `rung_preference` is `{subscription|api_key|local: {order, tie_break}}`, a preference WITHIN each ladder rung — `order` ranks the API-key or local rung's entitlements among themselves (kept only under `routing_mode: custom_hierarchy`; the subscription rung's order is `subscription_order`, and `rung_preference.subscription.order` is refused), `tie_break` replaces the project `tie_break` on that rung only. The ladder order (subscription → API key → local) is fixed: no rung preference lifts an entitlement past it, and the claim reason names the rung's policy order when it decided. 422 on an unknown rung, key or tie-break |
| GET | `/api/fleet/drains` | JWT (project reader) | The project's drain records (GRPH-2394, P122): `{project_id, drains[]}`, each `{id, name, repo, repo_known, max_workers, spend_cap, merge, tiers, allows, scopes[], merger, spend, lease_seconds, hosts[], leases[]}`, `merger` `{agent_id, expires_at, live}` (GRPH-2398; `agent_id: null` = nobody merges now), a scope `{scope, kind, priority, tiers, allow, max_seats, spend_cap, added_by, added_at}`, and a `spend` block (GRPH-2400): `{window_hours, unit, spent, reported, unreported, limits{deployment, org, drain, org_basis}, cap, cap_from, reached, over_by, by_scope[{scope, tokens, reported, unreported, ceiling, reached}]}`. Outposts (GRPH-2411): `lease_seconds` is the window a host's cluster lease lasts without renewal (`lease_seconds_set` is the drain's own override, null = the agent presence timeout), a host `{host, host_id, agent_id, capacity, adapters, capabilities, seats, scopes, leased_items, seen_at, live}` (`host_id: null` = the declaration carried none, an older client, not a missing lookup; `live: false` = it stopped declaring; `capacity: null` = not measurable; `scopes` empty = seats the whole record, GRPH-2594; `capabilities` is the list last declared — `gh`, `push`, adapter names — and a stored null is reported as `[]`, which lacks `gh`, GRPH-2598) and a lease `{item, agent_id, host, branch, head, expires_at, live}` (`live: false` = lapsed, not yet taken or cleared). The same list MCP `fleet_status` carries as `drains` |
| PUT | `/api/fleet/drains/{drain}` | JWT (project write) | Create-or-update a drain's own settings by name or id (`project_id` query): `max_workers`, `spend_cap` (tokens over a rolling 24h), `merge`, `tiers`, `allows`, `lease_seconds` (how long a host's cluster lease lasts without renewal, GRPH-2411; null = the agent presence timeout). Only the fields sent change; an unknown field or bad value is 422 naming it. Scopes are added and removed by a planner over MCP (`add_to_drain`, `remove_from_drain`), never here |
| POST | `/api/fleet/merger-lease` | API key | A drain's one merger (GRPH-2398, P122 "Merge and review"): `agent_id` (registered on this key, else 422), `drain` (name or id) or `scope` (the PRD or line the Merger runs on), optional `project_id` (default: the key's) and `release`. One conditional write grants, renews or releases the lease; it lapses after the agent presence timeout (150s) without renewal, so another host takes merging over when the merger dies. A grant or a renewal is written only when this agent's latest declaration on the drain lists `gh` (GRPH-2598). No declaration, or a list without `gh`, answers `held: false` with `reason` `merger lease refused: this host's declaration lacks gh`, and writes nothing. An explicit `release` does not need `gh`. Answers `{drain, drain_id, in_drain, held, holder, expires_at, released}`; `released` is true only when this call gave the lease back, so a release from a host that does not hold it answers `released: false` and names the `holder`. A `scope` is elected on the drain that holds it in whichever project that drain lives (a drain holds PRDs of sibling projects on one repo): when the key cannot write the drain's project the lease is still that drain's one lease, and the reply does not describe it (`in_drain: true`, `drain`, `drain_id` and `holder` null, a `reason`). Only a scope in no drain at all answers `in_drain: false, drain: null, held: true` (nothing to elect). The Merger asks before every merge and merges nothing when `held` is false or the ask failed. A project the key cannot write is 404, an unknown drain 404, and a `scope` that is no PRD or line of a project the key can write (unless a drain of such a project holds it) is 404 `unknown scope`, the same answer as a key that names nothing |
| POST | `/api/fleet/cluster-lease` | API key | A host leases a cluster of its drain (GRPH-2411, P122 "Outposts"): `agent_id` (registered on this key, else 422), `drain` (name or id), `items` (the whole cluster), `host`, optional `project_id`, optional `scopes` (public scope keys this ask may seat, GRPH-2594). Granted whole or refused whole: every item is granted, renewed or taken, or nothing is written, and `drain_leases.item_id` is UNIQUE, so two hosts never hold one item. Answers `{drain, drain_id, granted, items, held_by, lapsed, expires_at}`: `held_by` names items another host holds live; `lapsed` names items whose holder stopped renewing while it had a `branch` (with its last reported `head` and `lapsed_at`). Those are taken only with `takeover: true`, sent after the caller checked the branch did not move; when it moved, `hold: true` with a `reason` blocks open items for a person and drops their lapsed rows (`{held, blocked, held_by}`; refused while any of those items is leased live). `branch` names the moved branch (GRPH-2677): only the items whose lease names it are blocked, and a name no row carries holds nothing and drops no row; omitted `branch` blocks the whole cluster, as an older caller does. `release: true` gives back what this agent holds of `items`. `scopes` combines with the scopes the host declared on `drain-host`: the intersection when both are non-empty, otherwise whichever list is set; empty or omitted on both seats any scope of the record. An item outside that limit is 422 and nothing is written. A lease lasts the drain's `lease_seconds`, else the agent presence timeout (150s). A project the key cannot write, an unknown drain or an item the key cannot write is 404 |
| POST | `/api/fleet/drain-host` | API key | One host's cycle on its drain (GRPH-2411): `agent_id`, `drain` or `scope` (the PRD or line, when this key cannot name the drain), `host`, optional `host_id` (the id the host saved, GRPH-2596; absent = an older client, still one row per hostname), optional `host_proof` (the secret the last accepted declaration of that id returned; a new agent sending the current secret is that machine restarting and keeps the id while the old row is live), `capacity` (more seats offered; null = not measurable), `adapters`, `seats` (live children for this drain), `keep` (`[{item, branch, head}]`, the leased items it still builds), optional `scopes` (public scope keys this host may seat, replaced every cycle; empty or omitted = the whole record, GRPH-2594), `capabilities` (names measured this cycle: adapters plus `gh` and/or `push`; omit the field and the stored list is left as it was; a string is 422), `renew_leases` (default true; false writes the host row and does not renew or give back cluster leases), `update_offer` (default true; false leaves capacity, adapters and seats as stored). Writes the host's row, renews the kept leases (only while this agent still holds them, and only when `renew_leases` is true) and gives back every other lease this agent holds on the drain. A `host_id` another live host of this drain already declared, sent without the row's current `host_proof`, is answered `accepted: false` with a `reason` and writes nothing (HTTP 200, so the host can draw a new id and declare again). The agent a copied proof displaced keeps the right to take the id back until its `seen_at` at displacement plus the lease window has passed, including after the copy declares again; once it takes the id back the copy is refused, and after that window the new holder keeps the id. A present `host_id` or `host_proof` that is not at least 64 bits of hex is 422. A list without `gh` releases the merger lease when this agent holds it (GRPH-2598); no item is touched. Answers `{drain, drain_id, host, host_id, accepted, host_proof?, lease_seconds, renewed, released, lost, merger_released, expires_at, reason?}`; `host_proof` is present only on an accepted declaration that carried an id, `lost` is a kept item another host took after its lease lapsed, and `merger_released` is true only when this declaration dropped the merger lease. A drain in a project this key cannot write is declared on and not named (`drain` and `drain_id` null) |
| POST | `/api/fleet/drain-cycle` | API key | One finished drain cycle (GRPH-2627): `agent_id` (registered on this key, else 422), `drain`, `host`, optional `host_id`, `fleet_version`, `box_version`, `cli_version`, required `stalled` (true or false; omitting it is 422 — a missing stall is not a clean cycle), `channel` (`beta`, `stable`, or empty when the box has not been set; anything else is 422). Records the exact versions that cycle ran and whether it stalled. A project the key cannot write is 404; an unknown drain is 404 |
| POST | `/api/fleet/github-token` | API key | A drain host asks for a GitHub installation token for the repository its drain covers (GRPH-2632, PRD-134): `agent_id` (registered on this key, else 422), `drain` (name or id) or `scope` (the PRD or line this host serves, when it cannot name the drain), `host`, optional `host_id` and `project_id`. Authenticated by the drain credential, like `/drain-host` — the supervisor's coordination with the box, not an agent's act. The box mints from the connected App a token scoped to the drain's pinned repository (the project's when the drain has none) and the App's permissions, valid at most one hour, and records the host, the credential and the time of the grant. The token is returned to the asking host only and stored encrypted until it expires, so revoking the credential revokes every outstanding token on GitHub at once (owner decision 2026-12-17); no read surface returns it. Answers `{token, expires_at, repository, kind: "app", identity, app}`. A box with no App connected, a repository the App does not reach (`not_installed` is GitHub saying no; a failure to ask is said as that, never as "not installed"), a drain with no repository, or a host that did not declare itself is 422 naming which — the host falls back to the person's `gh` login. No credential is 401; a project the key cannot write is 404 |
| GET | `/api/fleet/drain-cycles` | JWT or API key | Finished cycles on this project's drains (GRPH-2627). `{governed, cycles, project_id}`. `governed` is true because this looked; an empty `cycles` list means nothing has been recorded, not a clean pass. Each cycle is `{id, drain, drain_id, host, host_id, fleet_version, box_version, cli_version, stalled, channel, finished_at}`. A person names `project_id` and needs read on it. An API key may omit `project_id` (default: the key's). A project the caller cannot read, or that the key cannot write, is 404 |
| GET | `/api/fleet/tier-map` | JWT | The **tier map** (GRPH-1003) — which model each harness runs for a tier. `{rows, cells, overridden}`: `rows` is the committed catalog and `cells` is one entry per harness × tier carrying `packaged_model`, `override`, `effective_model`, `models` (the picklist — what the catalog names for that cell, empty where the harness runs its own default) and `graded_model` (best measured above the floor; `null` means **not measured**, never a borrowed default). The same object rides on `GET /api/fleet` as `matrix` and on `fleet_status` as `tier_map` for the supervisor |
| PUT | `/api/fleet/tier-map` | JWT | Save the tier map. Takes the project's WRITE gate, because this is how a wave routes. REPLACE semantics: a cell absent from the body, or sent with an empty `model`, is cleared — the panel saves its whole draft. 422 names the cell it refuses and writes **nothing**: an override pins a committed row, so a model the catalog does not carry for that harness and tier is refused rather than invented, and one invalid cell does not let a valid one through |
| DELETE | `/api/fleet/tier-map` | JWT | Clear every override and return the **packaged** map. Deletes rows rather than blanking them, so "cleared" and "never set" are one state; the reply is never an empty cell list, because an empty tier map would route nothing while reading as a clean result |
| POST | `/api/fleet/attempts` | API key | Harness telemetry (PRD-38 D3), in two shapes on one route. At launch: `enrolment_code` + `winner`/`runner_up`/`source`/`adapter`, what the supervisor resolved before starting a child. At exit: `delegation_id` or `enrolment_id` + `binary_version`, `turns_used`, `turn_budget`, `wall_seconds`, `tokens_in`/`tokens_out`, `exit_meaning`, and `session_id` + `last_turn_at` — the adapter's own session and when its last turn ended (GRPH-2449), read back on the item's brief as `session` so a rework resumes that exact session across drain restarts. GRPH-2447 (P125 "Warm rework"): the launch shape also takes `resumed_session`, the adapter session the child was started to resume, and the exit shape `context_full`, the adapter's own "context is full" signal; the brief's `session` then carries `resumes` (how many of the item's attempt records resumed a session, so the count survives a drain restart) and `context_full`. Upserts; a post merges non-null fields and never writes a null over a value; 202 while the outcome is still to come; 404 (never 403) for a project the key cannot write |
| GET | `/api/fleet/spend-limits` | JWT or API key | The deployment and org ceilings a standing watcher reads once a cycle (GRPH-2746, P139). Answers `{project_id, deployment, org, org_basis}`: `deployment` is this box's `fleet_spend_cap`, `org` is the sum of the org's entitlement `token_budget`s — the same two numbers a drain's spend block binds to. Null is "looked, and none is stated", never "not read"; a failed call is the unread answer and the watcher starts nothing that cycle. Reads no items (spend in the window stays on `/api/fleet/watcher-attempts`). A person names `project_id` and needs read on it. An API key may omit `project_id` (default: the key's). A project the caller cannot read, or that the key cannot write, is 404, the same as one that does not exist. A drain run does not call this; drain limits still ride on the drain record |
| GET | `/api/fleet/watcher-attempts` | API key | A standing watcher's spend window (GRPH-2288, P115 D2): `since` (ISO time), `wave_prefix` (the tag the watcher stamps on every seat it causes to be minted, e.g. `watch-prd-approved-`). Answers `{attempts: [{id, item_id, tokens_in, tokens_out, reported_at}]}` for FINISHED children only, whose seat's wave starts with the prefix and was minted by an agent on this key. The stuck watcher's prefix (`watch-stuck-`) also reads the unstick seats `/api/fleet/unstick` mints, whose wave is `unstick:<drain>:<reason>`: `unstick:X` counts as `watch-stuck-X` (GRPH-2309). Null tokens mean "not reported", never zero; the watcher treats one as a block. An empty prefix is 422 |
| POST | `/api/fleet/observations` | API key | Facts only a supervisor wave knows about a tree it cut (GRPH-975). `kind` is `cut_from` (base sha + branch), `pr_opened` (http(s) url + branch), `salvage` (branch, optional commit and reason), `withheld` (branch + reason), `merged_trunk` (branch + reason: the trunk was merged into the branch before it was proposed, GRPH-1236) `undeclared_warned` (branch + reason naming the files, GRPH-1425: a PR was opened under `build.undeclared_files = warn`), `undeclared_held` (branch + reason naming the files, GRPH-1591: the touchpoint gate refused the PR, so a `review` item returns to `in_progress` held by its builder, the reason is stored as `bounce_reason`, and the builder's next MCP call carries a one-shot `{type: touchpoint_gate, item, branch, reason, next}` directive; not a bounce, and a `done` item is left alone), `rule_would_have` (GRPH-1778: `rule_id` `build.generated_files` with `outcome` `would_allow`, or `build.undeclared_files` with `would_hold`, plus branch, optional commit and a reason naming the files; writes a would-have row only while that rule is observing, no item receipt), or `behind_conflict` (branch + reason, GRPH-1236): the branch conflicts with the trunk, so the server also returns an `in_progress` or `review` item to `next`, keeps its branch and stores the reason as `bounce_reason` so the next spawn resumes it. That is not a review verdict, and the attempt is not closed as `bounced`. The server composes the note or url receipt — the body is those facts, not an evidence array, so the caller cannot post an attestation. Requires a fleet key with `fleet_wave` set and `planner` among its roles; 403 otherwise. 404 (never 403) when the key cannot write the item, when a project-scoped key names an item in another project (`wave-1` restarts in every project, and the user's write grant is not the key's), or when no seat from that wave is bound to the item or was consumed by its claimer or author. `lease` (GRPH-1116) is the keep-alive on this route: `agent_id`, `branch`, optional `commit`. While that agent still holds the item `in_progress`, the server stamps `claimed_at` and the agent's `last_seen_at` and extends that agent's reservations for the item. It does not re-claim a lapsed hold (`extended: false`, nothing written) and it does not change `built_by`. A `commit` that is not a recorded cut-from base is written once as a note (`gbfleet: committed <sha> on \`<branch>\` by <agent>`); `release_item` then keeps that agent's `built_by`, so a later move to review does not become the author. `pushed_head` (GRPH-973) is still 422. `seats` (GRPH-1648) writes nothing: the body is `seats` (enrolment codes, `item_id` may be empty) and the answer is `checked[]` of `{index, seat, ok, minted_by?, reason?}` saying whether this key may record each one. A seat the key's user cannot see answers `unknown seat`, the same as an invented code; a same-user seat names the minting agent and the key to run on. `gbfleet up`/`until` refuse to start on any `ok: false` |
| POST | `/api/fleet/drain-notices` | API key | A PRD drain's outcome (GRPH-1913, P99): `prd` (id or key), `outcome` `drained`\|`stalled`\|`working`, optional `project_id`, and for a stall `open_items[]` of `{item, reason}`. Optional `drain` (GRPH-2399): the multi-scope drain the PRD is a scope of; its `drained` alert then says the PRD left that drain and the drain runs on, and a stall's body opens with the drain's name. The project is the PRD's own; a PRD the key cannot write is 404 and alerts no one. Writes one live `drain_drained` / `drain_stalled` alert per recipient (PRD owner, else project owners), listed by `GET /api/me/alerts` with a `prd` key and no `wait`, and sent by Web Push. The same post changes nothing; a reason change updates the live body in place; a changed outcome replaces the row; `working` sets `cleared_at`. Push fires only on a change of outcome or 30 minutes after the last push for that PRD |
| POST | `/api/fleet/drain-notices` (`outcome: cap`) | API key | A standing watcher's spend-cap notice (GRPH-2289, P115 D2): `watcher` (its wave tag, e.g. `watch-prd-approved-`), `condition` (`cap:<N>` when the window has reached the cap, `cap:<N>:<over>` when a running child or a lowered limit has pushed it past by `<over>` tokens, or `unreported:<attempt>`), `text`, optional `project_id` (else the key's). No `prd`. Writes one live `watcher_cap` alert per recipient (project owners), replacing that watcher's earlier live one, listed by `GET /api/me/alerts` with `impact: watcher`, and sent by Web Push. Not a Response Needed: the cap is the limit working. The watcher posts it only when `GET /api/fleet/drain-notices/latest` says one is due. A project the key cannot write is 404 |
| POST | `/api/fleet/drain-notices` (`outcome: refused`) | API key | A standing watcher's refused start (GRPH-2290, P115 D2): `watcher` (its wave tag), `text` (the server's refusal), optional `prd` (the refused PRD; absent when the PRD listing itself was refused) and `project_id` (else the key's). Lands in the watcher's own project, not the PRD's, so a PRD outside the project still alerts someone. Writes one live `watcher_refused` alert per recipient (project owners) per watcher and PRD, listed by `GET /api/me/alerts` with `impact: watcher`, and sent by Web Push. The same text again changes nothing (`changed: false`); different text replaces the row. A project the key cannot write is 404; a revoked key is 401, so the watcher's `--on-notify` hook is its only notice |
| POST | `/api/fleet/drain-notices` (`outcome: watcher_started`\|`watcher_idle`\|`watcher_stuck`) | API key | A standing watcher's start and finish notices (GRPH-2292, P115 D3): `watcher` (its wave tag), `condition` (the PRD or item the work is on), optional `text` and `project_id` (else the key's). One post when the watcher starts a child, one when it ends: `idle` on exit 0, `stuck` otherwise. Writes one `watcher_notice` alert per recipient (project owners), listed by `GET /api/me/alerts` with `impact: watcher`, and sent by Web Push. Each post is its own notice. A project the key cannot write is 404 |
| PUT | `/api/fleet/watchers/pause` | JWT (person) | `{project_id, watcher, paused}`: a person pauses (or resumes) a watcher by its wave tag (GRPH-2292). A paused watcher's next cycle starts nothing and logs that it is paused; children already running finish. Needs write on the project; idempotent; recorded as `pause_watcher` / `resume_watcher` |
| GET | `/api/fleet/watchers/paused` | JWT or API key | `{paused: [...]}`: the watcher tags paused. An API key reads across the projects it can write (optionally narrowed by `project_id`), which is what a watcher polls each cycle; a person names `project_id` and needs read on it |
| POST | `/api/fleet/watchers/report` | API key | `{project_id?, watcher, event, every}`: one standing watcher cycle (GRPH-2342), stamped per project and wave tag in `watcher_reports`. `gbfleet until --on <event>` posts it on every cycle that is not paused. `every` must be above 0; a project the key cannot write is 404 |
| GET | `/api/fleet/watchers` | JWT (person) | `?project_id=`: the project's watchers by wave tag, for the box UI's Pause/Resume (GRPH-2307). `{project_id, watchers: [{watcher, paused, last_kind, last_title, last_at}]}`: every tag with a `watcher_cap`/`watcher_refused`/`watcher_notice` row or a live pause; the `last_*` fields are its newest notice and null for a tag known only by its pause. Needs read on the project |
| GET | `/api/fleet/drain-notices/latest` | API key | A watcher's own last cap notice (GRPH-2289): `watcher`, read across the projects this key can write. Answers `{watcher, condition, posted_at, started_since}`; `condition` is null when this key's watcher never posted one. `started_since` is whether a seat whose wave starts with `watcher`, minted by an agent on this key, was created after it — a start. Scoped to the calling key, so another credential's watcher never silences this one |
| POST | `/api/fleet/unstick` | API key | A `gbfleet until --on stuck` watcher's record per drain and stuck reason (GRPH-2286, P115 D1): `project_id`, `drain`, `reason`, `action`. `state` answers `{seat, seat_id, alert_open}`: `seat` is `unused`, `consumed` or null (none minted, or one that expired never registered — not an attempt). `mint` (with the watcher's registered `agent_id`) mints the one unstick seat, wave `unstick:<drain>:<reason>`, and answers 409 with the state once an attempt is recorded; `mint_enrolment` refuses a second seat of that wave too. `alert` (optional `prd`, `text`) writes one live `drain_stuck` Response Needed per recipient (PRD owner, else project owners) and nothing while one is live; `clear` sets `cleared_at`. A project the key cannot write is 404 |
| POST | `/api/fleet/model-inventory` | API key | One harness's model listing on one machine (GRPH-2279, P116): `project_id`, `machine`, `harness`, `binary_version`, `asked_at`, and `models` — absent or null is unknown (the harness cannot be asked), `[]` is a harness that listed none. Upserts on `(project, machine, harness)`; a report whose `asked_at` is older than the stored one is ignored and answers `stored: false`. A project the key cannot write is 404. A bench run posts each tier-map harness's listing before it plans, and carries on if the post does not land |
| GET | `/api/fleet/model-inventory` | Session | `?project_id=` — every stored listing with `state` `unknown` / `empty` / `listed`, `asked_at` and `reported_at` |
| GET | `/api/harness/guidance` | JWT | PRD-47 S12 — routing per function and effort band (derived from `fleet_status.measured`), graded on the server: each row carries a `verdict` (PREFER ≥80%, OK 65–79% or a cheaper pick within 4 points, AVOID under 65%, PROBE when nothing clears the floor), a `confidence`, the pick, evidence and the fallback with its rate. Also the `verdict_rules`, the R1–R7 `grading_rules` with thresholds, a generation stamp (window, floor, attempts, supervisors served), `served_text` (the exact `routing_guidance` string `fleet_status` carries) and the verbatim `fleet_status` JSON. Optional `window_days` (default 90) |
| GET | `/api/harness/ladder` | JWT | GRPH-1338 — the ladder in force for the caller. `project_id` required; readable projects only (404 otherwise). Returns `policy` (the project policy's rungs in order, then the `LADDER_RUNGS` it removed with `removed: true`), `override` (the caller's profile ladder, or null when they follow the policy), `effective` (what `fleet_profiles.ladder_of` resolves) and `refused` (profile rungs the policy removed — "Can't add back"). Each rung is `{rung, label, description, removed}` (`subscription`, `api_key`, `local`). Writes stay on `PUT /api/fleet/profile` |
| GET | `/api/harness/routing/{item_id}` | JWT | GRPH-1338 — why one item was routed where it was: `item_key`, `stage`, `claimant`, `attempts` (`routing.attempts`, in order, reasons verbatim), `latest` (`{verdict, entitlement_id, why}`, `why` verbatim) and `at`. An item with no routing rows has `latest: null` and `reason: "never routed by capacity"`. No per-rung skip trace is recorded, so none is returned. 404 when the item's project is unreadable |
| GET | `/api/platform/plan-grant` | JWT | GRPH-1343 — the self-host plan grant's verdict: `{ok, plan, issued_at, expires_at, reason}`; `reason` is `missing`, `bad_signature`, `unknown_key`, `wrong_org`, `expired` or `older_than_installed` when `ok` is false. Read from memory; the signature is not re-verified per call |
| POST | `/api/platform/plan-grant` | JWT (person) | GRPH-1343 — install a signed plan grant: body `{grant_b64, signature_b64}` (canonical JSON `{org_id, deployment_id, plan, issued_at, expires_at}` in unix seconds, and a raw 64-byte Ed25519 signature over its exact bytes). Returns the verdict. A grant replaces the installed one only when its `issued_at` is later (`older_than_installed` otherwise). Self-host only (422 hosted); never an API key (401) |
| GET | `/api/harness/capacity` | JWT | PRD-62 S5 — per entitlement of the project's org: headroom state, reset cadence, this week's tokens (unreported is a count) and a projected exhaustion time or the reason there is none; the owner's stated `next_reset_at`; on an `unreachable` entitlement its `last_known_state`; and `burn_down` — the current budget period (placed only from a token budget, a stated next reset rolled forward by a `daily`/`weekly`/`monthly` cadence, else `available: false` with the reason), budget left over the period as a series, and the server's forecast verdict (`runs_out_early`, `on_track`, `stopped` for a broken entitlement, `run_out`, `no_spend`) at the last 3 steps' rate; plus the org rollup: `items_routed` (distinct items the router claimed last week), share of stated headroom used last week (null when no budget is stated; with any unreported spend, `share_is_lower_bound` is true and the share is a floor, shown as "≥N% (+M unreported)") and waves ended by capacity / items deferred to a reset, reported as not recorded (null), never 0. GRPH-1337 adds, per entitlement: `runner` (`label` of the runner or agent it is declared on, `owner` for a subscription; null when unknown), `daily_tokens` (7 entries, trailing 7 UTC days, oldest first; a day with no spend report is `null`, never 0) and `seen_at` (when the `vendor_text` was recorded; null with no text); `org` (`name`, `entitlement_count`); and `routing_decisions`: RoutingDecision rows for the org over the trailing 7 days grouped by verdict (`claimed`, `held`, `deferred`, `review_reserve`, `next_rung`), each with `label`, `count`, `note` and up to 5 `recent` rows (`item_key`, `entitlement_id`, `reason` verbatim, `at`). `claimed` and `next_rung` are the claim rows the router writes (on an entitlement / on none), `held` its reservations; the router writes no row when it defers an item to a reset or when the review reserve refuses a build, so `deferred` and `review_reserve` are `count: null` with a `not recorded` `note`, never 0. With no rows at all `reason` is `no claims routed in window`. `project_id` required; 402 off team/enterprise |
| GET | `/api/harness/capacity/replay` | JWT | GRPH-1712 — re-rank this project's routing decisions of the last `days` (default 7, max 90) under a draft policy (`tie_break`, `when_exhausted`, `ladder` and the per-rung orders `subscription_order`, `api_key_order`, `local_order` comma-separated, `routing_mode`, and GRPH-1713's `subscription_tie_break` / `api_key_tie_break` / `local_tie_break` — a rung's own tie-break; the rung orders apply only with `routing_mode=custom_hierarchy`; an absent key keeps what each decision recorded), from the candidates each decision stored. Returns `decisions`, `replayable`, `not_replayable` (rows recorded before candidates were stored — never counted as "would not have moved"), `moved` (outcome differs from the one the decision's own recorded policy gives on the same candidates), `held` (moved ones the draft would hold until a reset), up to 5 `examples` and `reason`. `moved`/`held` are null when nothing is replayable. 422 on an unknown value; 402 off team/enterprise |
| POST | `/api/harness/surface` | API key | Skill and MCP server **names** a child on this host would load, posted by `gbfleet surface` / `gbfleet doctor`. Source type only (`user`, `project`, `seat`, `claudeJson`) — URLs, headers and paths are dropped. A list marked `checked` but omitted is stored as `unknown`, not as empty. 404 (never 403) when the key cannot write the project. The Harness page reads the newest report per project |
| GET | `/api/harness` | JWT | The Harness page's whole read (PRD-38 PR 2, re-keyed PRD-41 S1/S3): family rollups of vendor x model x version x capability x size band, each with nested leaves (grey under the floor), `n`, `below_floor`, sampling counts, skew badge, median seconds, a cost proxy that states when it will not compare, utilization (tokens per sign-off or its reason, median turns against budget, budget-exhaustion share, each with a reporting count), and two sampling sides (`samples.natural` and `samples.probe`) that are never summed. `review_cells` are F1–F3, grey below five checked verdicts, labelled "by touchpoint overlap". `probe_suggestions` fire on a newly declared vendor/model/version, never on a schedule. Serves the capability enum (`capability_set`) and the derivation's coverage. `window_days` (default 90); `versions=current` (default, newest binary per vendor+model plus the previous one across a version change) or `all` |
| GET | `/api/harness/grid` | session or API key (project reader / key writer) | GRPH-1862 — the same cells as `GET /api/harness` for `gbfleet harness grid`, each carrying a `baseline` block (`suite_id`, `suite_version`, `binary_version`, `n`, `rate`, `below_floor`) from the bench baseline records for the same vendor, model and binary_version, or `null` when there is no run (never 0). Baselines are never pooled into `samples.natural` or `samples.probe`; family rollups carry no `baseline`, which is per function. Optional `window_days` (1–1000). 404 when the caller cannot reach the project |
| GET | `/api/harness/savings` | session or API key (project reader / key writer) | GRPH-P117 Savings measure — what tier routing saved over the window, routed attempts (`tier_source = decider`) against the holdout (`tier_source = holdout`), same project, one row per scorer head in `scorers` (GRPH-2315: a refit is a new head, so a window spanning one returns a row per head; there is no pooled total). Each row carries `head` (null for attempts recorded before heads were kept), and `routed` and `holdout` each carry `n` (first attempts), `signed_off`, `sign_off_rate`, `signed_off_items`, `wall_seconds_per_sign_off` and `tokens_per_sign_off` (every attempt on the item in the numerator, bounces included — PRD-41 D16; `null` when unreported, never 0), `wall_reported`, `tokens_reported`, `size_bands` (S/M/L mix) and `below_floor`. Per row: `below_floor` (either group under the floor — the figures are still returned with their n and must never be shown as a saving; no holdout means no baseline), `frontier_routed`, `cheap_failures_avoided` and `cheap_sign_offs_forgone` (estimates: frontier-routed items × the holdout's cheap failure / sign-off rate, `estimate: true`), `saved_per_sign_off` (`wall_seconds`, `tokens`: holdout minus routed). Top level: `floor` (20 per group), `per_scorer` (true), `scorers` and `calibration` (`head`, `s0` of the resolved tier scorer, or `null`). `routing_saving` (GRPH-2466) is the console's per-tier comparison: one cell per `tier_requested`, a cell below the floor of 20 sign-offs per group listed under `cells_left_out` with its reason and never summed in; with GRPH-2467 each cell carries `saving_usd`, `price_version` and, when it has no money figure, `usd_reason` (`no_list_price` with `unpriced_models`, or `tokens_<reason>`), and the total carries `usd`, `usd_partial` and `price_version`. The savings report (GRPH-2467, GRPH-P126) adds: `prices` (`table` `llm_meter.PRICES`, `version`, `basis` `list_price`: the box's one price table, applied on read, nothing priced is stored); `tokens_saved` (`tokens`, `partial`) and `cost_saved` (`usd`, `partial`, `price_version`, `basis`) over the qualifying cells, each `null` with a `reason` when there is no figure, `partial: true` when a cell was left out or has no figure for that measure; `weekly_tokens_saved`, one entry per ISO week of the window (`week`, `this_week_so_far`, `partial_from`, `tokens`, `partial`; `partial_from` is the date the window starts in a week its start cuts, present only on that first week), where each week is the routing saving of that week's rows alone with the floor applied to the week, so a week with no figure is `tokens: null` with its `reason` (`nothing_reported`, `no_holdout`, `holdout_too_small`, …) and never 0, and the weeks do not add up to `tokens_saved`; `tokens_by_model_and_tier` (`price_version`, `basis`, `rows` per `tier_requested`, `vendor`, `model` with `attempts_finished`, `tokens_attempts`, `tokens_in`, `tokens_out`, `tokens`, `tokens_partial`, `usd`: tokens nobody reported are `null` with `tokens_reason: not_reported`, and a model the table cannot price has `usd: null` with `usd_reason: no_list_price`, never $0); and `created_to_done_by_week`, one entry per week that had an item created or done (`week`, `this_week_so_far`, `partial_from` as above, `items_created`, `items_done`, `created_to_done_count`, `created_to_done_seconds`, `mean_seconds` over the items the count covers, `null` with `reason` `none_done` or `not_measured`). Optional `window_days` (1–1000, default 90). 404 when a key cannot reach the project. The same figures are the MCP tool `tier_savings` (GRPH-2314) |
| GET | `/api/harness/impact` | session or API key (project reader / key writer) | GRPH-P126 Impact read — the console's five impact groups for one project, computed on the box at read time from the weekly work-summary row functions (`work_summary.py`) by the rules of graphban-control's `server/src/impact.ts`; nothing is cached. Optional `from` and `to` (ISO dates; default the 12 weeks to today): the range covers the ISO weeks whose Monday falls in [`from`, `to`]. 422 when `from` is after `to` or the range spans more than 1000 days. Returns `range` (`from`, `to`), `coverage` (`deployments_reporting_v2`, `deployments_v1_only`, `partial`, `has_v2`) and the groups: `caught_before_merge` (`refusals`, `catches`, `friction`, `high_risk_catches`, `unclassified_catches`, `high_risk_partial`, `catches_per_100_signed_off`, and the same counts under `rule_gates`, `review` and per rule in `per_rule` with `level`, `risk_class` and `would_refuse`), `rule_effect` (`floor` 20, `weeks` 26, `window`, and `rules`: per rule a `status` of `available`, `not_enough_data`, `no_comparison_period` or `unavailable`, with `observing` and `enforcing` each carrying `signed_off_items`, `fixes_after_signoff` and, when available, `fixes_per_100_items`; the window is the 26 weeks to `to`, whatever `from` is), `fixed_without_you` (`fixes_merged`, `fixes_found_by_fleet`, `fixes_refixed`, `blocking_fixes_closed`, `found_by_fleet_pct`, `stuck_pct`, `mean_seconds_blocked`, `tokens_per_fix`, `share_of_signed_off_pct`; `person_time` is always unavailable with `person_time_not_available`, because estimated person time is the console's), `delivery` (created to done: `kind` `buckets` with `items_done`, `buckets`, `median_bucket`, `share_within_24h_pct`, `per_week`, `rows_left_out` and `partial`, or `kind` `mean` with `is_mean` and `mean_seconds_created_to_done` when no week reports buckets) and `human_attention` (`decisions_per_100_signed_off`, `mean_seconds_waited`, `per_week`). Every group and every ratio carries `status`: `available`, or `unavailable` with a `reason` (`no_rows_reported`, `not_reported`, `no_line_rows`, `signed_off_not_reported`, `inconsistent_counts` and the zero-denominator reasons such as `no_signed_off_items`). A group with no rows in the range is `no_rows_reported` (`no_line_rows` for `fixed_without_you`); the box computes every kind of row itself, so it never answers the console's `needs_work_summary_v2`. A count nobody reported is `null` and never 0; a ratio is taken only over the rows that reported both of its numbers and carries them as `numerator` and `denominator`; a share larger than its whole is refused as `inconsistent_counts`, never clamped. There is no per-person or per-agent value. 404 when a key cannot reach the project |
| GET | `/api/harness/recommendations` | JWT | Cards R1–R7 produce (R7 an entitlement that routinely resets with headroom unused or runs out early, PRD-62 S5; R5 a cell vs its per-capability prior, R6 a better measured row dropped as not installed or an unenforceable cap): each with the cells it fired on, the sibling cells it did not, its thresholds, drafted text or target, and a **replay** re-ranking the resolutions recorded at launch under the proposed change. `org_id` (org admin) names the projects on each card. Hides cards this caller already accepted or dismissed at the same `evidence_hash` (`include_seen=true` shows them). Reading also drafts lesson candidates for cells that just crossed the sample floor; nothing is published |
| POST | `/api/harness/recommendations/mark` | JWT | Record that this caller accepted or dismissed a card at this evidence (`card_key`, `evidence_hash`, `action`). **Applies nothing** — R1/R2 accept by a commit somebody makes, R3/R4 by PUTting the PRD-37 profile or policy routes. An accepted card drafts a lesson candidate; when its numbers move the hash moves and the card returns |
| PUT | `/api/harness/platform/share` | JWT | Opt into or out of the platform average (PRD-38 D13 / PRD-41 D11). Hosted: org admin, `org_id` required, opting out recomputes immediately. Self-hosted: instance toggle; opting out stops the nightly contribution and the hosted recompute drops this contributor |
| GET | `/api/harness/probe/candidates` | JWT | **410 Gone** — retired by GRPH-P98; the body points to `gbfleet bench run`. Probe history is kept |
| POST | `/api/bench/runs` | API key (project writer; the MCP `bench` tool is planner-gated) | Open a baseline run (GRPH-1856, P98 §4): body `{vendor, model, binary_version?, suite_id, suite_version, tasks[{id, title?, description?, touchpoints?}]}`. Creates a scratch project and one bound worker seat per task; the source project is unchanged. Returns `{id, project_id, seats[]}`. 422 names a missing vendor, model, suite id or suite version; a session JWT is 401 |
| POST | `/api/bench/seat` | API key (project writer) | GRPH-1888 — a fresh seat for one task of an open run, minted as the task starts so a long run's later tasks never find their seat expired (`open_run`'s seats expire after the 30-minute enrolment TTL). Body `{run_id, task_id}`; returns `{run_id, task_id, item_id, kind, delegation_id, enrolment_code}`. The new seat replaces the task's recorded seat. 404 for a run not opened from the caller's project or a task not in the run |
| POST / GET | `/api/bench/results` | POST: API key (project writer). GET: session or API key (project reader) | POST stores one baseline record (201) keyed by vendor, model, binary_version, suite id and suite version: `outcomes[{task_id, outcome, capabilities?, tokens?, wall_seconds?}]` with `outcome` one of `never_registered`, `no_branch`, `check_red`, `check_green`, `timed_out`, `harness_error`; the server computes per-capability rollups (scored `n`, `green`, plumbing `excluded`). `tokens` is null when no task reported any, never 0. Optional `planned` (tasks the run plans) and `quick` (bool, set by the request): with `planned`, outcomes for the same pair, suite and quick flag accumulate into one record, returned with `status` (`full`/`partial`/`quick`), `tasks_done`, `tasks_planned` and `label` (`12 of 31 tasks`; `quick, 2 of 3 tasks` while a quick record is unfinished, then `quick`); a record accepts posts until every planned task has reported, partial until then, and quick never converts. `gbfleet bench run --quick --task X` (a quick request's unit of work) posts `quick` with the quick sample's size as `planned`. Only full records feed the grid baseline, comparison and tier guidance; a cell with none carries `baseline_incomplete` instead. `planned` below 1 is 422. Never written to `AttemptTelemetry`, never read into a natural or probe rate. GET lists them, optional `vendor`/`model` |
| POST | `/api/bench/snapshot` | session (project writer; an API key is 401) | GRPH-2650 (P135 "Publish snapshot") — the published snapshot of the runs a person names: body `{run_ids: [...]}` (422 when empty). Returns `{schema_version, box_version (the box CalVer), generated_at (UTC, seconds), snapshot_date, floor, rows[], suites[], missing[], redacted[]}`; a run not named is absent, a named id not on the project is listed in `missing`. Rows carry the "What is published" fields (GRPH-2646..2648). The snapshot holds no API key, agent id, user or org name on the box, or absolute file path: any string carrying one is nulled and its location listed in `redacted` as `{row, field}` (never the value); a public suite id such as `repo:asc-me/graphban` is checked for keys and paths only. Read-only |
| GET | `/api/bench/suite` | session or API key (project reader) | The repo suite (GRPH-1857, P98 §3): `{version, tasks[]}`; version is 0 before any write. Task rows carry the §1 manifest fields (`id, kind, base_sha, title, description, acceptance, touchpoints, capabilities, size_band, check{command, tests}, reference, expect, ref`) |
| POST | `/api/bench/suite/adopt` | API key (project writer) | Body `{expected_version, tasks[]}`. Adds tasks (an existing id is replaced) and bumps the version by one; returns the new suite. 409 `{error: "conflict", code: "stale_version", detail, hint, current_version}` when `expected_version` is stale (a retryable state conflict, not a policy refusal); 422 names the task and the field (missing `base_sha`, unknown capability, a build task with no `check`, a non-boolean `quick`). Each task may carry `quick: true` (GRPH-2256) to put it in the fixed quick sample a quick request plans; 422 when the resulting suite's quick rows miss a leaf its rows cover (by leaf id, not by count) |
| POST | `/api/bench/suite/remove` | API key (project writer) | Body `{expected_version, task_ids[]}`. Removes tasks and bumps the version by one; 409 with the current version when stale; 404 for an id not in the suite; 422 when the removal leaves a covered leaf with no quick row (GRPH-2256) |
| POST / GET | `/api/bench/vendor-terms` | POST: session (project writer; an API key is 401). GET: session or API key (project reader) | GRPH-2651 (P135 "Publish snapshot") — POST records a person's approval that a vendor's terms allow publishing its bench rows: body `{vendor, terms_url}` (an http(s) link; 422 otherwise); the vendor is folded to the company (`claude` is `anthropic`) and a second record replaces the first. GET lists `{vendor_terms[{vendor, terms_url, recorded_at}]}`. The published snapshot omits every row of a vendor with no record and lists it under `withheld[{vendor, rows[]}]`; approved vendors on published rows are listed under `vendor_terms[{vendor, terms_url}]`. Each snapshot row carries `tasks[{task_id, suite_id, suite_version, base_sha, title, brief}]` — base sha and brief from the project's repo-suite manifest for a row on suite `repo`, `all` or `repo:<owner>/<name>` (`manifest_version` names the manifest version read); null for a template-suite task, a task no longer in the manifest, and a task adopted again after the run was posted (the manifest keeps only the current brief) |
| POST / GET | `/api/bench/requests` | POST: session (project writer; an API key is 401). GET: session or API key (project reader) | GRPH-2089 (P108 D1) — POST records a bench request (`status` `queued`; query `mode=quick` (default, `suite` `quick`: the suite's fixed quick sample) or `mode=full` (`suite` `all`); 422 otherwise) or returns the project's open one (`queued`/`running`); at most one is open. GET returns `{request}`: the open request, else the latest, else null. Carries `pairs[{vendor, model, state, baseline_id, failure, skip_reason}]`, `current`, `failure` |
| POST | `/api/bench/requests/{id}/cancel` | session (project writer) | Cancels an open request; 409 when it is already settled |
| POST | `/api/bench/requests/claim` | API key (project writer, line-drain agent) | Body `{agent_id, lease_seconds?}`. Takes the queued request as a lease and moves it to `running`; `{claimed: false}` when none is open; 403 when `agent_id` is not on a line-scoped seat; 409 when another drain holds it. A lapsed lease returns the request to `queued`, keeping settled pairs |
| POST | `/api/bench/requests/{id}/heartbeat` | API key (the holder) | Body `{agent_id, lease_seconds?}`; extends the lease. 409 when the caller does not hold it |
| POST | `/api/bench/requests/claim-task` | API key (project writer, line-drain agent) | GRPH-2248 (P113) — Body `{agent_id, line_id?, lease_seconds?}`. Takes the next `pending` task across every pair of the open request as its own lease (the task becomes `running`). Returns `{claimed, request, pair{vendor, model}, task{task_id}}`; `{claimed: false}` when nothing is pending. A task whose lease lapsed goes back to the pool for whichever drain asks next |
| POST | `/api/bench/requests/{id}/task-heartbeat` | API key (the task's holder) | Body `{agent_id, vendor, model, task_id, lease_seconds?}`; extends that task's lease. 409 when the caller does not hold the task |
| POST | `/api/bench/requests/{id}/outcome` | API key (the task's holder) | Body `{agent_id, vendor, model, task_id, outcome, detail?, binary_version?}`. Records one task's outcome (the task becomes `done`, with the drain and harness binary version). A late post from a drain whose lease lapsed is accepted only while no other drain has claimed the task; otherwise 409, as is a second outcome. The request becomes `done` once every task is settled |
| POST | `/api/bench/requests/{id}/progress` | API key (the holder) | Body `{agent_id, pairs[{vendor, model, state, baseline_id?, failure?, skip_reason?}], failure?}`. Upserts pairs by vendor and model; `state` is `pending`, `running`, `done`, `failed` or `skipped`. The request becomes `done` once every pair is settled; a non-empty `failure` makes it `failed` |
| POST | `/api/harness/probe/runs` | JWT | **410 Gone** — retired by GRPH-P98; the body points to `gbfleet bench run`. Probe history is kept |
| POST | `/api/harness/review-checks/run` | API key | Recompute `harness_review_checks` over the 14-day window — the nightly job's entry point (PRD-41 D6). Optional `project_id` |
| POST | `/api/harness/platform/roll` | API key | Recompute `platform_rollups` from the orgs that opted in — the nightly job's entry point. Hosted only. Reads rollups, never raw rows, and writes no org id |
| POST | `/api/harness/contribute` | API key | Nightly self-hosted contribution: POST the D11 field set over the deployment-sync credential when `telemetry_share` is on |
| POST | `/api/harness/snapshot/fetch` | API key | Pull `GET /api/platform/snapshot` into `capability_priors` (`source=platform`, dated) |
| POST | `/api/harness/platform/snapshot` | API key | Nightly `capability_snapshot` after the platform roll. Hosted only. `n` as a band, no identifier |
| POST | `/api/platform/contributions` | API key (sync) | Hosted accept of a self-hosted instance's capability rollups (PRD-41 D11). D11 key set only; a model string seen from fewer than three instances is stored as `other` under its vendor until the third, which un-redacts forward only. Optional `savings` (GRPH-2304): the box's weekly tier-routing savings rollup, each row exactly `week`, `scorer_hash`, `cheap_model`, `cheap_binary_version`, `frontier_model`, `frontier_binary_version` and `routed_`/`holdout_` `n`, `signed_off`, `wall_seconds`, `tokens` (422 otherwise), unique on week, scorer hash and model pair (a repeated key is 422); replaced whole on each accept, dropped on opt-out. The reply adds `savings_accepted` |
| GET | `/api/platform/snapshot` | API key (sync or read) | The published capability prior. `n` as a band, no org, project or instance identifier. `savings` (GRPH-2304) is the cross-install tier-routing savings figure: `figure` (`contributors`, `n` as a band, `weeks`, `weeks_published`, `weeks_withheld`, `scorers`, `routed` and `holdout` each with a banded `n`, `sign_off_rate`, `wall_seconds_per_sign_off`, `tokens_per_sign_off`, and `saved_per_sign_off` holdout minus routed) pooled over the weeks where PRD-38 D13's floors hold, checked per week — at least 3 contributors with n ≥ 5 of their own that week, week n ≥ 20, none above 60% — else `figure: null` with `reason`; `floors` and `dedup` (no cross-box dedup) always |
| GET | `/api/admin/harness/platform` | JWT (operator) | The platform view whole, with `orgs_contributing`, `top_org_share` and whether each cell passes the serving floor. Gated twice (hosted + platform-admin), 404 otherwise |

## Live (PRD-33)

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| GET | `/api/live` | JWT | Observe Live board: humans → agents → leases → recorded PRs. `project_id` required; `user` filters. `online_agents` counts by the shell badge's `live_agents` rule (heartbeat inside the presence TTL, not quarantined): a quarantined agent is always `state: offline` and carries `quarantined: true`. JWT only, same posture as `/api/fleet/presence`. No MCP tool. |
| GET | `/api/live/feed` | JWT | The project-wide stream: the last calls across every agent on `project_id`, newest first, each row naming `agent_id` and `agent_label`. Unattributed calls are not in it. `limit` ≤ 200. `state: never` is the empty. |
| GET | `/api/live/{agent_id}/feed` | JWT | What one agent did, newest first (PRD-34): every MCP call it made, reads included, `source: observed`, or `reported` from a heartbeat that carried a status. Each row says `write` by the dispatcher's own read-only set. `project_id` required; `limit` ≤ 200. `state: never` is the empty. 404 for an agent off this project. |
| POST | `/api/live/sweep` | JWT (writable) | Run the feed's retention sweep (`AGENT_CALL_RETENTION_DAYS`) by hand for `project_id`. Same code path as the amortised sweep on the write path; `/health` counts that one's failures as `agent_calls_sweep_failed`. |

**Not a forge feed and not a filesystem watch.** PRs are URLs already stored on holdings (`recorded` / `unrecorded`). Files are leases (`unreserved` is not idle). Agents with no user sit in Unattributed, not off the board.

Agent presence is **derived from last contact**, never stored — an agent that dies doesn't
report it, so a stored status would read healthy for a process killed an hour ago. A revoked
credential reads `offline` immediately rather than waiting out the TTL, and *without* backdating
`last_seen_at`: the agent really was seen when it says: what changed is that its key no longer
works.

Only keys carrying a `fleet_wave` tag are swept by **End wave**. A hand-minted credential is
somebody's long-lived key, and revoking it would be a surprise that button never promised.

## Runs (GRPH-2215)

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| GET | `/api/runs` | JWT | The Runs report: one row per supervisor drain in this box's ledger, newest first, whichever machine ran it. `project_id` required; `outcome` (`running`, `drained`, `stalled`, `stopped`, `expired`, `ended, no exit recorded`), `scope` (`prd:<id>` or `line:<id>`) and `machine` filter; `limit` ≤ 500. An open run reads `running` only while one of its agents is inside presence. A fact with no record reads `not recorded`. Runs that ended more than `LLM_SPAN_RETENTION_DAYS` (90) ago are not listed and are deleted at boot. No MCP tool. |
| GET | `/api/runs/{run_id}` | JWT | One run's report (GRPH-2216): `run` (the list row), `timeline` (claims, reviews, bounces, merges by the run's agents; call detail past `AGENT_CALL_RETENTION_DAYS` (7) reads `call detail expired`), `children` (vendor, model, wall clock, outcome per seat) and `left_behind` — orphaned branches, unsigned reviews, red CI on its PRs, offline agents still holding work — each check run at read time and reading `ran, found N`, `ran, found nothing` or `could not run: <why>`. `project_id` required; 404 for an unknown run or one in another project. No MCP tool. |

## PRDs

| Method | Path | Auth | Notes |
| --- | --- | --- | --- |
| GET / POST | `/api/prds` | JWT |
| GET / PATCH | `/api/prds/{id}` | JWT |
| GET / POST | `/api/prds/{id}/versions` | JWT |
| POST | `/api/prds/{id}/link` | JWT |
| GET / POST | `/api/prds/{id}/requests` | JWT | PRD↔request links (many-to-many; GRPH-1140). `POST {request_id}` links; refused 409 on a closed PRD, 404 for a request in another project.
| DELETE | `/api/prds/{id}/requests/{request_id}` | JWT | Unlink (same refusals). `GET /api/prds` summaries carry `request_count`, `request_votes`, `request_types`. |
| GET | `/api/prds/{id}/request-suggestions` | JWT | Unlinked requests scored against the PRD's sections (`{available, suggestions[{request_id,title,type,votes,score}]}`, score ≥ 0.55). `{available:false, suggestions:[]}` when the embedder fails — not an empty match list |
| POST | `/api/prds/{id}/ai` | JWT | one-shot AI command (expand/risks/summarize/grill) |
| POST | `/api/prds/{id}/grill/stream` | JWT (SSE) | interactive grill — clarifying questions (AL-67) |
| POST | `/api/prds/{id}/grill/apply` | JWT | fold grill decisions into a proposed PRD body |
| POST | `/api/prds/{id}/grill/prototype` | JWT | emit the paste-ready prompt-pack for one high-fidelity question; records the handoff as a grill turn (GRPH-235) |
| POST | `/api/prds/{id}/grill/prototype/verdict` | JWT | carry the prototype's human verdict back into the grill (screenshot attachment cited); PROPOSES the high→low fidelity flip — never applies it (GRPH-235) |
| GET / POST | `/api/prds/{id}/evaluate` | JWT | pre-approval quality (GRPH-80). GET is mechanical (sections + coverage gaps, no chat). POST asks the LLM for ambiguity/testability. Ungraded is not a fail; never mutates status |
| GET | `/api/prds/{id}/coverage` | JWT | Per-section task rollup. `gap` is a missing task on a buildable section; `empty` is a heading with no substance. Does not emit an occupancy percentage |
| POST | `/api/prds/{id}/decompose` | JWT | Propose one tracked task per uncovered section. `create=true` files them and requires approval; a dry run still proposes on a draft. Framing sections are skipped unless `include_prose=true`. Not done within 45 s, it answers `pending: true` with a `job`; the same call again joins that job, on whichever worker process it reaches, and returns its result (GRPH-2377) |
| GET | `/api/prds/{id}/decompose/jobs/{job}` | JWT | A decompose that answered `pending`, read from its `decompose_jobs` row so every worker process answers it: its result once done, else a reply whose `status` is `running` (`pending: true`), `failed` (with `error`) or `lost` (the process running it stopped; send the call again). Never waits. 404 for a job of another PRD or one whose result expired (GRPH-2377) |
| GET | `/api/prds/{id}/renumbers` | JWT | Undismissed renumber notices of this PRD (GRPH-2537). The id in the path is the one it holds now; notices from every id it has held are listed. Each names `old_id`, `new_id`, and every citation the rewrite changed: `citations` is that list (`{where, id, owner}`), and `message` names each one as `where (id)` (or says no citation was changed). The same notice is on the PRD page and in sync status. `console_spec`: `pending` until the next pull settles it to `held` (the console still has a spec under the old id) or `absent` (it does not, and the notice says local citations of the old id point at nothing). Needs read on the PRD |
| POST | `/api/prds/{id}/renumbers/{notice_id}/dismiss` | JWT | A person dismisses one rename notice; it leaves the PRD page and the sync status (GRPH-2537). Needs write on the PRD. 404 for a notice of another project or one already dismissed |
| GET | `/api/prds/{id}/grill` | JWT | The grill as the server knows it. No client transcript |
| POST | `/api/prds/{id}/grill/defer` | JWT | Deliberately leave a dimension open |
| GET | `/api/prds/{id}/baseline` | JWT | The agreed spec, or null if this PRD has never been approved |
| GET | `/api/prds/{id}/baselines` | JWT | The whole baseline chain, oldest first |
| POST | `/api/prds/{id}/rebaseline` | JWT | Ask for new frozen intent. Re-opens the grill and does not approve anything |
| GET | `/api/prds/{id}/watcher-opt-in` | JWT (person) | `{prd, opt_in, merge, source, can_set, reason}`: the PRD's watcher opt-in and merge choice, and whether the caller may switch them (GRPH-2307). `source` is who set the opt-in last: `person`, `project_setting` (turned on at approval by the project's watcher-opt-in-on-approval setting, GRPH-2406), or null when never set. `reason` is the refusal the PUT would give when `can_set` is false, else null. Needs read on the PRD |
| PUT | `/api/prds/{id}/watcher-opt-in` | JWT (person) | `{opt_in, merge?}`: opt a PRD in to (or out of) standing watchers. The PRD's owner or a project admin; anyone else is a 403 naming `prd.watcher_opt_in_owner_or_admin`, and an agent key is a 401 |
| GET | `/api/prds/{id}/intent-diff` | JWT | What a rebaseline would change, section by section |
| GET | `/api/prds/{id}/drift` | JWT | Structural divergence from the governing baseline |
| GET | `/api/prds/{id}/scope-drift` | JWT | Mechanical scope drift. No model, no opinion |
| GET | `/api/prds/{id}/completeness` | JWT | What the governing baseline demands that has nothing delivered |
| GET | `/api/prds/{id}/classifications` | JWT | The platform judge's read on each completed item |
| GET | `/api/prds/{id}/evidence` | JWT | What the delivered work offers as proof, bound to the intent it supports |
| GET | `/api/prds/{id}/close-readiness` | JWT | Whether this PRD can close, in which mode, and what is outstanding |
| GET | `/api/prds/{id}/close-report` | JWT | Delivered work against the original intent |
| POST | `/api/prds/{id}/close` | JWT | Close a PRD. The terminal state |
| GET | `/api/prds/{id}/lineage` | JWT | Where this PRD's dropped intent came from and went |
| POST | `/api/prds/{id}/promote` | JWT | Promote dropped intent into a backlog item or a successor PRD |
| GET | `/api/prds/{id}/verdicts` | JWT | Sign-off verdicts recorded against this PRD. Claims with provenance |
| GET | `/api/prds/{id}/audit-brief` | JWT | Everything a repo-holding agent needs to audit this PRD, in one read |
| GET | `/api/prds/{id}/audit-coverage` | JWT | Which intent elements actually carry a verdict |

## Analytics

| Method | Path | Auth | Returns |
| --- | --- | --- | --- |
| GET | `/api/dashboard` | JWT | Aggregated project health |
| GET | `/api/roadmap` | JWT | Phases + milestones + progress |
| GET | `/api/links` | JWT | Typed links |
| GET | `/api/mcp/tools` | JWT | Tool schemas + live call counts |
| GET | `/api/events` | JWT | The audit ledger: who did what, most recent first, scoped to projects the caller can read. The Activity view's filters ride on this same read |
| GET | `/api/usage` | JWT | The Usage page's one aggregate (PRD-47 S14) over every project the caller can read: KPIs with deltas and sparklines, a per-project stacked series, the by-project table, plan limits (`declared: false` on self-host, never a fake zero), and `model_usage` — spawns, tokens and estimated cost per harness and model, from PRD-38 attempt records. There `tokens` is `null` for a pair nobody measured and `cost_usd` is `null` when no list price matches, while `0` is reserved for local compute that really is free, and `tokens_reported` is the count each sum rests on. `coverage` is `partial` when agent-call retention is shorter than the range. `range_days` is 7, 30 or 90 (anything else falls back to 30); `format=csv` exports the by-project table only |

## Platform & integrations

| Method | Path | Auth |
| --- | --- | --- |
| GET | `/api/platform/update-check` | JWT | Whether this instance is current on the channel this box chose (GRPH-2624). `channel` is `stable` or `beta`; a box with no choice stored, including one upgraded from before the column existed, is `stable`. Stable considers the published stable GitHub Release only. Beta considers that cut and pre-releases and offers the newest. `running.channel` is the channel the running version came from (`stable` / `beta` / `unknown` — a release that does not say is not Stable). `cuts.stable` and `cuts.beta` are the newest cut on each channel, and `cuts_state` is `present`, `none` (looked, and there is no cut) or `unknown` (not read — not the same as none). `hold` is `next_stable` when Stable's newest cut is older than the running version: `latest` is null, Install stays disabled, and `note` says the box stays on its version and will take the next Stable release newer than it. Three states: `current`, `available`, `unknown`. Unknown is not current. An unread Beta list is `unknown` and does not offer the stable cut. `apply` is true when not hosted and (compose helper socket or native `/opt/graphban`). `via` is `compose` / `native` / empty. `notes.running` / `notes.latest` are GitHub Release bodies (`present` / `empty` / `unknown`); `notes.latest` is null when current. A definite answer is cached 10 minutes per channel; `?refresh=true` refetches but not inside a GitHub rate-limit backoff, when `feed_error` is `GitHub rate limit: retry after HH:MM (box clock)` and no GitHub call is made. Uses `GITHUB_TOKEN` when set |
| PATCH | `/api/platform/update-channel` | JWT | Store this box's release channel (GRPH-2624): `{"channel": "stable" \| "beta"}`. Anything else is 422 and is not stored. Check, Install and the nightly auto-install follow it. A hosted box returns 403 (`release.hosted_channel`) and the stored channel does not change — the operator sets it, platform admin included (GRPH-2638). On self-host a member who is not a box admin returns 403 (`release.channel_needs_box_admin`). A box with no apply path can still set it. Not part of the auto-update PATCH |
| POST | `/api/platform/update-apply` | JWT | Start an apply of the advertised latest tag. Compose: host helper starts `deploy.sh`. Native: fetch `graphban-<tag>.tar.gz` and start `graphban_host.py upgrade`. Reuses the release the last successful check advertised when this worker saw that same tag — no GitHub API call; otherwise asks the feed again (the cache is per worker process). 202 when started. Hosted 403. No apply path 503. Feed could not be asked (rate-limit backoff, offline) 503. Wrong tag 409. Not MCP |
| GET | `/api/platform/update-progress` | JWT | The current Install's progress, read from its install log: `state` (`idle` / `running` / `succeeded` / `failed`), `steps` (`pending` / `active` / `done` / `failed`, with `started_at`), `current_line`, `error`, `tag`. Missing, unreadable or marker-less log is `idle` with a `reason`, status 200. Secret-looking values are masked |
| GET | `/api/platform/auto-update` | JWT | Auto-update config and status (GRPH-1299): `enabled`, `timezone`, the `check` and `install` windows (`days` Mon=0..Sun=6, `start`/`end` as local HH:MM), `next_check_at`, `last_check_at`, `last_check_state`, and the last auto-install (`last_auto_install_tag` / `_at` / `_outcome` / `_error`). `available` is false with an `unavailable_reason` on hosted boxes and boxes with no apply path |
| PATCH | `/api/platform/auto-update` | JWT | Save the opt-in, timezone and windows. `422` on an unknown timezone, a bad HH:MM, bad days, equal start and end, or any runtime (`last_*`) field. `400` when enabling on a hosted box or one with no apply path |
| GET / PATCH | `/api/platform` | JWT |
| GET | `/api/platform/credentials` | JWT | Every credential in the caller's scope with `state`, `serves`, `is_decider`, derived `used_by`, and `falling_back` — projects pointing here that are NOT getting it because the row is unreachable or out of scope (PRD-25 §4), plus, for a decider that is the scope default, the projects that INHERIT it and so are not getting adjudication either (GRPH-995). Never returns a key, only `key_set`. `is_decider` is true when this row is the project's resolved `memory.decide` pointer (PRD-45 S2) |
| POST | `/api/platform/credentials` | JWT |
| PATCH / DELETE | `/api/platform/credentials/{id}` | JWT | Add, edit (rotation is an edit — the row id never moves) or remove a credential. `409` naming every referencing project and role while anything points at it |
| GET | `/api/platform/model-loads` | JWT | Scoped to a `project_id` the caller can read — box-wide would be a cross-tenant read, since the count alone reports how much traffic other orgs put through the box. Whether this box is paying to reload models between calls: of the recent spans that could MEASURE a load, how many waited and for how long. Spans whose provider does not report loading are excluded, not counted as warm — `reporting` says how many rows the answer rests on, so zero reloads out of zero measurable calls is distinguishable from a clean bill of health. The reading behind `OLLAMA_KEEP_ALIVE` |
| GET | `/api/platform/stack` | JWT | Derived architecture map for the Stack Build view (GRPH-1034): deployables, datastores and wired external services as nodes with per-node liveness and provenance, scoped to a readable project. Read-only aggregate over `/health`, platform providers/credentials/model-loads, and fleet presence |
| GET | `/api/platform/stack/health` | JWT | Per-deployable code-health overlay for Stack (GRPH-1035): three-state rollup (`clean_at_sha` / `has_findings` / `never_scanned` / `stale`) per component from `code_scans`, never a single fabricated score. Head sha comes from the running API identity. Absence is never clean |
| POST | `/api/platform/stack/scans` | API key (project write) | Record a code-health scan for the Stack overlay (GRPH-1047) — the producer ingest path GRPH-P51 §3 deferred, the same write as the MCP `record_scan` tool but reachable by any project-write key so an operator or CI can populate the overlay without a fleet worker. `reported_by` is the posting credential (never caller-supplied); a summary-less finding is a 422 and nothing is stored (absence never reads clean); empty findings is a deliberate clean result. A `tests` scan (GRPH-1061) must send `tests: {passed, failed, skipped}` — missing counts, or fewer findings than failures, is a 422 |
| POST | `/api/platform/stack/app` | API key (project write) | Replace the one current app-topology record for a project (GRPH-1098 / PRD-P55 §2). REST only, same auth as `/api/platform/stack/scans`. Body: `producer_id`, `producer_version`, `mapped_sha`, `components` (`dir`; `""` is the repo root), `infrastructure`, `external`, `unresolved`, `edges` (`from`, `to`, `protocol`, `label`). Every node and edge needs `provenance` `{file, rule, line?}`. An edge may also carry `state` (`set` or `documented`; a commented `.env.example` key is `documented`) and `provenances` (every source of that same edge, so a template line is still visible after it folds into a compose edge). A post with any missing provenance, malformed shape, dangling edge, or env value is **422** with a list of `{path, reason}` (for example `edges[3].provenance` / `missing`) and writes nothing — the previous record stays. An edge may name only a node this post defines; an unknown endpoint is an `unresolved` node with provenance, never a dangling edge. Env **values** are refused (`://`, credential assignments, token prefixes); a bare variable name in `env` is stored. `mapped_sha` of `unknown` is refused — that sentinel is not a commit. Last valid post wins, atomically. `posted_by` is the posting credential, not the declared producer. GET `/api/platform/stack` folds the record's nodes and edges (code-map deployables stay only until the first record) and always includes `mapping`: `mapped` when `mapped_sha` equals the API head, `stale` with both shas when it does not, `unmapped` when nobody has posted, `freshness_unknown` when a record exists but the head is missing or `unknown` — that is never current. `previous_mapped_sha` is the replaced record's sha, empty on the first post. Optional `coverage` (GRPH-2171): `files_read`, `produced_nothing` (lists of paths), `unread` (`[{path, reason}]` — recognised files the producer did not read, e.g. `pom.xml`, `*.tf`, a Kubernetes manifest), and the counts `commented_template_keys_skipped`, `sources_scanned`, `raw_http_calls_mapped`; checked whole like the rest, stored as posted, and returned on the record as `coverage` — `null` when the producer sent none, which is *not reported*, not complete. A non-empty `unread` means the map is partial |
| POST / GET | `/api/platform/reindex` | JWT | Start a re-index of every embedded row in the scope, or read its per-table progress (PRD-25 S4b) |
| POST | `/api/platform/credentials/{id}/retry` | JWT |
| GET | `/api/platform/credentials/scope-default` | JWT | The caller's OWN scope default chat credential, for a model picker that runs before a project exists (GRPH-2119): `{"default": {id, kind, label, model, state} \| null}`. Never the key. Takes no scope: self-hosted it is the deployment's; hosted it is the caller's one org, and `null` for a caller in no org or several. An unreachable default is returned with its `state` |
| PUT | `/api/platform/credentials/defaults` | JWT | Set the scope's default / fallback / embedding / **decider** credential (`decider_credential_id`). `422` for one that has never been validated |
| PUT | `/api/platform/credentials/project` | JWT | Point a project at a credential, with an optional `model_override` and `decider_credential_id`. `409` `UNPROVEN` if the named decider has never been validated (PRD-45 S2) |
| PUT | `/api/platform/credentials/roles` | JWT | Per-task chat overrides (GRPH-316). Unset inherits the project credential. A named unusable credential is ungraded, not a quieter model |
| GET | `/api/platform/credentials/decider-roles` | JWT | Each decider job (`memory.decide`, `grill.classify`, `delegation.tier`) with its pointer at project, org and platform level (`null` where unset) and what it resolves to: `source`, `credential_id`, `head`, `gate_passed` and the `calibration` the pointer carries. A role with no pointer reads `source: "none"`, `head: ""` — it has no decider (GRPH-P105 S1). `scorers` is `{"delegation.tier": [{name, job, auc, gate_passed, cheap_model, created_at}]}`: the stored tier scorers (GRPH-P107 S3), newest first, with the held-out AUC and whether S0 passed; no other role lists any; `tier_cheap_models` lists the project's tier-map cheap cells as `harness:model`, so a scorer pinned outside them reads as inert (GRPH-2306) |
| PUT | `/api/platform/credentials/decider-roles` | JWT | Per-job decider pointers (GRPH-P105 S1). Body `{roles, level}`: `roles` is `{role: {credential_id, head, thresholds, abstain_band, gate_passed, calibrated_head, cheap_model}}` over `memory.decide`, `grill.classify` and `delegation.tier`; `level` is `project` (default) or `scope` (the caller's org, or the platform when self-hosted). Full replacement, `{}` clears; `credential_id: "none"` disables a job. `head` names the head asked (unset: the credential's model). The gate has passed only when `gate_passed` is true and `calibrated_head` equals the head, so a head change re-opens it (D4); `cheap_model` is the tier map's cheap adapter:model a `delegation.tier` calibration was measured against. Each role resolves project → org → platform on its own and a role with no pointer has no decider; `memory.decide` also still honours the legacy `chat_roles` pointer and the decider credential pointers. `thresholds` are numbers in 0–1 and `abstain_band` is `[low, high]`. 404 for a credential outside the scope, 422 for an unknown role or field, a non-decider credential or a bad threshold. Answers are stored per (job, head, state hash), abstentions included, and an unchanged state and head is never asked again |
| PUT | `/api/platform/credentials/decider-roles/tier-scorer` | JWT | Point the project's `delegation.tier` role at a stored scorer (GRPH-2306). Body `{name}`. Reuses the scope's `tier_scorer` credential, creating one if there is none, and writes `head`, `calibrated_head`, `thresholds`, `abstain_band`, `gate_passed` and `cheap_model` from the scorer's stored `s0`. Other roles are left alone. 404 for an unknown scorer or project, 422 for a scorer whose gate did not pass or whose `s0` has no thresholds |
| DELETE | `/api/platform/credentials/decider-roles/tier-scorer` | JWT | Clear the project's `delegation.tier` pointer and leave its other roles alone (GRPH-2306) |
| GET | `/api/platform/providers` | JWT | The AI-provider catalog Settings renders: id, label, kind, whether it embeds, defaults |
| POST | `/api/platform/github/connect` | JWT | Record the GitHub account and repo for this project |
| POST | `/api/platform/github/disconnect` | JWT | Clear that connection |
| POST | `/api/platform/github/create-issue` | JWT | Create a local tracker item for a GitHub issue. Does not push to GitHub |
| POST | `/api/platform/gdrive/connect` | JWT | Record the Drive account and folder for this project |
| POST | `/api/platform/gdrive/disconnect` | JWT | Clear that connection |
| POST | `/api/platform/gdrive/sync` | JWT | Two-way sync of this project's PRDs with the connected folder's `PRDs/` subdirectory |
| GET | `/api/platform/sync-storage` | JWT | Sync storage on Specs (GRPH-1320): the folder path, the blob directory, whether the index is available (or why not), each PRD row's sync state (`in_sync`, `not_exported`, `ledger_changed`, `file_changed`, `conflict`, `read_failed`, `unknown`), a read-only preview report, and the publish destination (GRPH-1761: `state`, `source`, `url`, `path`, `branch`, `previous`, `editable`, `publishing`, `credential` (GRPH-1762: `{set}` only — never the path or the bytes), `pull`, `code_remote_match`). Writes nothing. `editable` is false for a non-admin and for every caller while the box is linked |
| PUT | `/api/platform/sync-storage` | JWT (project owner; 400 hosted) | Save the box's sync configuration: `folder_path`, `blob_dir` (absolute paths; empty restores the default under `SYNC_DIR`). An unreadable path is saved and shown as a failure on that fact |
| POST | `/api/platform/sync-storage/run` | JWT (400 hosted) | Run sync for this project into `<folder>/<project>/PRDs`, then return the refreshed facts and row states plus `run` (the report). An unreadable file is a read failure, not a conflict; a failed export leaves the ledger as it was |
| PUT | `/api/platform/sync-storage/publishing` | JWT (box admin, rule `sync.publishing_needs_box_admin`; 400 hosted) | GRPH-1762: `{enabled}`. Turning it on is a 422 `{field, message}` naming the empty destination field (`path`, `url`, `branch`) or `credential`, and the switch stays off; accepted, it runs one push of the current earned set and answers its outcome as `push` (redacted of the credential path and bytes; `not_run` while this deployment has no push). Off never pushes. An org admin who is not a box admin is 403 |
| PUT | `/api/platform/sync-storage/credential` | JWT (box admin; 400 hosted) | GRPH-1762: `{path}` — an absolute file path on this box, `""` for the box's own git credential, or `null` to clear. The answer says only whether a credential is set. A destination change that turns publishing off keeps it |

## Deployment settings (PRD-47 S15)

Settings with no project to be scoped by. Log export is one collector, one exporter and one
queue for the whole instance, so the config row has no `project_id` and none of these routes
takes one — a second project cannot get its own. Gated the way the other "This box" panels are:
a logged-in operator (JWT, never an API key), which is `/api/platform/update-check`'s gate and
the only one available for a fact with no project to check a membership against. Every route
403s on a hosted instance, where the operator configures the box and a tenant must not be able
to move its telemetry.

| Method | Path | Auth | Returns |
| --- | --- | --- | --- |
| GET | `/api/settings/log-export` | JWT | The whole panel in one response, so a config from one moment cannot sit beside counters from another: `config` (header values masked), `status`, a live `sample` record, the `protocols` this build can actually speak with the reason one cannot, and `event_type_options` measured from the ledger rather than typed. `status.state` is `exporting` / `paused` / `not_running` / `unknown` — on-but-nothing-draining is not off, and an unreadable config is not off either. `sent_24h`, `dropped_24h` and `queue_depth` are `null` when their read failed and `0` only when it measured nothing; `queue_depth` is always `null` while no exporter runs, because a zero beside a dead exporter reads as an empty queue |
| PATCH | `/api/settings/log-export` | JWT | Save. `422` on a protocol or compression this deployment does not define — the config is wrong, not the server. Cannot move the export cursors. Turning export on for the first time starts from the current high-water mark rather than back-filling the ledger, and says so in `notes.catch_up` |
| POST | `/api/settings/log-export/test-batch` | JWT | `Send test batch`. Always `200` with a result: a collector that cannot be reached is the ANSWER, not an error in this API. `ok` is true only when records were accepted, and then reports `records` and `latency_ms`. A portless endpoint is `error: "no_port"` with its own sentence rather than a generic connection failure; `grpc` is `unsupported` with the reason. Overrides let an unsaved endpoint be probed. Written as a `kind="test"` batch row, so it shows as `last_batch` but never counts toward `sent_24h` |
| GET | `/api/settings/log-export/sample` | JWT | The sample record under redaction choices the caller has NOT saved (`redact_summaries`, `redact_client_ips`, `mask_api_keys`). A separate call rather than a client-side replay of the rules, so the redaction logic has one owner and the panel cannot disagree with the exporter |
| GET | `/api/settings/registration` | JWT | Settings → This box → Registration (P109 "Failure modes"): the same summary as `/api/admin/registration` — `pending`, `sent`, `failed_count`, `last_error`, `last_error_attempts`, `next_attempt_at`, and `failed` rows the intake refused (a 4xx other than 429) with the reason. Read-only and network-free, so an offline intake cannot block the panel. Same operator gate as the rest of this table; 403 on hosted, where `/api/admin/registration` is the platform operator's view |

### The org's GitHub App (GRPH-2631, PRD-134)

One App for the whole box, created in the operator's own org through GitHub's manifest flow,
so a self-hosted box never holds a key someone else owns. Same operator gate as the table
above (JWT, never an API key; 403 on hosted), with one exception: the callback is a top-level
browser redirect from github.com and carries no bearer token — the single-use, expiring
`state` this box issued is its only authentication. The private key is write-only: stored
through `security.secrets.encrypt`, and no route returns it — only its fingerprint.

| Method | Path | Auth | Returns |
| --- | --- | --- | --- |
| GET | `/api/settings/github-app` | JWT | The whole panel: `state` (`not_connected` / `pending` / `connected`), the `permissions` the manifest asks for (exactly Contents read/write, Pull requests read/write, Checks read, Actions read, Metadata read), the App's id/slug/owner and its key's `key_fingerprint` (never the key), and each project's repository with its reach `state`. Reach is the last measured snapshot, not a live read — opening the page spends none of the App's allowance. `unknown` ("not checked yet" / GitHub could not be asked) is a different answer from `not_installed` (GitHub said no); a project with no repository is `no_repository`, another forge `not_github` |
| POST | `/api/settings/github-app/manifest` | JWT | `{org, name}` → the one-click URL on `github.com/organizations/{org}/settings/apps/new` and the manifest the browser form-POSTs there. No permissions field: the manifest asks for exactly `github_app.PERMISSIONS`, and a caller that could widen it would defeat the least-privilege point. No webhook. `422` without an org, a name, or `APP_BASE_URL` (GitHub would have nowhere to send the key back to). Records who started the flow, because the callback carries no token |
| GET | `/api/settings/github-app/callback` | public (single-use `state`) | Where GitHub redirects the operator's browser with `code` and `state`. Exchanges the code once for the App's id and private key, stores the key encrypted, and redirects to the panel (`?app=connected`, or `?app=refused&reason=…`). A wrong, empty, expired or replayed `state` connects nothing; a GitHub refusal or an answer with no id/key is a refusal with its reason, not a half-connection |
| POST | `/api/settings/github-app/key` | JWT | Rotation: `{private_key}` — a new key a person generated on GitHub, pasted whole. The App id does not move. `422` on a blob that is not an unencrypted PEM private key, or with no App connected. Returns the panel view with the new fingerprint |
| POST | `/api/settings/github-app/reach` | JWT | Ask GitHub, once per distinct repository, whether the App's installation reaches it (`GET /repos/{owner}/{repo}/installation` as the App's own JWT). Always `200` with the panel view: a failed ask is `unknown` with its reason, never `not_installed`. `409` only when no App is connected — there is nothing to ask as. A key the box can no longer decrypt sets `reach_problem` rather than reporting every repository unreachable |
| DELETE | `/api/settings/github-app` | JWT | Forget the App and its key on this box. The App keeps existing in the org — deleting it there is a person's act on GitHub. Returns the panel view, `not_connected` |

## Galaxy (hosted only, PRD-21 D3)

Repo-level dependencies inside one org. Every edge names the file that proves it — the
whole difference between this graph and a guess. Nothing is inferred from similarity.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/orgs/{id}/galaxy` | Nodes (projects), edges (typed + evidenced), and name collisions |
| GET | `/api/orgs/{id}/overview` | Every project in the org at once — item counts, open claims, graph size, last push (PRD-21 D2) |
| POST | `/api/orgs/{id}/enable-all-feedback` | Turn `feedback_default_on` for the org and enable intake+form on every project (PRD-43 D4) |

`overview` is the org's **only** cross-project read, and it is a new endpoint rather than a
relaxed one. `authz.require_readable` fails closed on a null project by design, so
"list everything" is unreachable and stays that way: this route resolves its scope from org
membership first and then reads project by project. A non-member gets **404**, not 403.

A project that has **never** synced appears in the response with `sync: "never"` and a zero
node count — omitting it would shrink the org and hide precisely the project that needs
attention. Its item counts are still real, because the cloud is authoritative for items
when a box is linked, so a never-synced project is not an empty one.

Edges arrive on the code-graph push (`POST /api/sync/code-graph`), which gained two
optional fields. The client sends **facts, not edges**: it cannot know what else exists in
the org, so the server resolves each declared name against `Project.provides`.

- `provides` — package names this project publishes.
- `manifests` — `[{"name": "@acme/core", "evidence": [{"file": …, "fact": …}]}]`.

Three rules the wire format encodes, each of which would be a permanent defect if wrong:

- **Omitted `manifests` ≠ empty.** Omitted means an older client did not look, and stales
  nothing. Present-but-empty means it looked and found none, and stales that project's
  edges. Collapsing them would make every old client silently delete a dependency graph.
- **Evidence is required** — 422 without it.
- **Unresolved names are dropped but counted**, and reported in the push response. A name
  two projects both claim resolves to neither and is surfaced as a collision.

Stale edges are marked, never deleted, and their evidence is never trimmed: a relationship
with no explanation is worse than a deleted one. Purging is an explicit operator action.
## Linked deployments (hosted only, PRD-21 D6)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/orgs/{id}/deployments` | The local boxes pushing into this tenant |

**Nothing here reaches into a box.** Every field is already cloud-held: a linked deployment
runs only the code-graph tools locally and forwards claims, leases and heartbeats, so
"which agents are running, on what" is a query rather than an embed. Relay and reverse
tunnel are *rejected, not deferred* — the box pushes, the cloud never reaches in.

**One key is one deployment.** The cloud stores no other deployment identity, so the sync
credential's name is the label everywhere, which makes naming it at mint time load-bearing.

`POST /api/sync/code-graph` gained an optional `base_url`: where the box says it can be
reached. It is **a hint, never a guarantee** — the same machine answers at different
addresses from different networks, and the cloud makes no attempt to verify it (a
cross-origin probe from the console would hang or be blocked). The UI renders it as text
and then links it, with a per-user override in `localStorage`.

Two distinctions the payload carries:

- **`never` is not `stale`.** A credential that has never pushed is a link somebody set up
  and did not finish; one that pushed a month ago is a box that stopped. Different actions.
- **A revoked credential stays listed**, marked. A retired deployment is history, not
  noise — and every retirement path keeps the row as of GRPH-788, `DELETE
  /api/api-keys/{id}` included. It sets `revoked` rather than dropping the row, which is
  what the fleet sweeps have always done.

## Teams (hosted only, PRD-21 D5)

A team is a named group in an org with **grants** — a project plus an access level — and a
grant is the unit of access administration.

| Method | Path | Purpose |
| --- | --- | --- |
| GET / POST | `/api/orgs/{id}/teams` | List or create teams |
| DELETE | `/api/teams/{id}` | Disband, recomputing what it granted |
| POST / DELETE | `/api/teams/{id}/members/{user_id}` | Add or remove a member |
| PUT / DELETE | `/api/teams/{id}/grants/{project_id}` | Set or revoke a grant |

**A grant materializes.** It writes real `Membership` rows rather than adding a resolution
step to `authz.can_read` / `can_write`. Those two are the hottest authorization path in the
application and every route depends on them, so resolving team closure at read time would
change the risk profile of the whole app for a feature that is administrative. Materialized,
the blast radius is `teams.recompute` and its tests, and every existing authz test keeps its
meaning.

Four rules follow, and each is a wrong answer avoided:

- **Authorization never reads `origin` — it reads `access`.** `origin` exists only so D8 can
  refuse a direct edit on a derived row, and so revocation knows what it may recompute.
- **Revocation recomputes** from the grants that remain, in the same transaction. It does not
  delete rows attributable to the revoked team: a second team still granting the project keeps
  the row, and bookkeeping that removed it would strip access someone legitimately has.
- **A direct membership always survives and wins.** Where direct and derived collide the grant
  materializes nothing — bulk administration does not overwrite a human's explicit decision.
- **Access resolves to the highest** across all sources, so nobody is less able because of the
  order two administrators happened to act in.

A derived membership refuses a direct edit through `PUT /api/projects/{id}/members/{user_id}`
(409, naming the team). That is the drift materializing costs, made visible rather than silent:
an edit there would be undone by the next recompute.

## Tracker links (hosted only, PRD-10 / GRPH-186)

A link between an external tracker (Linear first) and a Graphban project, scoped to the
org. When linked, the tracker is authoritative: Graphban mirrors read-heavy and writes
back only canonical status transitions, comments/links, and the triage-board assignee.

| Method | Path | Purpose |
| --- | --- | --- |
| GET / POST | `/api/orgs/{id}/tracker-links` | List or create tracker links |
| GET / PATCH / DELETE | `/api/orgs/{id}/tracker-links/{link_id}` | Read, update, or remove a link |

## Slice pull (PRD-10 / GRPH-190)

Spoke-initiated: the local instance authenticates to the hub and pulls only the
authenticated user's assigned tickets from the mirror. Tracker-owned bodies are
dropped under `metadata_only`. 404 when the project has no tracker link.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/slice/my` | JWT | The caller's assigned slice (`project_id` required) |
| GET | `/api/slice/count` | JWT | Count of that slice |

## Membership mutations (hosted only, PRD-21 D8)

Closes the governance gap in §3.5: before these, members arrived by accepting an invite
and stayed forever at the role it carried. Every one is an **authority action** and lands
in the event ledger.

| Method | Path | Purpose |
| --- | --- | --- |
| PATCH | `/api/orgs/{id}/members/{user_id}` | Change org role (`admin` / `member`) |
| DELETE | `/api/orgs/{id}/members/{user_id}` | Remove from the org, cascading project access |
| PUT | `/api/projects/{id}/members/{user_id}` | Set project access (`write` / `read` / `none`) |

Four refusals, each a rule rather than a precaution:

- **The owner cannot be demoted or removed**, and ownership is not grantable. An org that
  can lose its last owner is one nobody can administer.
- **Nobody edits themselves.** An admin who can grant themselves owner is not an admin.
- **Nobody grants a rank above their own.**
- **Project access needs an org seat first** — access inside an org you do not belong to
  would be a path with no roster entry, invisible on every screen that lists who is here.

`DELETE` returns `{removed_role, projects_revoked}` rather than a bare success, so the
caller can say what was lost. A removal that silently left project access behind is the
worst kind of quiet: gone from the roster, still able to reach the work. `none` is a
**stored** access level, not a deletion — an explicit "not this project" is a decision
somebody made, and should not read the same as never having been considered.

## Operator plane (hosted only)

Cross-tenant, and gated twice: `HOSTED_MODE` must be on **and** the caller must be in
`PLATFORM_ADMIN_EMAILS`. Every route 404s otherwise — not 403 — so the plane's existence
is never disclosed to a tenant. Returns **metadata only**: orgs, plans, usage, identity,
invites. No tenant content (items, memory, PRDs, requests, code graph) is reachable here,
which is what keeps the cross-tenant isolation guarantee honest.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/admin/me` | Operator probe; also reports `signup_mode` + `invite_expiry_days` |
| GET | `/api/admin/orgs` | Every tenant: owner, plan, usage vs limits, members |
| GET | `/api/admin/users` | Every account: identity, org memberships, `last_write_at` |
| GET | `/api/admin/invites` | Outstanding platform invites; `?history=true` for all ever issued |
| POST | `/api/admin/invites` | Issue a platform invite (new customer founds their own org) |
| DELETE | `/api/admin/invites/{id}` | Revoke a **pending** invite |
| GET | `/api/admin/activity` | Operator ledger — actions taken from this plane, newest first |
| GET | `/api/admin/forwarded-chain` | What the proxies in front actually sent: the `X-Forwarded-For` chain, which hop `client_ip` resolved to, and whether the app's scheme matches `X-Forwarded-Proto`. Reflects only the caller's own request |
| GET | `/api/admin/org-requests` | Pending additional-org requests |
| POST | `/api/admin/org-requests/{id}` | Approve or deny one |
| GET | `/api/admin/registration` | Account-registration outbox delivery (P109 "Failure modes"): `pending`, `sent`, `failed_count`, the newest `last_error` on a pending row with its `last_error_attempts`, the earliest `next_attempt_at`, and `failed` — rows the intake refused with a 4xx other than 429, by `event`, `date` and `reason` (never the account's email). Hosted sends through the same outbox and intake as self-host; this is the operator's view of it. Read-only; never touches the network |

Org plan assignment, Stripe Checkout, the customer portal, and the Stripe webhook are
not on this product — they live on the Graphban control plane (GBC-35). There is no
suspend, restore, or impersonate on the operator console either; those endpoints do not exist.

Two response fields carry a distinction the UI depends on:

- **`last_write_at: null`** means "no write on record", not "inactive". Reads are never
  evented, so a user who signs in daily and only reads is indistinguishable in the data
  from one who never returned. The console renders it as its own state.
- **`redeemed_org_name: ""`** on an accepted invite means the account it seeded exists but
  has not founded an org yet — a different fact from a pending invite.

## API keys

| Method | Path | Auth |
| --- | --- | --- |
| GET | `/api/api-keys` | JWT |
| POST | `/api/api-keys` | JWT (plaintext returned once). Optional `origin`: `web`, `gban_setup`, `gban_swamp_setup`, `fleet` or `quickstart` (anything else is 422); omitted stores NULL (unknown), and the key is returned with `origin` on every read |
| POST | `/api/api-keys/{id}/rotate` | JWT — body `{expires_in_days}`; mints an identical replacement (name, scopes, roles, tool_tiers, posture, project, origin) and revokes the old row in ONE transaction; plaintext returned once. 404 for another user's or a missing row; 409 for a revoked row, a `sync` row, a fleet-wave row, or a `gban_setup` / `gban_swamp_setup` row (rerun the command instead) |
| DELETE | `/api/api-keys/{id}` | JWT — **revokes**; the row stays, marked `revoked`, and authenticates no one |

## Reports (upstream feedback)

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/reports/upstream` | JWT | Whether upstream reporting is on + where reports go |
| POST | `/api/reports/upstream` | JWT | Forward a user-initiated Graphban issue report upstream |

## MCP

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/mcp` | MCP | JSON-RPC 2.0 — `initialize` / `tools/list` / `tools/call` |

See [MCP tools](mcp.md) for the tool catalog.

## Public (unauthenticated)

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/public/requests` | Submit feedback + return duplicates. Hosted: ingest token (`Authorization: Bearer gbfb_…`) or legacy share token; never a raw `project_id` |
| GET | `/api/public/duplicates` | Live duplicate check (`?q=&project_id=`) |
| GET | `/api/public/roadmap` | Read-only roadmap (for the share link) |
| GET | `/api/public/boards/issues` | Published bugs (allow-list payload; surface flag off → 404) |
| GET | `/api/public/boards/requests` | Published features/enhancements (same allow-list) |
| GET | `/api/public/t/{track_token}` | Submitter tracking page. Capability URL; unpublished still 200 for a real token |
| POST | `/api/public/requests/{request_id}/vote` | Anonymous upvote on a published row. Sets `gb_vote` cookie; unpublished → 404 |
| GET | `/api/public/slugs/validate` | Check a vanity slug without claiming it |
| POST | `/api/public/github/webhook` | Inbound GitHub issue → tracker item |
| POST | `/api/public/registrations` | Registration intake (GRPH-2108, P109), served on the Ascme Labs deployment every box posts to (`REGISTRATION_INTAKE_URL`). Body is exactly `{event, deployment_id, email, name, date, license_version}`; `event` is `registration`, `updates_opt_in` or `updates_opt_out`; `date` is `YYYY-MM-DD`. **202** `{accepted: true, duplicate}`, idempotent on (deployment_id, email, event, date): a retry is accepted and writes no second row. **422** `{detail: {field, code: "malformed", message}}` for an unknown, missing or bad field. **429** when the address or the `deployment_id` is over its rate; the box retries it |
| POST | `/api/public/attachments` | Upload a screenshot for a feedback submission. Returns its id and public url |
| GET | `/api/public/attachments/{id}` | Serve those bytes. The id is the capability |
| GET | `/api/public/widget-config` | What the embedded widget needs before it renders, including whether to show Turnstile |

## Public (operator, JWT)

These share the public router so the Feedback Kit and Settings can share one origin. They are **not** unauthenticated. Cross-org writes 404.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/public/ingest-token` | Mint/rotate the per-project ingest token (`gbfb_…`). Shown once |
| PUT | `/api/public/surface-flags` | Per-surface flags (intake/form/roadmap/issues/requests) + `capture_identity` |
| POST | `/api/public/requests/{request_id}/publish` | Put a request on the matching public board |
| POST | `/api/public/requests/{request_id}/unpublish` | Take it off; tracking URL still works |
| POST | `/api/public/requests/{request_id}/comments` | Operator comment. Default `visibility=private` |
| POST | `/api/public/t/{track_token}/comments` | Submitter reply, authenticated by the tracking token (404 without it). Always public; notifies no one |
| GET | `/api/requests/{request_id}/comments` | Operator thread: public and internal comments with `author`, `role` (`submitter`, `team` or `internal`) and `created_at`. A public operator reply emails the submitter once when a contact email was given; every comment writes a `request_comment` event |
| POST | `/api/public/slugs/org-host` | Claim `{org}.graphban.dev` (enterprise; org admin) |
| POST | `/api/public/slugs/project-path` | Claim the `{project_id}` path segment |
| GET | `/api/public/slugs/redirect` | Resolve upgrade 301: old host → new host |

All public endpoints share a per-IP sliding-window rate limit (20/60s).

## Host surfaces (hosted only, PRD-43)

Mounted at the root, not under `/api`. They answer when hosted mode is on and the `Host`
header is an org's subdomain. The path segment is the project's public path.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/{path_id}/feedback` | public | The public feedback form |
| GET | `/{path_id}/issues` | public | The public issues board |
| GET | `/{path_id}/requests` | public | The public requests board |
| GET | `/{path_id}/roadmap` | public | The public roadmap |
| GET | `/{path_id}/t/{track_token}` | public | The submitter's tracking page |

## Assistant

Threads are scoped to one item or PRD. A write the model proposes is staged and does not
run until someone applies it.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| POST | `/api/assistant/threads` | JWT | Open a thread. The provider defaults to the project's active chat provider |
| GET | `/api/assistant/threads` | JWT | List threads for a project, optionally one entity |
| GET | `/api/assistant/threads/{id}` | JWT | One thread, including its messages |
| POST | `/api/assistant/threads/{id}/model` | JWT | Pin the provider and model for this thread |
| POST | `/api/assistant/threads/{id}/message` | JWT (SSE) | Send a message. Streams deltas, tool calls, and any proposed write |
| GET | `/api/assistant/providers` | JWT | The model picker's catalog for this project |
| POST | `/api/assistant/actions/{id}/apply` | JWT (write) | Execute one staged write and record the prior value |
| POST | `/api/assistant/actions/{id}/reject` | JWT (write) | Discard a staged write. Nothing was mutated |

## Organizations (hosted only)

Every route on this router 404s when hosted mode is off. Founding a second org needs a
plan entitlement or an approved one-time request.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/orgs` | JWT | Orgs the caller sits in, each with their role |
| POST | `/api/orgs` | JWT | Found an org. The first is free. Another spends an entitlement or an approved request |
| POST | `/api/orgs/requests` | JWT | Ask an operator for permission to found another org |
| GET | `/api/orgs/requests/mine` | JWT | The caller's latest additional-org request |
| GET | `/api/orgs/{id}/members` | JWT (member) | Seats, with project access and last write |
| GET | `/api/orgs/{id}/invites` | JWT (org admin) | Pending invites |
| POST | `/api/orgs/{id}/invites` | JWT (org admin) | Invite an email into this org |
| DELETE | `/api/orgs/{id}/invites/{invite_id}` | JWT (org admin) | Revoke a pending invite |
| GET | `/api/invites/{token}/preview` | none | What a token invites, for the accept page before login. Used, expired, and unknown tokens 404 the same way |
| POST | `/api/invites/accept` | JWT | Spend the token and take the seat. Body `{token, handle?}`. If the invitee's account handle is taken or held in the inviting org (only that org is read), `409` `handle_taken` with `{org_id, org_name, suggested}`; retry with a free `handle` to set the org-only `OrgMembership.handle`. A clash never blocks the join itself |
| PATCH | `/api/orgs/{org_id}/me/handle` | JWT (org member) | Change your own org-only handle `{handle}`. Same rules and `409` `handle_taken` as accepting; the old handle is held in that org for 30 days (cloud). `404` for an org you are not in. `GET /api/orgs` returns `handle` where it differs from the account handle |
| GET | `/api/me/invites` | JWT | Your pending, unexpired invitations (addressed to your account email): `[{id, token, org_id, org_name, role, invited_by, created_at, expires_at}]`. Accepted, revoked, declined and expired invites are not listed. Accept with `POST /api/invites/accept` and the `token` |
| POST | `/api/me/invites/{invite_id}/decline` | JWT (invitee) | Decline an invitation addressed to you → `204`. A declined invite can no longer be accepted. `404` for an invite that is not yours or not pending |
| DELETE | `/api/orgs/{org_id}/me` | JWT (org member) | Leave the org. The only owner is refused `409` (`rule_id` `org.only_owner_cannot_leave`) with a reason the UI shows inline; `404` for an org you are not in |

## Linear

The tracker stays authoritative. This surface reads issues, takes webhooks, and writes back
status, comments, and assignee. Tokens are stored encrypted and are never returned.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/linear/status` | JWT | Whether this org is linked. Never the token |
| GET | `/api/linear/oauth` | JWT | The Linear authorization URL and the CSRF `state` |
| GET | `/api/linear/callback` | none | Linear's redirect. Exchanges `code` and stores the integration |
| DELETE | `/api/linear/link` | JWT | Unlink. Mirrored rows stay |
| GET | `/api/linear/issues` | JWT | Issues from the linked workspace. Requires a team |
| POST | `/api/linear/issues/{id}/status` | JWT | Write a status back |
| POST | `/api/linear/issues/{id}/comment` | JWT | Add a comment |
| POST | `/api/linear/issues/{id}/assignee` | JWT | Set or clear the assignee |
| POST | `/api/linear/webhook` | HMAC | Linear's webhook. A bad signature is rejected |

## Code-graph sync

Ingest and purge of the cloud copy authenticate with a **sync-scoped API key**, and the
project is taken from that key. Linking is the box admin on the Cloud link routes above.
Pushing and the portable bundle are a JWT on this box.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/sync/status` | JWT | Link state, never the credential, plus per-project sync state. The deployment link (GRPH-1517): `org`, `linked_email`, `signed_in`, `sign_in_pending`, `legacy` (true while a migrated key link has not signed in) and `state` — `ok`, `refused` (the latest push was refused for the credential: `seat_removed`, `token_revoked`, `key_refused`), `unknown` (the latest push got no answer), or null when the box holds no credential. Each project carries `mapped`, `cloud_project_id`, `last_push_at`, `last_push_result` (`ok \| refused \| unknown`, null = never pushed) and `last_push_reason`. `can_link` (the viewer is a box admin, linked or not — the check `link/start` enforces) and `console_url_env` (the `SYNC_CLOUD_URL` baked into the box, `""` when unset, whether or not a key is set). Never the token or the key |
| POST | `/api/sync/push` | JWT (write) | Push this project's code graph to the linked cloud. Also pulls and applies the org's rule decisions (GRPH-1297) and returns that outcome as `rules` — a failed pull never fails the push. 409 when this box is not linked. **GRPH-1518:** with no `project_id` (box admin) it pushes every mapped project and returns `{projects: [...]}`, one result each: `done {nodes, edges, at}`, `refused {reason}` (the console's reason for any definite 4xx — 401/403/404, 400, 413 —, e.g. `no_project_access`) or `unknown {reason}` (network error, timeout, 408/425/429 rate limit or retry, 5xx), stored on the mapping. One project's refusal never stops the others; a 401 `seat_removed` or `token_revoked` refuses the whole link and every mapped project. A legacy link (migrated key) pushes with its key, and any 401 on the key refuses the link as `key_refused` (the console's reason in `console_reason`) |
| POST | `/api/sync/purge` | JWT (write) | Delete this project's graph from the linked cloud and reset the local manifest. 409 when not linked |
| POST | `/api/mcp` `describe_code` | MCP (write) | **GRPH-1819:** a node with an ABSENT `summary`/`name` key keeps the stored value (and is not re-embedded unless the embed input changed); an explicit `""` clears it; a new node with none starts empty. `stale: [path, …]` marks those nodes stale (never deletes), independent of `prune`, so a batch can retire gone paths without `prune`; they are echoed in `stale_paths`/`marked_stale` |
| POST | `/api/sync/code-graph` | MCP (sync scope) | Ingest nodes and edges. The cloud re-embeds. `remove` marks paths stale; `prune` marks everything absent from this batch |
| DELETE | `/api/sync/code-graph` | MCP (sync scope) | Delete every node and edge in the key's project |
| GET | `/api/sync/export` | JWT | A portable bundle of summaries and structure, without vectors |
| POST | `/api/sync/import` | JWT (write) | Import a bundle. This instance re-embeds on arrival |
| GET | `/api/documents/{doc_id}/bytes` | JWT (read) | The stored bytes of a document blob by id; 409 `blob_pending` while the backend write is pending, 404 with no row |

**Team-triage people and decisions (GRPH-1722), outbound.** Every sync, before it pulls the
team-triage decisions, the box sends the console `POST /api/sync/assignable-people` once per named
project, as `?project=<name>` with the body exactly `{"people": [{id, name}]}`: the users with
write access to that project (`id` is the user id, `name` the display name). It never sends an
email, and the console refuses any other field with `422`. A project nobody can be assigned on
sends `people: []`. The console reads that as a list with nobody on it, which is not the same as
never sent. The console's `assign` decision then serves `assignee: {id, name}`. The box sets the
item's assignee to that user's handle on the project, or reports `refused` `not_assignable` and
leaves the item unchanged. Its `duplicate` decision serves `duplicate_of: {item_id}`. The box
links the target as a duplicate of that item, or reports `refused` with `not_found` (an item this
box does not hold) or `wrong_project`. A `404` on the first project means the console does not
serve the route, and nothing is reported. A failed push never fails the sync.

## Spec reader (GRPH-1319 / GRPH-P66)

The reader's surface over the preamble, set constraints and design sets, which were MCP-only
before. Reads are assembled in `services/specs.py`; writes go to `services/design_sets.py`. A
document body comes with `body_state`: `stored` (the text, hash-checked, possibly empty),
`pending`, `unreadable`, or `absent`. `body` is null unless it is `stored`.

`GET /api/specs/library` is the Specs library (GRPH-1318): one read for the page. The text
filter on that page narrows the loaded list by id and title. It is not this endpoint and it
is not `search_docs`.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| GET | `/api/specs/library` | JWT (read) | With `project_id`: PRD id, title, version, status, `content_hash`, `baseline_hash` (null = no baseline), `sync_state`, and — only when `sync_state` is `conflict` — ledger hash, file hash, file name, byte length, and path. The preamble or null (not a 404). Set-constraints and screen-prompt rows. `conflict_ids` lists sync conflicts only: a failed export or a read failure does not count. No document bodies |
| GET | `/api/specs/prds/{prd_id}` | JWT (read) | With `project_id`: the PRD's live `content_hash`, `baseline_hash` (null = no baseline) and its design set, if it has one |
| GET | `/api/specs/preamble` | JWT (read) | The governing preamble, its versions, and the design sets that pin an older version. 404 when the project has none |
| PUT | `/api/specs/preamble` | JWT (write) | `put_preamble` as the signed-in person: a new version, which stales the sets that pinned the old one (`stale_reason` preamble) |
| GET | `/api/specs/design-sets/{set_id}` | JWT (read) | Set constraints body and acceptance, plus each screen's prompt state (`none` / `compiled` / `accepted` / `stale`) and why a compile is refused |
| POST | `/api/specs/design-sets/{set_id}/accept-constraints` | JWT (write) | Accept the stored constraints hash as the person in this session. A later constraints put clears it |
| POST | `/api/specs/design-sets/{set_id}/compile` | JWT (write) | `compile_prompts` for one `screen` (or all). 422 while the constraints are not accepted or a tier is unconfirmed |
