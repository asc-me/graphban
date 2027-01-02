from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The insecure fallback secret. Anyone knowing it can mint tokens for any user, so
# an internet-exposed deploy MUST override JWT_SECRET (see startup security check).
# bandit B105: this IS a known value on purpose; the startup security check refuses it on
# an exposed deploy.
DEFAULT_JWT_SECRET = "dev-secret-change-me-in-production-0123456789abcdef"  # nosec B105

# Every JWT_SECRET value this repository publishes: the built-in default (also the fallback in
# docker-compose.yml) and the example in .env.example. Anyone can read them, so none is secret
# however long it is (GRPH-3494). tests/test_published_secret_values.py reads both files.
PUBLISHED_JWT_SECRETS = frozenset({
    DEFAULT_JWT_SECRET,
    "change-me-to-a-long-random-string-at-least-32-bytes",
})

# The dev SPA origin `app_base_url` falls back to. It is the Vite dev server's address, not
# any box's: a surface that names "this deployment's address" must not print it (GRPH-2148).
DEFAULT_APP_BASE_URL = "http://localhost:5173"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Postgres by default; falls back to SQLite for zero-infra local runs / tests.
    database_url: str = "postgresql+psycopg://agentledger:agentledger@localhost:5432/agentledger"

    @field_validator("database_url")
    @classmethod
    def _normalize_db_url(cls, v: str) -> str:
        """Managed hosts (Railway, Heroku, …) hand out ``postgres://…``; SQLAlchemy
        needs an explicit driver. Rewrite both ``postgres://`` and bare
        ``postgresql://`` to the psycopg3 driver so the provided URL just works,
        while ``sqlite://`` and already-qualified URLs pass through untouched (AL-26)."""
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix) and not v.startswith("postgresql+"):
                return "postgresql+psycopg://" + v[len(prefix):]
        return v

    jwt_secret: str = DEFAULT_JWT_SECRET
    # The address the compose file publishes the ports on, passed to the API because a
    # container cannot see how its ports are published. A loopback address (127.0.0.1 or ::1;
    # compose cannot publish on a name such as localhost) means only this machine reaches the server; anything else, or unset, means
    # others can. It is the operator's statement: a proxy on this machine can still expose a
    # loopback server (GRPH-3499).
    bind_address: str = ""
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 30
    refresh_token_days: int = 14
    # How long a session-owned agent key may go unused before it is revoked (GRPH-P137
    # "Idle expiry and renewal"). 12 or 24 hours and nothing else; `gban` and `gbfleet`
    # renew an idled-out key from the machine's session. Person- and org-owned keys are
    # not on this window: theirs is 30 days (`security/apikey.OWNER_IDLE_DAYS`).
    agent_key_idle_hours: int = 24

    @field_validator("agent_key_idle_hours")
    @classmethod
    def _agent_key_idle_hours(cls, v: int) -> int:
        if v not in (12, 24):
            raise ValueError("AGENT_KEY_IDLE_HOURS accepts 12 or 24")
        return v

    # A browser sign-in ends this many days after it started, however active it is
    # (GRPH-P167). Checked at refresh, so an access token already issued works up to
    # `access_token_minutes` more. `gban` sign-ins are not on it.
    browser_session_max_days: int = 90

    @field_validator("browser_session_max_days", mode="before")
    @classmethod
    def _browser_session_max_days(cls, v):
        msg = "BROWSER_SESSION_MAX_DAYS accepts a whole number of days from 1 to 365"
        try:
            if isinstance(v, bool) or (isinstance(v, float) and v != int(v)):
                raise ValueError
            n = v if isinstance(v, int) else int(str(v).strip())
        except (ValueError, TypeError):
            raise ValueError(msg) from None
        if not 1 <= n <= 365:
            raise ValueError(msg)
        return n

    # How long after a PR is linked an item must wait before it can be completed
    # (GRPH-567, PRD-26 §PR cooldown). Long enough that CI has had time to run, so an
    # outcome cannot be recorded before the run it rests on exists.
    #
    # 600s is measured from THIS repository's own CI, not chosen for roundness: the two
    # backend jobs take 4m34s and 8m20s, so anything under about nine minutes can be
    # completed while the slower engine is still going. An install whose CI is faster
    # should lower it — the number is a property of the pipeline, not of the product.
    #
    # 0 disables it entirely, which is the right setting for a repository with no CI at
    # all: a delay protecting nothing is pure friction, and this must not become a tax on
    # every completion.
    pr_cooldown_seconds: int = 600

    # Auth hardening (AL-72). Login is rate-limited per-email and (more loosely)
    # per-IP to blunt credential stuffing / brute force.
    login_rate_per_min: int = 10
    min_password_length: int = 8

    # Who may create an account (AL-93). Replaces the old open_registration boolean,
    # which couldn't express "closed to the public, open to invite holders" — the
    # exact shape a private beta needs:
    #   open        — anyone may sign up (self-host default, today's behavior)
    #   invite_only — signup requires a valid platform or org invite
    #   closed      — no signup at all, invite or not
    signup_mode: str = "open"

    # Placeholder email domains (GRPH-2102). A NEW account email — sign-up, an org or
    # platform invite — is refused when its domain is reserved for documentation or
    # testing (example.com/.net/.org and subdomains; the .example, .test, .invalid and
    # .localhost TLDs — RFC 2606 / RFC 6761), because nothing sent there is delivered and
    # the account can never get a reset, invite or alert. True turns the check off for
    # local demos and the test suites. Login and server-provisioned accounts
    # (bootstrap/seed) are never checked, so an existing account on such a domain still
    # signs in.
    allow_placeholder_emails: bool = False

    # bcrypt work factor for NEW password hashes. 12 is bcrypt's own default and what every
    # deployment keeps; a stored hash carries its cost, so lowering this never weakens an
    # existing hash. The test suite runs at 4 (bcrypt's minimum): at 12 one login check is
    # ~180 ms, and the `auth` fixture alone was the largest setup cost in CI.
    bcrypt_rounds: int = 12

    @field_validator("bcrypt_rounds")
    @classmethod
    def _valid_bcrypt_rounds(cls, v: int) -> int:
        if not 4 <= v <= 31:
            raise ValueError("bcrypt_rounds must be between 4 and 31 (bcrypt's own bounds)")
        return v

    @field_validator("signup_mode")
    @classmethod
    def _valid_signup_mode(cls, v: str) -> str:
        allowed = {"open", "invite_only", "closed"}
        v = (v or "").strip().lower()
        if v not in allowed:
            raise ValueError(f"signup_mode must be one of {sorted(allowed)}")
        return v

    # Security hardening for internet-exposed deploys (all safe-by-default for local):
    # verify inbound GitHub webhook HMAC when set; trust X-Forwarded-For only behind a
    # known proxy; refuse to start on a weak/default JWT secret when required.
    github_webhook_secret: str = ""
    # Optional token for the box's update check (GRPH-1663) and for the CI pull loop
    # (GRPH-1822), which reads a head's CI status so a box behind NAT can record
    # `suite_green` without anything reaching in. A private repository needs a token that
    # can read that status: a fine-grained token with Actions: Read on the repository,
    # plus the Metadata permission every fine-grained token carries. GitHub offers no
    # Checks permission on a fine-grained token, so the `check-runs` route answers one 403
    # `Resource not accessible by personal access token` whatever was granted, and the loop
    # falls back to `actions/runs?head_sha=` plus each run's `/jobs`, which Actions:
    # Read does cover. A classic PAT with the `repo` scope is the only token that reads
    # check-runs, and is not recommended: it grants every repository permission at once.
    # Unauthenticated GitHub REST calls share 60/hour per public IP; a token raises that
    # to 5000. The pull loop does not spend the unauthenticated budget — with no token it
    # writes nothing and says so. Sent as a Bearer header to api.github.com only — never
    # to the release-asset download. Empty is the unauthenticated default.
    github_token: str = Field(
        default="", validation_alias=AliasChoices("GITHUB_TOKEN", "GRAPHBAN_GITHUB_TOKEN"))
    # Where newer rule packs are discovered (GRPH-1334): a GitHub releases feed (JSON list)
    # whose releases are tagged `pack-v<version>` with `graphban-rules-<version>.tar` and
    # `.tar.sig` assets. Self-hosters can mirror it; tests point it at a fixture.
    rule_pack_feed_url: str = ("https://api.github.com/repos/asc-me/"
                               "graphban-rules-releases/releases")
    trusted_proxy: bool = False
    # How many proxies stand between this app and the internet (GRPH-553). 0 = none; the
    # socket peer is the caller.
    #
    # Supersedes `trusted_proxy`, which reads the FIRST `X-Forwarded-For` hop — the one value
    # a client fully controls, since the bundled nginx APPENDS rather than overwrites. This
    # counts from the RIGHT, so it only ever reads what a proxy actually observed: 1 for the
    # compose stack (client -> nginx -> app), 2 behind an edge that already sets the header
    # (client -> edge -> nginx -> app).
    #
    # Not a bool because the two topologies differ by one hop and a bool cannot say which —
    # that is precisely how the same nginx template ended up correct on Railway and wrong on
    # the self-host.
    trusted_hops: int = 0
    require_strong_secret: bool = False

    # Release identity: the git revision this image was built from, baked in at
    # `docker compose build` time (see docs/deploy.md) and reported by /health.
    #
    # The default only applies when the variable is ABSENT. Railway defines `GIT_SHA` and
    # resolves it from `RAILWAY_GIT_COMMIT_SHA`, which the platform supplies **only for
    # GitHub-triggered deploys** — so a redeploy started any other way (a variable change,
    # a manual restart) sets it to the empty string, which wins over this default and makes
    # `/health` answer `"git_sha": ""`.
    #
    # An empty answer is worse than an honest "unknown": `ok` with a blank revision reads as
    # a health check that has nothing to say, when what happened is that it could not find
    # out. `resolved_git_sha` is what `/health` reports, so absence stays legible (GRPH-426).
    git_sha: str = "unknown"

    # Railway injects this into the container for a repo-connected service. It is NOT in the
    # service's referenceable variable set — `${{ RAILWAY_GIT_COMMIT_SHA }}` resolves to
    # empty even on a push-triggered deploy, which is how `GIT_SHA` stayed blank after being
    # pointed at it. Read directly instead of through the resolver. Empty everywhere else,
    # which costs nothing: it is only ever a fallback.
    railway_git_commit_sha: str = ""

    @property
    def resolved_git_sha(self) -> str:
        """The revision, or `unknown` — never blank.

        `GIT_SHA` first, because a self-host bakes it in at build time and that is the
        deliberate answer. Railway's injected commit second, so the hosted instance can say
        what it is without an operator remembering to set anything. `unknown` last, because
        an absent identity must not read as a clean one (GRPH-426).
        """
        # `unknown` is a SENTINEL, not a revision, and it has to be treated as absence here
        # or it shadows everything after it. The Dockerfile bakes `ARG GIT_SHA=unknown` into
        # the image, so on Railway the container really does carry that literal — and a
        # fallback placed after it would never be reached. Found by the case table below
        # rather than in production, which is the only reason this reads correctly.
        for candidate in (self.git_sha, self.railway_git_commit_sha):
            value = (candidate or "").strip()
            if value and value != "unknown":
                return value
        return "unknown"

    # Secret encryption at rest (AL-73). When set, BYOK provider API keys (and other
    # stored secrets) are Fernet-encrypted in the DB; unset means store as-is (fine for
    # a trusted single-tenant self-host). Any string works — it's stretched to a key.
    # Hosted mode requires it (check_security refuses to boot otherwise).
    secret_encryption_key: str = ""

    # Multi-tenant SaaS switch. OFF for self-hosted/OSS builds (flat User→Project,
    # cross-project "global" memory allowed). ON only for the hosted offering, where
    # Organizations mount and tenant boundaries tighten (e.g. no project-less global
    # shards, so one tenant's memory can never reach another). Plan billing and
    # Stripe live on the control plane, not on this product (GBC-35).
    hosted_mode: bool = False

    # GRPH-2400 (P122 "Spend"): this deployment's ceiling, in tokens over a rolling 24 hours
    # (the unit of `gbfleet --cap` and the entitlement `token_budget`). It binds every drain
    # and every standing watcher (GRPH-2746): an org on a hosted deployment sees it as its
    # ceiling, and the lowest stated limit wins. Unset is "the deployment states none",
    # never zero — with no limit stated at any level a drain or a watcher has no ceiling.
    fleet_spend_cap: int | None = None

    # Operator console (AL-94). Comma-separated emails that may use /api/admin/* on
    # a hosted deploy. Plan assignment and Stripe are on the control plane.
    platform_admin_emails: str = ""

    # Where "Request an org" from a self-host deployment is relayed (GRPH-1364). Comma-separated;
    # blank falls back to `platform_admin_emails`. With neither set the request is refused
    # rather than recorded: a stored date for a message nobody received would read as sent.
    org_request_to: str = ""

    @property
    def org_request_recipients(self) -> list[str]:
        raw = self.org_request_to or self.platform_admin_emails
        return [e.strip() for e in raw.split(",") if e.strip()]

    @property
    def platform_admin_email_set(self) -> set[str]:
        return {e.strip().lower() for e in self.platform_admin_emails.split(",") if e.strip()}

    embed_dim: int = 384

    # LLM/embedding call budget. A gateway behind an edge proxy (e.g. Cloudflare) will
    # cut a request off at roughly 100s to FIRST byte, so keep the ceiling under that:
    # a cold model should fail here with a clear error rather than be severed upstream.
    # Streaming chat is unaffected by that limit — bytes start flowing immediately —
    # which is why chat() assembles from the stream (see providers/openai_compat.py).
    llm_timeout_seconds: float = 90.0
    # Transient blips and cold starts get a retry before ingest degrades to "no vector".
    embed_max_retries: int = 2
    # The longest text an embedder is asked to vectorise, in characters. Ollama refuses an
    # input above the model's physical batch — bge-m3: "input (2526 tokens) is too large to
    # process (current batch size: 2048)" — with a 500, and a decomposed item carries ~9k
    # characters of its PRD's framing. Predicting touch-areas for ONE such item took the whole
    # fleet planner down on 2026-09-23 (every propose_allocation a 500). Measured on bge-m3 /
    # ollama 0.32: English prose is ~3.4 chars per token, so 5000 chars is ~1500 tokens, under
    # the batch with room for denser, code-heavy text.
    embed_max_chars: int = 5000

    # Hosted deployments should embed with a real provider: on `stub`, vectors are
    # deterministic noise, so search silently returns nonsense while looking healthy.
    # Startup warns loudly; set this to refuse to boot instead.
    require_real_embeddings: bool = False
    # There is deliberately no REQUIRE_REAL_CHAT counterpart — see security/startup.py.
    # Embeddings are an instance-wide, deploy-time choice (the vector dimension is baked
    # into the schema); chat is per-project BYOK resolved from the DB, so no env flag can
    # describe it.

    # ---- AI providers (F1). Defaults are all-stub → fully offline. ----
    # embed_provider: stub | ollama | openai. EMBED_DIM MUST match the model's output
    # width — a mismatch is only caught when a vector is written:
    #   stub-384 = 384 · nomic-embed-text = 768 · bge-m3 = 1024 · text-embedding-3-small = 1536
    # Changing embed_dim on a populated database means resizing the vector columns and
    # re-embedding everything (see migration 0019 + /api/memory/backfill), so pick it
    # before real data lands.
    embed_provider: str = "stub"
    # chat_provider — LEGACY MIRROR, not the resolution path. `platform.apply_llm` writes
    # this at runtime to keep the old `llm_mode` field working; the live chat provider is
    # `PlatformConfig.active_chat_provider`, per project, in the DB (see the provider
    # registry for the full set — anthropic, openai, xai, gemini, groq, deepseek, mistral,
    # ollama). Setting CHAT_PROVIDER in the environment does NOT select a chat provider.
    chat_provider: str = "stub"

    ollama_base_url: str = "http://localhost:11434"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_chat_model: str = "llama3.1:8b"
    ollama_auth_key: str = ""  # optional bearer for a Caddy-guarded public Ollama endpoint
    # How long Ollama should hold the model resident after a call. Empty means "say
    # nothing", which leaves the server's own default (5m) in charge — the behaviour every
    # install had before this existed, so nobody's memory policy changes by upgrading.
    #
    # Worth setting because Graphban's calls are BURSTY in a way a generic default cannot
    # know: a grill round, then a minute while the author types, then another round. On
    # ms-s1-ubt that gap expires the 5m window and the next call pays a measured 9.7s to
    # reload mistral-small3.1:24b — 9.7s of a ~16s grill spent on a model that was resident
    # a moment earlier. Accepts Ollama's own forms: "30m", "1h", seconds as a number, or
    # "-1" to pin indefinitely. Pinning costs the model's full weight in RAM (15GB here),
    # which is why this is the operator's call and not a default.
    ollama_keep_alive: str = ""

    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    openai_embed_model: str = "text-embedding-3-small"

    # Anthropic auth is read from ANTHROPIC_API_KEY by the SDK.
    anthropic_model: str = "claude-opus-4-8"

    # The published HTTPS port of the box (compose maps ${WEB_HTTPS_PORT:-8443}); reported
    # in the /api/https status as part of `https_url`.
    web_https_port: int = 8443

    # Public embeddable feedback form (Phase 2).
    public_submit_enabled: bool = True

    # Upstream feedback: where a "Report an issue with Graphban" report is forwarded
    # (always user/agent-initiated — never silent telemetry). Defaults to ASCME's hosted
    # intake; a deployer can repoint it, or set the URL blank to disable the feature.
    upstream_feedback_url: str = "https://feedback.asc-me.dev/api/public/requests"
    # FROZEN until the upstream instance changes too: this is a project_id on the separate
    # feedback.asc-me.dev deployment, so renaming it here makes every issue report 404 on
    # arrival. It moves when a project with the new id exists there.
    #
    # Only consulted by a SELF-HOSTED upstream. `public._public_project` accepts a raw
    # project_id solely when the receiving instance is not in hosted mode; a hosted intake
    # takes the share token and nothing else, so this field is inert against one.
    upstream_feedback_project: str = "agentledger"
    # The receiving project's public share token — REQUIRED when the upstream runs in
    # hosted mode, which ignores project_id by design so one tenant cannot name another's
    # project (AL-73). Without it a hosted intake returns 404, deliberately made
    # indistinguishable from "no such project" so the surface cannot be probed. Mint it on
    # the upstream instance (project settings -> public sharing). Secret: set via
    # UPSTREAM_FEEDBACK_TOKEN in the environment, never committed here.
    upstream_feedback_token: str = ""
    # Whether the upstream refuses a report with no token (GRPH-1982). None = infer: the
    # default hosted intake (feedback.asc-me.dev) runs in hosted mode and always needs one,
    # so a report sent there without it is lost to a 404. Any other URL is assumed
    # self-hosted (raw project_id accepted). Set UPSTREAM_FEEDBACK_TOKEN_REQUIRED=true/false
    # when repointing at a hosted intake on another host, or to override the inference.
    upstream_feedback_token_required: bool | None = None

    # Account registration (GRPH-2108, P109 D4/D6): where this box posts each new account's
    # registration event — the Ascme Labs intake, `POST /api/public/registrations` on the
    # same deployment that takes upstream feedback. There is NO setting to turn registration
    # off (owner decision); an unreachable intake keeps rows pending, never drops them.
    # The box holds only this URL — never a Google or Resend credential.
    registration_intake_url: str = "https://feedback.asc-me.dev/api/public/registrations"
    # How often the leader drains the registration outbox. Per-row backoff decides what is
    # due; this is only the tick. `0` stops the loop (the test suite drives `send_due`).
    registration_send_seconds: int = 60

    # Registration FORWARDER (GRPH-2115): runs only on the INTAKE deployment
    # (feedback.asc-me.dev). Its sheet and audience credentials are deliberately NOT settings
    # (D6): `registration_intake.forwarder_credentials()` reads them from that deployment's
    # environment, so a box's config never carries a field for them. Until all four are set,
    # rows stay `forwarded_at IS NULL` and the intake still answers 202.
    # How often the intake's leader forwards unforwarded rows. `0` stops the loop (the test
    # suite drives `registration_intake.forward_due`).
    registration_forward_seconds: int = 60

    # Local↔cloud hybrid (AL-137/139): where a LINKED local instance pushes its code graph,
    # and the org-minted 'sync'-scoped key it authenticates with. Blank = not linked — a pure
    # local-only tool that never reaches out to a cloud (the D2 default).
    sync_cloud_url: str = ""  # e.g. https://graphban-console-console-production-ascme-labs.unkey.app
    sync_api_key: str = ""    # gb_sk_… with the 'sync' scope, minted org-side
    # GRPH-P121: the box's one switch for the weekly work summary (`POST /api/sync/work-summary`).
    # On, it rides every sync once the console advertises `work_summary`; off, nothing is sent.
    work_summary_push: bool = True

    # How often (seconds) a linked box checks whether its plan grant needs refreshing from the
    # control plane (GRPH-1344). It fetches only when under half the grant's lifetime remains
    # (hourly while none is valid). 0 disables the timer; the startup fetch is the timer's
    # first pass, so it is off too.
    plan_grant_check_seconds: int = 300

    # Project-sync flush (GRPH-1735, P89 D11). The budget is per box, not per project.
    # Defaults are the D11 ceilings: 256 KB of compressed body per minute and 30 requests
    # per minute. `0` on the interval disables the loop — what the test suite runs at,
    # because the tests drive `flush_once` on a fake clock instead of waiting for a timer.
    sync_flush_seconds: int = 5
    sync_flush_bytes_per_min: int = 256 * 1024
    sync_flush_requests_per_min: int = 30

    # Drive sync: base directory the filesystem backend syncs into. Mount this at a
    # Google Drive Desktop folder to reach Drive with no OAuth.
    sync_dir: str = "/data/sync"

    # Storage port (GRPH-P142, GRPH-3016): which `SpecStore` adapter holds documents. Read once
    # at start. `local` (default) keeps today's folders under SYNC_DIR; `s3` is any
    # S3-compatible store (AWS, MinIO, R2, ...) reached at S3_ENDPOINT, path-style, with blobs at
    # `<S3_PREFIX>/blobs/<sha256>`. Any other value stops start-up naming it.
    spec_store: str = "local"
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_prefix: str = ""
    s3_region: str = "us-east-1"
    s3_access_key_id: str = Field(
        default="", validation_alias=AliasChoices("S3_ACCESS_KEY_ID", "AWS_ACCESS_KEY_ID"))
    s3_secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices("S3_SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY"))

    @field_validator("spec_store")
    @classmethod
    def _spec_store(cls, v: str) -> str:
        value = (v or "").strip().lower()
        if value not in ("local", "s3"):
            raise ValueError(f"SPEC_STORE={v!r} is not a store; use local or s3")
        return value

    @model_validator(mode="after")
    def _s3_configured(self):
        if self.spec_store == "s3":
            missing = [n for n, v in (("S3_ENDPOINT", self.s3_endpoint),
                                      ("S3_BUCKET", self.s3_bucket)) if not v.strip()]
            if missing:
                raise ValueError(f"SPEC_STORE=s3 needs {' and '.join(missing)}")
        return self

    # Linear integration (PRD-P10). OAuth app credentials for the Linear authorization
    # code flow; blank = the integration surface is unreachable (no OAuth URL to build).
    # The per-org access token is stored encrypted at rest in `linear_integrations`.
    linear_client_id: str = ""
    linear_client_secret: str = ""
    # Base URL the OAuth callback redirects to. Defaults to app_base_url; override when
    # the API is served on a different origin from the SPA.
    linear_redirect_uri: str = ""

    # Seed the design's dataset on startup when the DB is empty.
    seed_on_start: bool = True

    # How often the credential retry loop wakes (PRD-25 S2b). `0` disables it entirely — the
    # value the TEST suite runs at, because a background task that fires mid-test turns an
    # unrelated assertion into a flake and the loop has its own tests that drive it directly.
    # Production leaves it on: a credential saved while its provider was down is the whole
    # reason `pending_validation` exists, and nothing else re-asks.
    credential_retry_seconds: int = 60

    # uvicorn worker processes (GRPH-1241). Endpoints are synchronous, so one process
    # serialises a page's parallel requests. 0 = auto: min(4, cpu_count). 1 keeps the old
    # single-process behaviour. SQLite is forced to 1 by `serve.effective_workers`.
    web_concurrency: int = 0

    # Seconds a worker has to answer the supervisor's ping before it is killed and replaced
    # (GRPH-3495). uvicorn's own default is 5. Under a 3,500-ticket load the longest answer
    # from a healthy worker was 0.6 s, and one stalled past 5 s on a box short of memory, so
    # 15 rides out a stall of that size and still replaces a stuck worker within seconds.
    worker_healthcheck_timeout_seconds: int = Field(default=15, ge=1)

    # How often the OTLP log-export drain wakes (PRD-47 S15 / GRPH-966). `0` disables the loop
    # entirely — the value the TEST suite runs at, for the same reason as the retry loop above,
    # and `services/logexport.status` then reports the exporter as NOT RUNNING, which makes
    # `queue_depth` unknown rather than zero. That is the point of the setting being visible
    # here: a disabled exporter must not read as an empty queue.
    log_export_seconds: int = 60

    # How often the memory judge refresh wakes (GRPH-1242). The memory pages read stored
    # verdicts only; this pass is what asks the judge about rows that have none. `0`
    # disables the loop — the value the TEST suite runs at, which drives
    # `memory.refresh_judgements` directly. Single-runner across workers (advisory lock).
    memory_judge_refresh_seconds: int = 300

    # How often the auto-update loop wakes (GRPH-1299). Each tick decides, from the stored
    # windows, whether a check or an install is due; most ticks do nothing. `0` disables the
    # loop — the value the TEST suite runs at, which drives `auto_update.tick` directly.
    auto_update_tick_seconds: int = 300

    # A decision wait nobody has answered after this long is handed to a person (GRPH-1527).
    # The sweep wakes every `question_sweep_seconds`; `0` disables the loop.
    question_grace_seconds: int = 600
    question_sweep_seconds: int = 60

    # Browser push for Response Needed alerts (GRPH-1528). Standard Web Push with VAPID; no
    # third-party service. All three are optional overrides: with either key empty the server
    # uses the pair it generated on first start and keeps in the database (GRPH-1582), and with
    # the subject left at its default it signs as `mailto:` the earliest user's email.
    # `vapid_private_key` is a PEM path or the base64url key.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@localhost"

    # The box's own certificate authority (GRPH-1634). `tls_dir` is where the current leaf
    # (`box.crt`) and key (`box.key`) are written for the front end; empty writes nothing.
    # `tls_reload_url`, when set, is POSTed to after a write so the front end reloads.
    tls_dir: str = ""
    tls_reload_url: str = ""
    tls_reissue_debounce_seconds: int = 300
    # How often the leader re-checks the leaf (renewal, debounced names); `0` disables.
    tls_sync_seconds: int = 300

    # How often the leader wakes to pull cloud proposals (GRPH-1737). The wake
    # is a tick; the per-project interval (60s, or 10s while a decision is
    # open) is computed, not configured. `0` disables the loop — the value the
    # test suite runs at, which drives `project_sync_proposals.run_due` itself.
    proposal_poll_seconds: int = 1

    # How often the leader wakes to read GitHub check-runs for items in review and
    # write `suite_green` itself (GRPH-1822). `0` disables the loop — the value the
    # test suite runs at, which drives `ci_pull.run_once` directly. A head is never
    # polled more often than every 60s, so a lower positive number does not speed it
    # up; a higher one slows the loop down. The token is `github_token`.
    ci_pull_seconds: int = 60

    # How often the leader asks GitHub whether each project's repositories are public
    # (GRPH-3716). The public roadmap only reads the recorded answer. `0` disables the
    # loop — the value the test suite runs at, which drives `repo_visibility.refresh_due`.
    repo_visibility_seconds: int = 300

    # How often the leader re-works stored harness review checks (GRPH-3799). The default
    # is once a day; the first pass runs at startup so an upgrade replaces results made
    # under an older rule without waiting a day. `0` disables the loop — the value the
    # test suite runs at, which drives the loop and service directly.
    review_checks_seconds: int = 86400

    # LLM call spans (GRPH-225). How long `llm_call_spans` rows live; 0 or negative
    # keeps everything. The table is telemetry, not the ledger — unbounded growth of
    # per-call rows is the difference between a cost panel and an ops incident.
    llm_span_retention_days: int = 90
    # How long the observed feed (`agent_calls`, PRD-34 D10) keeps a row. Swept on the write
    # path, amortised — there is no scheduler here and this did not add one. `0` or negative
    # keeps everything.
    agent_call_retention_days: int = 7
    # The stage record (`flow_stages`, GRPH-2978 / P146 "Stage record"). How long a closed stage
    # row is kept after it ENDS; older rows are deleted and the period they covered reports
    # not measured rather than a shorter time. `0` or negative keeps everything.
    flow_stage_retention_days: int = 180

    # Org invites (AL-74b). Delivered by email; when SMTP is unconfigured the email
    # service falls back to a console/outbox transport (fine for self-host + tests).
    # `app_base_url` is the SPA origin used to build the invite-accept link in the
    # email. `invite_expiry_days` bounds how long an emailed invite stays acceptable.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    # graphban.dev is verified in Resend (MX + SPF + DKIM + DMARC), so outbound mail now
    # comes from the new domain. agentldgr.dev stays verified and its hosts keep serving —
    # nothing that already went out needs to be reachable from a different address.
    smtp_from: str = "Graphban <no-reply@graphban.dev>"
    smtp_starttls: bool = True
    app_base_url: str = DEFAULT_APP_BASE_URL
    invite_expiry_days: int = 14

    # Rate limiting + observability (Phase 5). REDIS_URL, when set, backs rate limits
    # with a shared store so caps hold across multiple instances; unset keeps the
    # in-process limiter (fine for self-host / a single container / tests). The per-org
    # cap is a hosted burst limit on agent (MCP) calls, distinct from the monthly plan
    # quota (AL-75). Logging is structured text by default; LOG_JSON emits JSON lines.
    redis_url: str = ""
    org_rate_per_min: int = 300  # hosted per-org MCP burst cap (0 = disabled)
    log_level: str = "INFO"
    log_json: bool = False

    # Comma-separated list of allowed CORS origins for the SPA.
    cors_origins: str = "http://localhost:5173,http://localhost:8080"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    # Predicate names an attestation must carry, PASSING, before an item may reach `done`
    # (GRPH-569, PRD-26 §Conformance and adversarial gates). Comma-separated, e.g.
    # `conformance,adversarial`.
    #
    # EMPTY BY DEFAULT, and that is the PRD's requirement rather than a concession: "an
    # install with only the CI adapter has an attestation carrying one predicate, and the
    # gate still functions". Requiring a predicate nobody emits would make completion
    # impossible on a working deployment — so this is required of the GATE'S CONFIGURATION,
    # not of every adapter, and an install turns it on when it has an adapter that answers it.
    required_predicates: str = ""

    @property
    def required_predicate_list(self) -> list[str]:
        return [p.strip() for p in self.required_predicates.split(",") if p.strip()]

    # Tool tiers every key gets on top of its own (GRPH-571). EMPTY BY DEFAULT — the whole
    # point of tiering is that the default manifest is smaller.
    #
    # This exists as the operator's undo. Tiering shrinks the manifest of keys that already
    # exist, since a key minted before 0093 has no tiers; setting this to
    # `prd,codegraph,fleet,misc` restores exactly the pre-GRPH-571 manifest for the whole
    # deployment, with no code change and no re-minting, for someone who wants the old
    # behaviour back while they work out which keys need what.
    #
    # Deliberately additive rather than a replacement: it can only widen what a key already
    # has, so turning it on can never take a tier away from a key that was minted with one.
    mcp_default_tool_tiers: str = ""

    @property
    def default_tool_tier_list(self) -> list[str]:
        return [t.strip() for t in self.mcp_default_tool_tiers.split(",") if t.strip()]

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def _jwt_secret_as_meant(self) -> str:
        """The secret without the spaces or quotes an env file can leave around it. For the
        checks only: tokens are still signed with `jwt_secret` exactly as given."""
        return self.jwt_secret.strip().strip("\"'").strip()

    @property
    def reachable_from_other_machines(self) -> bool:
        """False only when the operator says the server is published on a loopback address.
        Unset, `0.0.0.0` or any network address counts as reachable (GRPH-3499)."""
        value = self.bind_address.strip().strip("\"'").strip().strip("[]").lower()
        return value not in ("127.0.0.1", "::1")

    @property
    def jwt_secret_is_published(self) -> bool:
        return self._jwt_secret_as_meant in PUBLISHED_JWT_SECRETS

    @property
    def jwt_secret_is_weak(self) -> bool:
        """A published value, or anything too short to resist offline guessing."""
        return self.jwt_secret_is_published or len(self._jwt_secret_as_meant) < 32


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
