# Configuration

Configuration is via environment variables. In Docker, set them in `.env` (copy from
`.env.example`); locally, export them before running the API. The backend reads them through
`backend/app/config.py` (pydantic-settings).

This file is the environment variables only. Screens and per-box choices are in [settings.md](settings.md), rules are in [rules.md](rules.md), and putting the box on a network is in [deploy.md](deploy.md) and [native-install.md](native-install.md).

## Database

| Var | Default | Notes |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+psycopg://agentledger:agentledger@localhost:5432/agentledger` | Use `sqlite:///./dev.db` for zero-infra dev. Postgres runs Alembic migrations; SQLite uses `create_all`. |

## Auth

| Var | Default | Notes |
| --- | --- | --- |
| `JWT_SECRET` | dev placeholder | **Set a long random value** (≥ 32 bytes): `openssl rand -hex 32`. A value this repository publishes (the placeholder and every example) is refused at start unless `BIND_ADDRESS` is a loopback address. SQLite installs skip the check |
| `BIND_ADDRESS` | *(empty)* | The address compose publishes the ports on, passed to the API because a container cannot see how its ports are published. Empty publishes on every address and counts as reachable. `127.0.0.1` or `::1` (an address: compose cannot publish on `localhost`) counts as reachable only from this machine: a published `JWT_SECRET` then starts with a warning. It is your statement: a proxy on this machine can still expose a loopback server. An update never changes it |
| `ACCESS_TOKEN_MINUTES` | `30` | Access token lifetime |
| `REFRESH_TOKEN_DAYS` | `14` | Refresh token lifetime |
| `AGENT_KEY_IDLE_HOURS` | `24` | How long a session-owned agent key may go unused before it is revoked: `12` or `24`, nothing else. `gban` and `gbfleet` renew an idled-out key from the machine's session. Person- and org-owned keys idle out after 30 days, with an alert to the owner 7 days before (GRPH-P137) |
| `BROWSER_SESSION_MAX_DAYS` | `90` | Days a browser sign-in lasts from the day it started, however active it is; a refresh does not move the date. `1` to `365`: any other value, or text, stops the server from starting and names the setting. Checked at refresh, so an access token already issued works up to `ACCESS_TOKEN_MINUTES` more. `gban` sign-ins are not on it. A browser sign-in from before sessions existed has no start date and ends at its next refresh (GRPH-P167). The keys a browser sign-in owns end with it, including a `gban setup` key minted over that sign-in; keys owned by a person or by a `gban` sign-in do not. The Sessions list in Settings warns in the last 14 days. `gban setup` keeps a key that still works, so to replace one before the date, sign out that session first, sign in again and run `gban setup` |
| `JWT_ALGORITHM` | `HS256` | Signing algorithm. Changing it invalidates every issued token |
| `REQUIRE_STRONG_SECRET` | `false` | **Refuses to boot** on a weak or default `JWT_SECRET` rather than warning. Set it on anything exposed |
| `MIN_PASSWORD_LENGTH` | `8` | Minimum on signup and password change |
| `BCRYPT_ROUNDS` | `12` | bcrypt work factor for new password hashes, 4–31. Leave it at 12; a stored hash keeps its own cost, so this only affects hashes written after a change. The test suite runs at 4 |
| `SIGNUP_MODE` | `open` | `open`, `invite_only` or `closed`. **`open` means anyone who can reach the instance can create an account**. On a box exposed to a network you do not control, close it once your accounts exist. **Self-hosted: use `closed`.** Invites are hosted-only, so `invite_only` also admits nobody there; to let the next person in, set `open`, restart, have them sign up, then set `closed` and restart again. **Hosted (`HOSTED_MODE=true`): use `invite_only`**, and invite the next person to the organization. `closed` admits nobody, invite or not. Whenever it is not `open` the sign-in page offers no "Create an account" and says why |
| `ALLOW_PLACEHOLDER_EMAILS` | `false` | When `false`, a **new** account email — sign-up, an org or platform invite, registering with an invite — is refused (422, naming the domain) if its domain is reserved and cannot receive mail: `example.com`, `example.net`, `example.org` or a subdomain of one, or a `.example`, `.test`, `.invalid` or `.localhost` TLD (RFC 2606 / RFC 6761). No DNS lookup and no disposable-provider list. Login is never checked, so an existing account on such a domain still signs in, and server-provisioned accounts (`graphban init` / `start.sh`'s `operator@example.com`, the seed) are not checked. Set `true` for local demos; the test suite sets it |
| `PLATFORM_ADMIN_EMAILS` | *(empty)* | Comma-separated. Who reaches the operator plane. Empty means nobody, which is the safe default and not an oversight |
| `ORG_REQUEST_TO` | *(empty)* | Comma-separated. Where a self-host user's "Request an org" is emailed (GRPH-1364). Empty falls back to `PLATFORM_ADMIN_EMAILS`; with neither set the request is refused (503) and no date is stored |
| `SECRET_ENCRYPTION_KEY` | *(empty)* | At-rest encryption for stored provider keys. **Empty means BYOK credentials are stored unencrypted**; set it before anyone saves one |
| `GITHUB_WEBHOOK_SECRET` | *(empty)* | Verifies webhook signatures. Empty means an unsigned payload is accepted, so set it wherever the webhook is reachable |
| `GITHUB_TOKEN` | *(empty)* | Optional token for Settings → Updates (GRPH-1663), the rule-pack releases feed (GRPH-1666), and the CI pull loop (GRPH-1822); `GRAPHBAN_GITHUB_TOKEN` is read too. Unauthenticated, the update check and the rule-pack feed share GitHub's 60 REST calls/hour with everything else on the box's public IP; a token (no scopes needed for public releases) raises that to 5000. The pull loop does not fall through to that unauthenticated budget: with no token it writes nothing and the done refusal names the missing token. A private repository needs a token that can read its CI status: a fine-grained token with **Actions: Read** on the repository, plus the Metadata permission every fine-grained token carries. GitHub offers no Checks permission on a fine-grained token, so the `check-runs` route answers one 403 `Resource not accessible by personal access token` whatever was granted, and the loop falls back to `actions/runs?head_sha=` plus each run's `/jobs`, which Actions: Read does cover. A classic PAT with the `repo` scope is the only token that reads check-runs, and is not recommended: it grants every repository permission at once. Sent as `Authorization: Bearer` to `api.github.com` only — never to a release-asset or rule-pack download. A rate-limited 403/429 from either is reported with GitHub's reset time; one hit by the feed also starts the update check's backoff, since both spend the same budget. Compose forwards it. Empty is the unauthenticated default. A pull request or head GitHub refuses (403, 404, 410 or 451, never a rate limit) is asked about again after an hour, then 2, 4, 8, 16 hours and at most a day (GRPH-3144). Those waits are stored in the database (`ci_pull_notes` rows keyed `refusal:…`, holding the end time, the length, the sentence and digests of what was known — never a token), so a restart, another API worker or a new leader keeps them (GRPH-3383); new evidence on the task or a changed token or installation still ends one at once |
| `RULE_PACK_FEED_URL` | `https://api.github.com/repos/asc-me/graphban-rules-releases/releases` | The GitHub-releases-shaped JSON feed `GET /api/rules/pack/available` reads newer rule packs from (releases tagged `pack-v<version>`). Point it at a mirror to self-host; a failing feed reports `unknown`, never `current` |
| `TRUSTED_HOPS` | `0` (compose sets `1`) | How many proxies stand between the app and the internet, for per-IP rate limiting (GRPH-553). The app reads that many hops from the **right** of `X-Forwarded-For` — only ever a value a proxy actually observed, never the client-supplied prefix nginx appends to. **1** for the compose stack (client → nginx → app); **2** behind an edge that already sets the header (client → edge → nginx → app). `0` disables it and every caller shares one bucket. Fails **closed**: a header shorter than the chain, one whose hop is not an address, or a request whose socket peer is not on the deployment's own network all fall back to the socket peer and log why — the last of those is what stops a caller that reaches the app port directly from choosing its own bucket (GRPH-478) |
| `TRUSTED_PROXY` | `false` | **Deprecated — use `TRUSTED_HOPS`.** Reads the *first* `X-Forwarded-For` hop, which is whatever the client sent when the proxy appends rather than overwrites — and the bundled nginx appends (GRPH-439). Still honoured so an existing deployment's config does not silently change meaning, but it now logs that the bucket key is spoofable. `TRUSTED_HOPS` wins when both are set |
| `FORWARDED_ALLOW_IPS` | *(uvicorn)* | `127.0.0.1` | Which peer's `X-Forwarded-Proto`/`Host` uvicorn believes. **Not a `Settings` field** — uvicorn reads it from the environment itself. The default is loopback, which is wrong whenever the proxy is a separate service or container: the header is then discarded and generated URLs come out `http` (GRPH-477). Set the private range the proxy reaches the API on; `*` trusts every caller and is safe only while nothing can reach the API directly — check that first, and see [deploy-railway.md](deploy-railway.md). |
| `PR_COOLDOWN_SECONDS` | `600` | How long after a PR is linked an item must wait before it can move to `done`, so CI has time to run (GRPH-567). An item with **no** linked PR is never delayed, but on a deployment with CI (non-zero) an item whose work is on a branch or commit is refused `done` until a PR is linked (GRPH-1633). `0` disables both, which is right where there is no CI — a delay protecting nothing is friction. The default is this repository's own pipeline: its two backend jobs take 4m34s and 8m20s, so lower it if yours is faster |
| `REQUIRED_PREDICATES` | *(empty)* | Comma-separated predicate names an attestation must carry, **passing**, before an item may reach `done` — e.g. `conformance,adversarial` (GRPH-569). Empty means any sound attestation completes, which is what an install with only the CI adapter needs, so turn this on only once an adapter actually emits the name. Names are unioned across adapters, so CI can answer one and a reviewer another. A required name that nothing attested refuses completion as *never checked*, which is reported differently from a check that ran and **failed** . **Per project**, the `merge.done_predicates` rule (see [rules.md](rules.md)) can add predicates on top of this list: the environment setting is a floor that is read live, and a project can only add to it, never drop from it |
| `MCP_DEFAULT_TOOL_TIERS` | *(empty)* | Tool tiers granted to **every** key on top of its own, comma-separated from `prd,codegraph,fleet,misc` (GRPH-571). Empty is the default and correct: a key is shipped the *core* manifest and opts into the rest at mint. This exists as the undo — a key minted before migration 0093 has no tiers, so its manifest shrinks the moment you deploy, and setting this to all four restores exactly the old manifest deployment-wide while you work out which keys need what. Nothing is ever **forbidden** by a tier: a tool left out of the manifest still runs when called, so the symptom of getting this wrong is an agent not knowing a tool exists, not an error. Additive only — it can never remove a tier a key was minted with |
| `LOGIN_RATE_PER_MIN` | `10` | Per-IP and per-email login attempts |
| `ORG_RATE_PER_MIN` | `300` | Per-org API calls |
| `INVITE_EXPIRY_DAYS` | `14` | How long an unaccepted invite stays usable |

Step ① of the quick start reads `JWT_SECRET`, `SIGNUP_MODE`, `SECRET_ENCRYPTION_KEY` and `APP_BASE_URL` through `GET /api/setup/instance` (booleans only, instance admins only) and shows a copyable env line for each that looks unsafe. These are warnings; nothing is blocked.

## Email (SMTP)

Invites and password flows go nowhere without these. An unset `SMTP_HOST` does not fail —
mail is simply not sent, so an invite can be "issued" and never arrive.

| Var | Default | Notes |
| --- | --- | --- |
| `SMTP_HOST` | *(empty)* | Empty disables sending entirely |
| `SMTP_PORT` | `587` | Port of the SMTP server named by `SMTP_HOST`. Unused while `SMTP_HOST` is empty |
| `SMTP_USER` | *(empty)* | Login name for the SMTP server. Empty means no login is attempted (an open relay or local MTA); when set, `SMTP_PASSWORD` is sent with it |
| `SMTP_PASSWORD` | *(empty)* | |
| `SMTP_FROM` | `Graphban <no-reply@graphban.dev>` | Envelope sender |
| `SMTP_STARTTLS` | `true` | |
| `APP_BASE_URL` | `http://localhost:5173` | The base of links in outbound mail. Wrong here means invites point at localhost |

## Browser notifications (Web Push)

Response Needed alerts can also reach a person as a browser push (GRPH-1528, P75 D4): standard
Web Push signed with VAPID keys, no third-party push service. It needs no setup: the server
generates a key pair on its first start, keeps it in the database and reuses it on every start
and upgrade (GRPH-1582). Set the variables below only to supply your own keys; with both keys set
the stored pair is ignored. Changing the pair invalidates existing browser subscriptions. The
in-app alert works whether or not push does.

| Var | Default | Notes |
| --- | --- | --- |
| `VAPID_PUBLIC_KEY` | *(generated)* | Optional: your own application server key (base64url) |
| `VAPID_PRIVATE_KEY` | *(generated)* | Optional: the matching private key, a PEM path or the base64url key |
| `VAPID_SUBJECT` | `mailto:` the first account's email | Optional: the `sub` claim, a `mailto:` or `https:` contact the push service can reach |

## Deployment mode and operations

| Var | Default | Notes |
| --- | --- | --- |
| `HOSTED_MODE` | `false` | Multi-tenant posture: org gates on, first-run bootstrap refused, share links accept only the token |
| *(plan grant)* | *(none)* | GRPH-1343. Not a setting: a self-hosted box reads its capacity plan (`require_capacity_routing`) from a signed plan grant installed with `POST /api/platform/plan-grant`, never from `org.plan`. Verified against `TRUSTED_PLAN_GRANT_KEYS` in `services/plan_grant.py` (compiled into the release; empty until the control plane's key exists, so every grant is refused) at startup and on install only. The grant's `org_id` must be the cloud org the box is linked to (or the box's only org). Hosted keeps reading `org.plan`. Each worker holds its own verdict: a grant installed on one reaches the others at their next start |
| `FLEET_SPEND_CAP` | *(unset)* | GRPH-2400 (P122 "Spend"). This deployment's ceiling on what any one fleet drain spends, in tokens over a rolling 24 hours: the unit of `gbfleet --cap` and of an entitlement's `token_budget`. A drain's shared cap is the lowest of this, the org's limit (the sum of its entitlements' stated `token_budget`) and the drain's own `spend_cap`; the drain record's `spend.cap_from` names which one bound. Unset means the deployment states no limit, not zero: the other limits still apply. `0` is a limit, and stops every drain from minting. A negative value is read as unset. Compose does not forward it: set it in the `api` service's environment. See [`fleet.md`](fleet.md) |
| `LOG_LEVEL` | `INFO` | Python logging level for the API (`DEBUG`, `INFO`, `WARNING`, `ERROR`). An unrecognised value falls back to `INFO` |
| `LOG_JSON` | `false` | Structured logs. On for anything with log search |
| `REDIS_URL` | *(empty)* | Empty keeps rate-limit state in process, which is per-worker rather than per-deployment |
| `SYNC_DIR` | `/data/sync` | Directory the file sync writes to (blobs go under `blobs/` in it) unless a sync target configured in the app names its own folder. Default `/data/sync`; it must exist and be writable by the API, so mount a volume there |
| `SPEC_STORE` | `local` | GRPH-3016. Which storage adapter holds documents, read once at start. `local` keeps today's folders under `SYNC_DIR` (and the blob directory set in the app). `s3` uses any S3-compatible store (AWS S3, MinIO, Cloudflare R2, Ceph) configured by the `S3_*` settings below; document blobs are stored at `<S3_PREFIX>/blobs/<sha256>`. Any other value stops start-up with an error naming it. Switching does not copy bytes already stored. |
| `S3_ENDPOINT` | _(empty)_ | GRPH-3016. Base URL of the S3-compatible store, e.g. `https://s3.us-east-1.amazonaws.com` or `http://minio:9000`. Requests are path-style (`<endpoint>/<bucket>/<key>`). Required when `SPEC_STORE=s3`. |
| `S3_BUCKET` | _(empty)_ | GRPH-3016. Bucket documents are kept in. Required when `SPEC_STORE=s3`. |
| `S3_PREFIX` | _(empty)_ | GRPH-3016. Key prefix inside the bucket, so several boxes can share one bucket. |
| `S3_REGION` | `us-east-1` | GRPH-3016. Region used to sign requests (SigV4). Most non-AWS stores accept `us-east-1`. |
| `S3_ACCESS_KEY_ID` | _(empty)_ | GRPH-3016. Access key for the store; `AWS_ACCESS_KEY_ID` is read when this is unset. |
| `S3_SECRET_ACCESS_KEY` | _(empty)_ | GRPH-3016. Secret key for the store; `AWS_SECRET_ACCESS_KEY` is read when this is unset. |
| `SYNC_CLOUD_URL`, `SYNC_API_KEY` | *(empty)* | Local → console code-graph push. Point the URL at the Graphban console. Until `cloud.graphban.dev` is that console, use `https://graphban-console-console-production-ascme-labs.unkey.app` |
| `WORK_SUMMARY_PUSH` | `true` | GRPH-P121. The one switch for the weekly work summary a linked box sends to the console (`POST /api/sync/work-summary`): weekly sums of attempts, tokens, time and items per mapped project, no ids, titles or names. It is sent on each sync only after the console's box-push receipt lists `work_summary`. `false` sends nothing. |
| `UPSTREAM_FEEDBACK_URL` | `https://feedback.asc-me.dev/api/public/requests` | Where `report_graphban_issue` and the in-app report dialog send. Blank (or only spaces) sends nothing and makes no network call. A report carries `component` (`grph`, `gbc` or `gbr`), `type`, `title`, `detail`, `app_version` and `reporter` (`in-app` or `agent`) — never this box's project ids, org ids or deployment id. The cloud console (`https://console.graphban.dev/api/public/requests`) needs no token; it becomes the default only once it accepts a component (GRPH-P87) |
| `UPSTREAM_FEEDBACK_PROJECT` | `agentledger` | |
| `UPSTREAM_FEEDBACK_TOKEN` | *(empty)* | Share token of the receiving project. Required by a hosted intake (the default URL): unset, reports are refused as `upstream_feedback_unconfigured` and `/health` names it under `upstream_feedback.missing` |
| `UPSTREAM_FEEDBACK_TOKEN_REQUIRED` | *(inferred)* | `true`/`false` overrides whether the intake needs a token; unset, only the default hosted host does |
| `REGISTRATION_INTAKE_URL` | `https://feedback.asc-me.dev/api/public/registrations` | GRPH-2108 (P109 D4/D6). Where this box posts each new account's registration (name, email, date, deployment id, license version) and product-updates choice. **There is no setting that turns registration off** (owner decision): an unreachable intake keeps rows pending, never drops them. The box holds this URL only — never a Google or Resend credential |

## Linear integration (PRD-P10)

OAuth app credentials for the Linear authorization code flow. The per-org access token is
stored encrypted at rest (same Fernet path as provider BYOK keys). Leave blank and the
integration surface is unreachable.

| Var | Default | Notes |
| --- | --- | --- |
| `LINEAR_CLIENT_ID` | *(empty)* | Linear OAuth app client id. Register at linear.app/settings/api |
| `LINEAR_CLIENT_SECRET` | *(empty)* | Linear OAuth app client secret |
| `LINEAR_REDIRECT_URI` | *(empty)* | OAuth callback URL. Defaults to `{APP_BASE_URL}/api/linear/callback`. Override when the API is served on a different origin from the SPA |

## Governance and data boundary (PRD-10)

Two independent boundaries govern how tracker data is handled:

**Inference (BYOK):** the customer configures their own inference endpoint via `EMBED_PROVIDER` and `CHAT_PROVIDER` (see AI providers below). Ticket content reaches only the customer's configured endpoint. A strict local-only-inference posture (`stub` or `ollama` for both) is available. No Graphban-shared model.

**At-rest storage:** controlled per tracker link via the `storage_tier` field. Default is `bodies_in_hub` — the hub stores mirrored ticket bodies (titles, descriptions, comments) so cloud-side features (triage board, server-side agent reasoning, collision clustering) are full-featured. Set `metadata_only` for regulated buyers: the hub stores only IDs/state/assignee/labels/timestamps and keeps bodies on the local spoke. Under `metadata_only`, hub-side collision clustering is **unavailable** (a third answer, not labels-as-cluster).

## AI providers

| Var | Default | Notes |
| --- | --- | --- |
| `CHAT_PROVIDER` | `stub` | `stub \| ollama \| anthropic` — switchable live in Settings |
| `EMBED_PROVIDER` | `stub` | `stub \| ollama \| openai` — deploy-time (must match `EMBED_DIM`) |
| `EMBED_DIM` | `384` | Vector dimension: stub 384, nomic-embed-text 768, OpenAI 1536 |
| `OLLAMA_BASE_URL` | `http://localhost:11434` (Docker: `host.docker.internal`) | |
| `OLLAMA_CHAT_MODEL` | `llama3.1:8b` | |
| `OLLAMA_EMBED_MODEL` | `nomic-embed-text` | |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible endpoint |
| `OPENAI_API_KEY` | — | For OpenAI-compatible embeddings |
| `OPENAI_EMBED_MODEL` | `text-embedding-3-small` | |
| `ANTHROPIC_API_KEY` | — | Read by the `anthropic` SDK |
| `ANTHROPIC_MODEL` | `claude-opus-4-8` | |
| `OLLAMA_AUTH_KEY` | *(empty)* | Bearer token, for an Ollama behind a reverse proxy |
| `OLLAMA_KEEP_ALIVE` | *(empty — Ollama's own 5m)* | How long Ollama holds the model resident: `30m`, `1h`, `-1` to pin. Measured cost of a reload: 9.7s for a 24B model, and on a single-slot host nobody else can use those seconds either |
| `LLM_TIMEOUT_SECONDS` | `90` | Per model call, from the request to the last token. A streamed answer is cut at this limit whether the model is still sending or has gone quiet, for Ollama as well as OpenAI-compatible providers; before GRPH-3791 an Ollama stream that kept sending had no limit. A local coding model can exceed this, so raise it for one. A call that times out is asked once more, so one request can wait twice this long before it fails. On the packaged server the web proxy waits 30 seconds longer than that (210 seconds at the default, 390 at `180`, never under 120), so a call that hits the limit returns Graphban's own message, not a 504 |
| `EMBED_MAX_RETRIES` | `2` | Retries before an embedding write gives up |
| `EMBED_MAX_CHARS` | `5000` | The longest text sent to the embedder, in characters; longer inputs are cut to their head. bge-m3 behind Ollama refuses anything over its 2048-token batch with a 500, and a decomposed item carries ~9k characters of PRD framing — one such item took the fleet planner down (2026-09-23). ~3.4 chars per token on English prose |
| `REQUIRE_REAL_EMBEDDINGS` | `false` | **Refuses to write a stub vector.** Without it a misconfigured provider silently fills the index with vectors that match nothing |

See [AI providers](ai-providers.md) for the details (and why embeddings are deploy-time).

## App behavior

| Var | Default | Notes |
| --- | --- | --- |
| `PLAN_GRANT_CHECK_SECONDS` | `300` | GRPH-1344. How often a **linked** box (`SYNC_CLOUD_URL` + `SYNC_API_KEY`, or a web link) checks its plan grant. It calls `POST /api/sync/plan-grant` on the control plane with the same link credential (no second credential) and installs the result through the same path as a pasted grant: at startup, then only when under half the installed grant's lifetime remains (at least hourly while no valid grant is installed). A 401, an unreachable control plane or a refused document leaves the installed grant in force until its own `expires_at`; the outcome shows as `last_fetch: {at, ok, reason}` on `GET /api/platform/plan-grant`. An unlinked box makes no call and reads `not attached`. `0` disables the timer and the startup fetch. |
| `SYNC_FLUSH_SECONDS` | `5` | GRPH-1735. How often the leader drains the project-sync outbox to the linked console. `0` disables the loop — what the test suite runs at. The drain itself waits out `Retry-After` and its own backoff; this interval is only how often it wakes. |
| `SYNC_FLUSH_BYTES_PER_MIN` | `262144` | GRPH-1735, P89 D11. Compressed bytes the box may send per minute (256 KB). Token-bucket accounting counts the gzip body, not the JSON. A batch that does not fit waits for the window. An entity whose body alone is larger than this (or than the 1 MiB batch cap) parks as `too_large` instead of blocking the queue; it is offered again after the 4 h backstop or **Retry now**, e.g. once this is raised. |
| `SYNC_FLUSH_REQUESTS_PER_MIN` | `30` | GRPH-1735, P89 D11. Entity pushes the box may send per minute. Contract reads are not counted against this. |
| `CREDENTIAL_RETRY_SECONDS` | `60` | How often the credential retry loop re-asks providers that could not be reached (PRD-25). `0` disables the background task entirely — what the test suite runs at, so a timer never fires mid-test. |
| `LOG_EXPORT_SECONDS` | `60` | How often the OTLP log-export drain hands records to the collector (PRD-47 S15). `0` disables the loop, and the Log export panel then reports the exporter as **not running**, which makes queue depth unknown rather than zero — a backlog nobody is working down must not read as an empty queue. The collector itself is configured in Settings → This box → Log export, not here. |
| `AUTO_UPDATE_TICK_SECONDS` | `300` | How often the auto-update loop wakes (GRPH-1299). Each tick reads the windows stored in Settings → Updates and does a check or an install only when one is due, so most ticks do nothing. Opt-in per box; never runs on hosted or no-apply boxes. `0` disables the loop. Leader-only across API workers. |
| `QUESTION_GRACE_SECONDS` | `600` | GRPH-1527 (P75 D4). How long an open `wait:decision` may sit unanswered before the question sweep hands it to a person: it stamps `decision.needs_person_at` and writes one `response_needed` alert per recipient (the PRD owner, else the project owners with access) in the same transaction. With no recipient, no alert is written and the Triage row reads *nobody could be alerted*. An agent's `needs_person=true` answer hands off at once, without waiting. |
| `QUESTION_SWEEP_SECONDS` | `60` | How often the question sweep wakes to hand overdue decision waits to a person (GRPH-1527). A wait whose alerts failed to write stays unhanded and is retried on the next pass. `0` disables the loop — what the test suite runs at. Leader-only across API workers. The same timer revokes at GitLab the project tokens a box-held GitLab installation handed out, when their 55 minutes are over (GRPH-2859): at the default they are dead at GitLab inside one hour of the mint. With the loop disabled, or an interval above 5 minutes, a handed-out GitLab token can outlive the hour: it is then revoked by the next mint for that installation, or ended by GitLab at the next midnight UTC. |
| `TLS_DIR` | _(empty)_ | GRPH-1634. Directory the box's own certificate authority writes the current server leaf (`box.crt`) and its key (`box.key`, mode 0600) into, for the front end to load. Empty writes nothing; the CA and leaf are still kept (encrypted) in the database. |
| `TLS_RELOAD_URL` | _(empty)_ | GRPH-1634. When set, POSTed to after a new leaf is written to `TLS_DIR` so the front end reloads it. Best effort; the next sync retries. |
| `TLS_REISSUE_DEBOUNCE_SECONDS` | `300` | GRPH-1634. At most one leaf re-issue per window when the name set changes; a name added inside the window is covered by the next sync after it. Renewal before expiry is not debounced. |
| `TLS_SYNC_SECONDS` | `300` | GRPH-1634. How often the leader re-checks the box certificate (renewal 30 days before expiry, names debounced earlier). `0` disables the loop — what the test suite runs at. |
| `PROPOSAL_POLL_SECONDS` | `1` | GRPH-1737 (P89 D5). How often the leader wakes to pull cloud proposals for synced projects. The wake is a tick: each project is pulled when its own interval is due (60 s, or ~10 s while it has an open `wait:decision`, and immediately after a push), so most ticks do nothing. `0` disables the loop — what the test suite runs at. Leader-only across API workers. |
| `REPO_VISIBILITY_SECONDS` | `300` | GRPH-3716. How often the leader asks GitHub whether each project's repositories are public and records the answer. The public roadmap only reads that record; a missing or stale answer is unknown and sends no pull request titles or links. `0` disables the loop — what the test suite runs at. Leader-only across API workers. |
| `REVIEW_CHECKS_SECONDS` | `86400` | GRPH-3799. How often the leader re-works stored harness review checks against later bugs (the nightly pass). The first pass runs at startup, so an upgrade replaces results made under an older rule without waiting a day; a pass reads each project's items once, skips bugs outside the 14-day window before matching their text, and logs one project's failure without stopping the others. `0` disables the loop — what the test suite runs at. Leader-only across API workers. |
| `CI_PULL_SECONDS` | `60` | GRPH-1822. How often the leader reads GitHub check-runs for items in review and writes `suite_green` itself, so a box behind NAT gets a project's GitHub CI result with only outbound HTTPS to `api.github.com`. `0` disables the loop — what the test suite runs at. A pass is written only when every one of the base branch's required status checks is present and finished and no workflow run at the head is still queued or running (GRPH-3031, [ci-runners.md](ci-runners.md)); reading the required checks takes Contents: Read, and Actions: Read alone falls back to the workflow runs. A head is never polled more often than every 60s; a higher value slows the loop, and a rate-limit reset slows it further. A pull request GitHub refuses (a 403 that is not a rate limit, a 404, a 410 or a 451) is asked about again after an hour, then after twice as long each time, at most once a day (GRPH-3144). Those waits are stored, so a restart of the `api` service, another API worker or a new leader keeps them (GRPH-3383). It is asked again at once when its item gets a new head, pull request or branch, or when `GITHUB_TOKEN`, the GitHub App or the installation for the repository changes. If you grant a permission on GitHub and keep the same token and installation, the box waits until the next scheduled retry even if you restart `api`. In Settings, use **Check reach** for the GitHub App. If the check records a change in the repository's access state or installation ID, the next pass can retry early. The item keeps the reason while it waits. A pull request linked in the last hour, on a repository whose workflow runs the token can read, starts at the normal interval instead of an hour. The token is `GITHUB_TOKEN`. Compose forwards it. A head whose `suite_green` the project's own workflow already posted through the CI gate is not read for a verdict; it gets one timing-only read for the Flow page's CI panel (GRPH-3036) — at most 10 such heads a pass, review items and items done in the last 2 days, never writing an attestation or touching the item, and read again only while a job is still running. When that read cannot be made, the Flow page's CI reason names the missing permission or token. |
| `REGISTRATION_SEND_SECONDS` | `60` | GRPH-2108. How often the leader drains the registration outbox to `REGISTRATION_INTAKE_URL`. Per-row backoff (1 min doubling, capped at a day) decides what is due; this is only the tick. `0` stops the loop — what the test suite runs at — and leaves rows pending; it does not turn registration off. |
| `REGISTRATION_FORWARD_SECONDS` | `60` | GRPH-2115. **Intake deployment only.** How often its leader forwards accepted `registration_intake` rows (`forwarded_at` empty) to the Google Sheet and the Resend audience. The loop starts only when all four `REGISTRATION_SHEET_ID` / `REGISTRATION_GOOGLE_SA_JSON` / `REGISTRATION_RESEND_API_KEY` / `REGISTRATION_RESEND_AUDIENCE_ID` are set; `0` stops it. A failed row stays unforwarded (with every later row for that account) and is retried next pass. |
| `REGISTRATION_SHEET_ID` | _(empty)_ | GRPH-2115 (P109 D6). **Intake deployment only — never set on a box.** This and the next three are read straight from the environment by the forwarder and are deliberately not `Settings` fields, so a box's config has nowhere to hold them. The registration spreadsheet's id. Each `registration` event is appended once to the `Registrations <year>` tab (created with a header if missing): date, name, email, deployment id, license version, product_updates. The tab itself is the dedup key, so a retried post or a re-run pass never adds a second line. |
| `REGISTRATION_GOOGLE_SA_JSON` | _(empty)_ | GRPH-2115. **Secret, intake deployment only.** The Google service-account key JSON; share the spreadsheet with its `client_email` as an editor. |
| `REGISTRATION_RESEND_API_KEY` | _(empty)_ | GRPH-2115. **Secret, intake deployment only.** Resend API key. `updates_opt_in` adds the contact to the audience (re-subscribing an existing one), `updates_opt_out` removes it; the choice is written as `yes`/`no` in the sheet row's `product_updates` column. |
| `REGISTRATION_RESEND_AUDIENCE_ID` | _(empty)_ | GRPH-2115. **Intake deployment only.** The Resend product-updates audience id. With any of these four unset, nothing is forwarded: rows stay `forwarded_at` empty and the intake still answers 202. |
| `WEB_HTTPS_PORT` | `8443` | GRPH-1664. The published HTTPS port. Compose maps it on the web service and forwards it to the API, which reports the box's address as `https_url` (`https://<primary name>:<port>`) in `GET /api/https` for `gban doctor` and Settings. Compose forwards it. |
| `WEB_CONCURRENCY` | `0` (auto: `min(4, cpu_count)`) | Number of uvicorn worker processes (GRPH-1241). Endpoints are synchronous, so one process serialises a page's parallel requests. `1` keeps single-process behaviour. **Forced to 1 on SQLite** (logged) to avoid "database is locked". Under N workers, migrations/seed/credential migration run under a Postgres advisory lock, and the credential-retry and log-export loops run in exactly one (the advisory-lock leader). Per-process state is *not* shared: the `/api/public` and login rate-limit windows are per worker (effective limit up to N×), and a runtime LLM/embedder config change applies to the worker that served it until the others restart. |
| `WORKER_HEALTHCHECK_TIMEOUT_SECONDS` | `15` | GRPH-3495. Seconds an API worker has to answer the supervisor's ping before it is killed and replaced (uvicorn's `timeout_worker_healthcheck`, whose own default is `5`). A worker that is stuck is still replaced, after this long. At least `1`. Applies to `python -m app.serve`, which the image runs, with more than one worker. `app.serve` also sets glibc's own `MALLOC_ARENA_MAX` to `2` for its processes, unless the container already has it: with glibc's default (up to 8 arenas per core) workers kept memory their request threads had freed. It is not a Graphban setting, and compose does not forward it. |
| `MEMORY_JUDGE_REFRESH_SECONDS` | `300` | How often the background memory judge pass runs (GRPH-1242). The Memory pages read stored verdicts only and never wait on a model; this pass asks the judge about stale rows and review candidates that have no current verdict, within the same per-pass budgets. One runner across API workers (a Postgres advisory lock). `0` disables it, and unjudged rows stay marked **not yet judged**. |
| `LLM_SPAN_RETENTION_DAYS` | `90` | How long per-call LLM telemetry rows (`llm_call_spans`, GRPH-225) are kept. Purged once at startup, never fatal. `0` or negative keeps everything — the right answer for a self-host box with no dashboard pressure. |
| `AGENT_CALL_RETENTION_DAYS` | `7` | How long the Observe Live feed keeps a row (`agent_calls`, PRD-34): every MCP call an agent made, attributed to it. Swept on the write path every ~200 inserts, never fatal; a failed sweep counts on `/health` as `agent_calls_sweep_failed`. `0` or negative keeps everything. |
| `FLOW_STAGE_RETENTION_DAYS` | `180` | How long a closed build-flow stage row (`flow_stages`, GRPH-2978) is kept after it ends. Purged once at startup, never fatal; the purge writes its horizon to the audit log, and any period before it reports *not measured* (never zero), even if this is raised later. History from before the record existed is derived from the audit log once, at the first startup, and reports *not measured* until that finishes. `0` or negative keeps everything. |
| `SEED_ON_START` | `false` | Load the demo dataset on an empty DB. Default off — the app starts empty and you sign up in the UI. Set `true` for a populated demo. |
| `PUBLIC_SUBMIT_ENABLED` | `true` | Allow the public feedback endpoints |
| `CORS_ORIGINS` | `http://localhost:8080,http://localhost:5173` | Comma-separated allowed origins |

## Docker Compose

`docker-compose.yml` reads these (all optional; defaults work):

| Var | Default |
| --- | --- |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | `agentledger` |
| `DB_PORT` | `5432` |
| `API_PORT` | `8000` |
| `WEB_PORT` | `8080` |

Compose forwards these from `.env` to the `api` service: `GIT_SHA`, `WEB_CONCURRENCY`, `WORKER_HEALTHCHECK_TIMEOUT_SECONDS`, `BIND_ADDRESS`, `JWT_SECRET`, `BROWSER_SESSION_MAX_DAYS`, `TRUSTED_HOPS`, `TRUSTED_PROXY`, `WEB_HTTPS_PORT`, `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT`, `PUBLIC_WEB_URL`, `SEED_ON_START`, `CORS_ORIGINS`, `EMBED_DIM`, `EMBED_PROVIDER`, `CHAT_PROVIDER`, `OLLAMA_BASE_URL`, `OLLAMA_EMBED_MODEL`, `OLLAMA_CHAT_MODEL`, `OLLAMA_KEEP_ALIVE`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `OPENAI_EMBED_MODEL`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, `SYNC_CLOUD_URL`, `SYNC_API_KEY`, `SYNC_FLUSH_SECONDS`, `SYNC_FLUSH_BYTES_PER_MIN`, `SYNC_FLUSH_REQUESTS_PER_MIN`, `CI_PULL_SECONDS`, `REPO_VISIBILITY_SECONDS`, `SIGNUP_MODE`, `ALLOW_PLACEHOLDER_EMAILS`, `REQUIRE_STRONG_SECRET`, `SECRET_ENCRYPTION_KEY`, `GITHUB_WEBHOOK_SECRET`, `APP_BASE_URL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_STARTTLS`, `PUBLIC_SUBMIT_ENABLED`, `UPSTREAM_FEEDBACK_URL`, `UPSTREAM_FEEDBACK_TOKEN`, `MCP_DEFAULT_TOOL_TIERS`, `REQUIRED_PREDICATES`, `PR_COOLDOWN_SECONDS`, `FLEET_SPEND_CAP`, `LLM_SPAN_RETENTION_DAYS`, `AGENT_CALL_RETENTION_DAYS`, `LOG_EXPORT_SECONDS`, `AUTO_UPDATE_TICK_SECONDS`, `LLM_TIMEOUT_SECONDS`, `SPEC_STORE`, `S3_ENDPOINT`, `S3_BUCKET`, `S3_PREFIX`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `GITHUB_TOKEN` (falling back to the alternate name in `.env`). Any other variable in this document has no effect under compose until it is added to the `api` service's `environment:` (GRPH-1554).

**Not available on the packaged server** (compose does not pass them to the `api` service; set them only on a native install or add them to `environment:` yourself): `ACCESS_TOKEN_MINUTES`, `AGENT_KEY_IDLE_HOURS`, `BCRYPT_ROUNDS`, `CREDENTIAL_RETRY_SECONDS`, `EMBED_MAX_CHARS`, `EMBED_MAX_RETRIES`, `FLOW_STAGE_RETENTION_DAYS`, `FORWARDED_ALLOW_IPS`, `HOSTED_MODE`, `INVITE_EXPIRY_DAYS`, `JWT_ALGORITHM`, `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET`, `LINEAR_REDIRECT_URI`, `LOGIN_RATE_PER_MIN`, `LOG_JSON`, `LOG_LEVEL`, `MEMORY_JUDGE_REFRESH_SECONDS`, `MIN_PASSWORD_LENGTH`, `OLLAMA_AUTH_KEY`, `ORG_RATE_PER_MIN`, `ORG_REQUEST_TO`, `PLAN_GRANT_CHECK_SECONDS`, `PLATFORM_ADMIN_EMAILS`, `PROPOSAL_POLL_SECONDS`, `QUESTION_GRACE_SECONDS`, `QUESTION_SWEEP_SECONDS`, `REDIS_URL`, `REFRESH_TOKEN_DAYS`, `REGISTRATION_FORWARD_SECONDS`, `REGISTRATION_GOOGLE_SA_JSON`, `REGISTRATION_INTAKE_URL`, `REGISTRATION_RESEND_API_KEY`, `REGISTRATION_RESEND_AUDIENCE_ID`, `REGISTRATION_SEND_SECONDS`, `REGISTRATION_SHEET_ID`, `REQUIRE_REAL_EMBEDDINGS`, `REVIEW_CHECKS_SECONDS`, `RULE_PACK_FEED_URL`, `TLS_REISSUE_DEBOUNCE_SECONDS`, `TLS_RELOAD_URL`, `TLS_SYNC_SECONDS`, `UPSTREAM_FEEDBACK_PROJECT`, `UPSTREAM_FEEDBACK_TOKEN_REQUIRED`, `WORK_SUMMARY_PUSH`.

## Frontend

The dev server proxies `/api` to the backend; override the target with `VITE_API_PROXY`
(default `http://localhost:8000`). In the built image, nginx proxies `/api` and `/health` to
the `api` service.

Org-plane links use `VITE_CONSOLE_URL`. The web image sets it at build time
(`web/Dockerfile`) to the console. A production build without it makes
`consoleOrigin()` throw rather than fall back to localhost; `consoleHref()`
returns null and the shell leaves those links off. `pnpm dev` falls back to
`http://localhost:5174`.

## Wire names during the Graphban rename

The product is being renamed from Agentledger to Graphban. Every wire-facing name accepts
**both** forms, and nothing that was ever valid stops working:

| Surface | Produced now | Old — still accepted |
| --- | --- | --- |
| API key prefix | `gb_sk_` | `al_sk_` |
| CLI console script | `graphban` (both installed) | `agentledger` |
| CLI config | written to `~/.graphban/config.json`, `GRAPHBAN_CONFIG` | read from `~/.agentledger/config.json`, `AGENTLEDGER_CONFIG` |
| MCP server name | `graphban` | — (the `mcp__*` tool namespace comes from *your* client config key, not from the server) |
| Upstream report tool | `report_graphban_issue` | `report_agentledger_issue` (dispatches, not advertised) |

API keys are stored only as a SHA-256 hash and cannot be rewritten, so the accepted-prefix
list only ever grows — **an existing `al_sk_` key never needs re-issuing.** An existing
`~/.agentledger/config.json` is likewise read where it lies and never moved or deleted;
removing it is the operator's call.

The accept-both change shipped and was deployed to every instance *before* production
moved, so no instance could ever be handed a credential it did not understand.
