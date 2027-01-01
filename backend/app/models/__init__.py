"""SQLAlchemy models for Graphban.

Kept in one module for the core slice; split out later if it grows.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    and_,
    event,
    exists,
    select,
    false,
    true,
)
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Mapped, column_property, mapped_column, object_session, relationship
from sqlalchemy.types import TypeDecorator

from app.config import settings
from app import tagging
from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EmbeddingType(TypeDecorator):
    """Vector on Postgres, JSON-encoded text on SQLite (test fallback)."""

    impl = Text
    cache_ok = True

    def __init__(self, dim: int):
        self.dim = dim
        super().__init__()

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(Vector(self.dim))
        return dialect.type_descriptor(Text())

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "postgresql":
            return list(value)
        return json.dumps(list(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "postgresql":
            return list(value)
        return json.loads(value)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    # The account handle. Not globally unique (GRPH-1787): a handle is unique per org via
    # `OrgMembership.handle`; on a self-hosted box (no orgs) `services/handles.py` keeps it
    # unique on the box.
    handle: Mapped[str] = mapped_column(String)
    email: Mapped[str] = mapped_column(String, unique=True)
    avatar: Mapped[str] = mapped_column(String, default="#a78bfa")
    # The dot reuses the project tile's shape: `avatar` is the solid colour, `avatar2` the
    # ombre second colour (null = solid, null when equal to `avatar`), `avatar_pattern` one of
    # `services.projects.TILE_PATTERNS`.
    avatar2: Mapped[str | None] = mapped_column(String, nullable=True)
    avatar_pattern: Mapped[str] = mapped_column(String, default="none", server_default="none")
    initials: Mapped[str] = mapped_column(String, default="")
    password_hash: Mapped[str] = mapped_column(String)
    # Bumped on logout / password change to revoke every outstanding token: it's
    # embedded in each JWT as `tv` and checked on decode, so a leaked or logged-out
    # refresh token stops working immediately instead of living to its 14d expiry (AL-59).
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Quick-start UI progress (GRPH-P67 §6): {quickstart_finished_at, quickstart_dismissed_at,
    # tour_completed_at, tour_skipped_stops, org_requested_at}. NULL = a new user who has not
    # started. It is progress of the DIALOG only — a setup step's tick is read from server
    # state (services/setup.py), never from this.
    onboarding: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The shipped license this person agreed to, and when (GRPH-2107). NULL = nothing on
    # record (an account from before acceptance existed). Compared against
    # `security/license.py:CURRENT_VERSION`; a mismatch sends the web app to the accept screen.
    license_version_accepted: Mapped[str | None] = mapped_column(String, nullable=True)
    license_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    memberships: Mapped[list[Membership]] = relationship(back_populates="user")
    api_keys: Mapped[list[ApiKey]] = relationship(
        back_populates="user", foreign_keys="ApiKey.user_id")


class UserPreference(Base):
    """One user's UI preference document (PRD-60 D1 / GRPH-1133).

    `user_id` IS the primary key rather than a surrogate beside it: a user has at most one
    document, and saying so in the schema is what makes "no row" mean "never written" instead
    of meaning "nobody checked". That distinction is the whole reason `GET` can answer
    `saved: false` — an absent row and an empty document are different facts, and a client
    migrating off localStorage has to be able to tell them apart (the server copy wins only
    once the server HAS a copy).

    The document is stored as written. It is validated on the way in
    (`app/schemas/__init__.py:PreferencesIn`) and never filled out with defaults on the way
    out, so a key the client did not send stays absent rather than arriving as a server-side
    guess about what the UI should look like.
    """

    __tablename__ = "user_preferences"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    doc: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


def _key_of(owner, stored_id: str | None, kind: str) -> str | None:
    """Render a cross-referenced entity's key, falling back to the stored id.

    Fields like `Item.prd_id` hold another entity's frozen id, so they have to be
    rendered too — otherwise a retag leaks the old tag through a reference field even
    though the entity's own key looks right. The fallback matters: a detached object or
    a dangling reference must degrade to the stored id rather than raise inside
    serialization.
    """
    if not stored_id:
        return stored_id
    session = object_session(owner)
    if session is None:
        return stored_id
    row = session.get({"item": Item, "request": Request, "prd": Prd, "line": Line}[kind], stored_id)
    return row.key if row is not None else stored_id


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    # Short prefix its item/request/PRD keys render with, e.g. AL -> AL-12 (PRD-13).
    # Stored uppercase, which is what makes this plain UNIQUE express case-insensitive
    # uniqueness on both engines. Changing it is one UPDATE: keys are rendered, never
    # stored, so no other row in the database moves. See app/tagging.py.
    tag: Mapped[str] = mapped_column(String, unique=True)
    # The ONE solid colour used wherever a single colour is needed: chips, graph
    # nodes, borders, text. The tile's second colour and its pattern are
    # `accent2` and `pattern`; they never stand in for this.
    accent: Mapped[str] = mapped_column(String, default="#c6f24e")
    # Ombre's second colour. Null means the tile is solid. A value equal to
    # `accent` is stored as null, so an ombre never quietly renders solid.
    # Only shapes the tile fill.
    accent2: Mapped[str | None] = mapped_column(String, nullable=True)
    # Pattern laid over the tile fill. One of services.projects.TILE_PATTERNS;
    # `none` is unpatterned. Only shapes the tile fill, same as `accent2`.
    pattern: Mapped[str] = mapped_column(
        String, nullable=False, default="none", server_default="none"
    )
    # Package names this project publishes — `@acme/core`, `acme-core` (PRD-21 D3). The
    # registry a sibling's manifest dependency resolves against. A monorepo is ONE project
    # that provides several names: the galaxy's resolution is the checkout, not the
    # package, which is a stated limit rather than a defect.
    provides: Mapped[list] = mapped_column(JSON, default=list)
    visibility: Mapped[str] = mapped_column(String, default="private")
    description: Mapped[str] = mapped_column(Text, default="")
    share_global_memory: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_extract: Mapped[bool] = mapped_column(Boolean, default=True)
    mcp_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # The human decisions guided setup cannot read from state (GRPH-P67 §6): {workspace_confirmed_at,
    # offline, server: {where, address}}. Written only by POST /projects/{id}/setup/confirm.
    setup_decisions: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The repository this project belongs to, normalized (`github.com/acme/app`; services/projects.
    # normalize_repo_url). `gban setup` matches a checkout's git remote against it before it falls
    # back to the name match. NULL = never set — not "no repository".
    repo_url: Mapped[str | None] = mapped_column(String, nullable=True)
    # Whether GitHub reported `repo_url` public at `repo_public_checked_at` (GRPH-3716). NULL =
    # never checked, or the check failed: unknown, and unknown is treated as private.
    repo_public: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    repo_public_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Per-repository answers: `{repo: {public: bool|None, checked_at: iso}}` (GRPH-3716). A
    # public pull request is decided from the repository in its own URL, not from `repo_url`
    # alone. Missing or stale is unknown. Written by `services/repo_visibility`.
    repo_visibility: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}", nullable=False)
    # Every repository this project owns, normalized, `repo_url` first (GRPH-2689). A checkout
    # whose remote is ANY of them resolves to this project. Written only through
    # services/projects.set_repos / set_repo_url, which keep `repo_url == repos[0]`. [] = never set.
    repos: Mapped[list] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    # Publish to org (GRPH-1674): what a linked box sends the console for this project.
    # Both on by default, for new projects and (via the migration's server_default) existing
    # ones. An unlinked box publishes nothing whatever these say (box_push.publish_enabled).
    publish_specs: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    publish_item_digests: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    # Send this project's scan health (the stack report, GRPH-P155 S2) on each sync. On by
    # default like the switches above. Off stops new reports; the console keeps the last one.
    publish_stack_health: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    # When the project first met the established thresholds (GRPH-2342, P119): a reported
    # machine, more than 20 items, an independent sign-off. Set once and never cleared, so a
    # later lapse does not bring the onboarding Home back. NULL = never established.
    established_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # PRDs approved from now on start opted in to the standing watcher (GRPH-2406, GRPH-2726).
    # NULL inherits the org default, which is on unless an org owner/admin turns it off; a
    # project with no org inherits that same on. True is this project's explicit on, false its
    # explicit off. It acts only when a PRD reaches `approved`, so changing it touches no PRD
    # that already exists, and it never grants `watcher_merge`.
    watcher_opt_in_on_approval: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Spec sync protocol 2 (GRPH-2532): a digest of the last held-versions report the console
    # acknowledged for this project (`POST /api/sync/specs/held`). The box reports again when
    # what it holds hashes differently. Empty = never reported, which the console reads as
    # unavailable, so the first protocol 2 sync always reports.
    spec_held_digest: Mapped[str] = mapped_column(String, default="", server_default="")
    # GRPH-P168 "The rule": does a review need a different API key than the build? `advise`
    # (default, and every existing project) refuses nothing that was accepted before; `enforce`
    # refuses a reviewer on the same key (or its renewed form) as any author of the item.
    review_key_rule: Mapped[str] = mapped_column(
        String, default="advise", server_default="advise", nullable=False)
    # The arbiter (GRPH-P153 "Starting the arbiter", GRPH-3110): may a `ruling-wanted` watcher
    # start an agent that recommends an answer to a question already handed to a person? Off
    # until a signed-in project owner or admin turns it on; an API key cannot
    # (`project.arbiter_person_only`). Off, the watcher starts no child and nothing else moves.
    # GRPH-3424: `follow` (the server setting decides, the default), `on` or `off`; read only
    # through `services/arbiter_config.arbiter_is_on`.
    arbiter_mode: Mapped[str] = mapped_column(
        String, default="follow", server_default="follow", nullable=False
    )
    # GRPH-3200: may the default arbiter child search the web for industry standards on a
    # question the project's own record does not settle? Off by default (Graphban works offline
    # by default); same authority as the arbiter switch. On, the watcher grants WebSearch (never
    # WebFetch) and `recommend_ruling` takes `standards` / `standards_searched`.
    arbiter_standards: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    @property
    def publish_to_org(self) -> dict:
        return {"specs": bool(self.publish_specs), "item_digests": bool(self.publish_item_digests),
                "stack_health": bool(self.publish_stack_health)}

    def watcher_opt_in_view(self) -> tuple[bool, str]:
        """`(resolved, source)` for the standing-watcher opt-in at approval (GRPH-2726).

        `source` is `project` when this row sets an override, otherwise `org` — including a
        project with no org, which inherits the same default a new org has (on)."""
        if self.watcher_opt_in_on_approval is not None:
            return bool(self.watcher_opt_in_on_approval), "project"
        session = object_session(self)
        org = session.get(Organization, self.org_id) if session is not None and self.org_id else None
        if org is None:
            return True, "org"
        return bool(org.watcher_opt_in_on_approval), "org"

    @property
    def watcher_opt_in_resolved(self) -> bool:
        return self.watcher_opt_in_view()[0]

    @property
    def watcher_opt_in_on_approval_source(self) -> str:
        return self.watcher_opt_in_view()[1]

    # The credential this project uses for chat, overriding the deployment default (PRD-25).
    # S1 creates the column and never writes it: the resolver honours it so the ordering is
    # under test from the first slice, and S2 adds the surface that sets it.
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True, index=True
    )
    # "The shared key, on a cheaper model" (PRD-25 S2). Without this, wanting a different
    # model meant a second credential row holding the same secret — storing one key twice so
    # that rotating it becomes two edits, one of which gets forgotten.
    model_override: Mapped[str] = mapped_column(String, default="", server_default="")
    # The boot migration has consumed this project's legacy providers blob. The pointer
    # alone cannot say that: removing an override rule is exactly what sets `credential_id`
    # back to None, and a migration whose only idempotency marker is the pointer reads
    # "removed" as "never migrated" — so the next boot re-pointed from the blob that is
    # deliberately still on disk, and the rule the operator deleted resurrected. This flag
    # is written when the pointer is (and by any explicit pointer edit in the console), and
    # it outlives the clear.
    credential_migrated: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # Per-task chat overrides (GRPH-316). Keys are the closed CHAT_ROLES set; a missing
    # key inherits the project's credential. Stored as JSON so a new role is not a
    # migration. Empty dict means every task uses the project pointer.
    chat_roles: Mapped[dict] = mapped_column(JSON, default=dict)
    # Per-job decider pointers (GRPH-P105 S1): `{role: {credential_id, thresholds,
    # abstain_band}}` over memory.decide / grill.classify / delegation.tier. Separate from
    # `chat_roles` because `grill.classify` is also a chat role name. Empty = inherit.
    decider_roles: Mapped[dict] = mapped_column(JSON, default=dict)
    # The decider credential for this project (PRD-45 S2). Overrides the scope default.
    # A System One model that returns calibrated probabilities; used for memory adjudication.
    decider_credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True, index=True
    )
    # Memory auto-triage (AL-227): let the AL-151 scorer ACT on agent candidates
    # instead of only advising, so the review queue stays small. Every auto-action
    # is audited and undoable.
    #
    # `write_mode` (AL-280) decides what happens to a NOVEL agent write:
    #   review  — stays a candidate until a human publishes it (the AL-49 boundary)
    #   auto    — publishes only when strongly corroborated (>= _AUTO_ACCEPT_MIN)
    #   trusted — publishes on write, so the agent can read back what it wrote
    # It replaced the `memory_auto_accept` boolean, which never auto-accepted
    # anything novel and so read as a broken setting rather than a strict one.
    #
    # `auto_reject` (on) is ORTHOGONAL to the mode and vetoes in all three: dedup
    # is worth keeping without a human, and `trusted` without it would accumulate
    # restatements of one fact. `llm_judge` (off) swaps the offline similarity
    # scorer for an LLM assessment.
    memory_write_mode: Mapped[str] = mapped_column(
        String, default="review", server_default="review", nullable=False
    )
    memory_auto_reject: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    memory_llm_judge: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # Days a candidate nothing has repeated survives before `age_state` reads it `expired`
    # (GRPH-1212). 45 is the platform default, so existing projects behave as before.
    memory_candidate_expiry_days: Mapped[int] = mapped_column(
        Integer, default=45, server_default="45", nullable=False
    )
    # Flag a published shard in the stale queue when the code its item cited changed after
    # publish (GRPH-1213). On by default; `gone` is flagged either way.
    memory_flag_on_code_change: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    # Shard classes a human must publish (GRPH-1214): a candidate of one of these is never
    # auto- or trusted-published, whatever its confidence. Auto-reject still applies.
    memory_human_review_classes: Mapped[list] = mapped_column(
        JSON, default=lambda: ["principle"], server_default='["principle"]', nullable=False
    )
    # The fleet's hard constraints (PRD-37 D4): `{local_only, reviewer_cross_vendor,
    # allowed_harnesses}`. A FILTER the supervisor applies before any preference is scored, so
    # a strong taste cannot outvote a rule. NULL is no constraint — the resolver reads absence
    # as "nothing removed", and says so. Read by the server for one key only —
    # `cluster_ceiling`, which caps `claim_cluster` (GRPH-948); the rest travels in
    # `fleet_status` and the brief for the supervisor that holds the matrix.
    fleet_policy: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # GRPH-3052. The repository has no CI, so `suite_green` would never arrive: a reviewer runs
    # `test_command` itself and records the run. `{test_command, set_by, set_at, reason}`;
    # NULL is a repository WITH CI. Written only by `rule_toggles.set_no_ci`, a signed-in
    # project admin's call — never an API key, never the pull request.
    no_ci: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # May an agent operate this project's QUALITY gates (AL-282 / PRD-14 D2)? Off by
    # default: it moves the AL-49 boundary, so it is the owner's decision, not a default.
    # It never reaches an AUTHORITY gate — credential minting, retag, org/tenant — which
    # stays human in every configuration (see tests/test_authority_gates.py).
    agent_adjudication: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # DANGER MODE (GRPH-380). May an agent sign off work it built itself? Off by default,
    # because with it on the review gate is the honour system.
    #
    # It exists for one real configuration: a SOLO all-in-one agent, which now files into the
    # review pool like everything else and would otherwise find only its own work there and
    # stall. The gate still refuses whenever an independent agent exists to do the review —
    # an escape hatch usable while a reviewer is available is just the gate turned off — so
    # this permits self-review only where the alternative is no review at all.
    #
    # Nothing else relaxes: adversarial evidence is still required at effort >= 3, and
    # `reviewed_by == built_by` stays on the row as the permanent evidence that it happened.
    allow_self_review: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    embed_model: Mapped[str] = mapped_column(String, default="stub-384")
    # The branch a release is cut from (PRD-P57 D1/D7): ONE literal ref, set on this box.
    # NULL is unmeasured, and unmeasured means the merge rule is not installed — nothing
    # infers `main`, the remote's default, or `gitops_base_branch`. Deliberately not a
    # gitops column: a linked box can still set it locally, and the gitops contract is
    # untouched. Written only through services/projects.set_release_ref.
    release_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    # Archived (GRPH-1955): a soft, reversible put-away — set and cleared only by a person
    # through POST /projects/{id}/archive|unarchive. NULL is live. An archived project keeps
    # its tag (a retired tag is never reclaimed), items, events and history, readable by id;
    # it leaves the default project lists and refuses work writes (projects.refuse_if_archived).
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    archived_reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    archived_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # Hosted SaaS only (AL-74): the owning organization. NULL on self-host, where
    # the org layer is inert. In hosted mode authz additionally requires the caller
    # to belong to this org, so a project never leaks outside its tenant.
    org_id: Mapped[str | None] = mapped_column(ForeignKey("organizations.id"), nullable=True, index=True)

    # Gitops overlay. Not part of ProjectOut. NULL = inherit (or unmeasured with no org).
    # Boolean is three-state: NULL is not false.
    gitops_base_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_no_push_to_base: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    gitops_branch_name_pattern: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_pr_title_pattern: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_reviewer_bar: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_version_scheme: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_release_defined_in: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_merge_method: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_model: Mapped[str | None] = mapped_column(String, nullable=True)

    memberships: Mapped[list[Membership]] = relationship(back_populates="project")


class Organization(Base):
    """A hosted-SaaS tenant (AL-74). Self-host never creates these; the org layer
    is gated by HOSTED_MODE and invisible to self-hosted deployments."""

    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    plan: Mapped[str] = mapped_column(String, default="free")  # free | pro | team (AL-75)
    stripe_customer_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Who founded this org (PRD-21 D8.2). Recorded here rather than inferred from an
    # `owner` seat, because the seat is now demotable: **who created the org is a durable
    # fact, who administers it is a mutable role.** Conflating the two is what made the
    # role immutable in the first place. Nullable for orgs that predate the column.
    created_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    # Gitops house process. Not part of ProjectOut. NULL = unmeasured. Boolean is three-state.
    gitops_base_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_no_push_to_base: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    gitops_branch_name_pattern: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_pr_title_pattern: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_reviewer_bar: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_version_scheme: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_release_defined_in: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_merge_method: Mapped[str | None] = mapped_column(String, nullable=True)
    gitops_model: Mapped[str | None] = mapped_column(String, nullable=True)

    # PRD-38 D13: this org contributes weekly cell aggregates to the platform average, and
    # in exchange may see it. Default false and it stays false until someone in the org says
    # otherwise — an overlay worth having is not worth taking. Never raw rows: only rollups
    # leave the tenancy, and turning this off recomputes the cells the org was in.
    telemetry_share: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    # PRD-43 D8: the public host label for this org ({org_host}.graphban.dev).
    # Random until claimed (free/pro); enterprise may choose a custom slug.
    public_host: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    public_host_custom: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # PRD-43 D4: org-wide default for new projects when "Turn on feedback for all" is used.
    feedback_default_on: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # Publish destination the org admin saves (GRPH-1761). The console stores these two
    # strings and never reaches into a box. Empty is unconfigured — there is no default
    # remote or branch. A box pulls them; it does not invent `main`.
    publish_repo_url: Mapped[str] = mapped_column(
        String(1024), default="", server_default="", nullable=False)
    publish_branch: Mapped[str] = mapped_column(
        String(255), default="", server_default="", nullable=False)
    # GRPH-P104 S1: the ONE org-wide setting for who may accept an incoming PRD link. False
    # (the default) means a person with write access to the receiving project; True lets a
    # receiving agent accept too.
    prd_link_accept_agents: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # GRPH-P104 S5: hours a pending link request, an unanswered question or an undecided
    # suggested_item may sit before the oversight view flags it and the alert path raises it.
    prd_link_stale_hours: Mapped[int] = mapped_column(
        Integer, default=72, server_default="72", nullable=False
    )
    # GRPH-2726: approved PRDs start opted in to the standing watcher unless an org
    # owner/admin turns this off. A project inherits it until it sets its own override.
    watcher_opt_in_on_approval: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )


class SlugRedirect(Base):
    """PRD-43 D8: upgrade 301 redirect aliases.

    When an org upgrades from free→pro (claims a path id) or pro→enterprise (claims
    {org_slug}), the OLD host stays owned as a redirect: https://{old}.graphban.dev/{path}
    301s to https://{new}.graphban.dev/{path}. The old slug is never released from UNIQUE.
    """

    __tablename__ = "slug_redirects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(
        ForeignKey("organizations.id"), nullable=False, index=True
    )
    old_host: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    new_host: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


class OrgMembership(Base):
    """A user's seat in an organization (hosted-only, AL-74)."""

    __tablename__ = "org_memberships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String, default="member")  # owner | admin | member
    # The handle this user goes by inside this org (GRPH-1787); backfilled from the account
    # handle. A `before_insert` hook fills it from the user when a caller leaves it unset.
    handle: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("org_id", "user_id", name="uq_org_membership"),
        UniqueConstraint("org_id", "handle", name="uq_org_membership_handle"),
    )


@event.listens_for(OrgMembership, "before_insert")
def _default_membership_handle(mapper, connection, target) -> None:
    if not target.handle:
        target.handle = connection.execute(
            select(User.__table__.c.handle).where(User.__table__.c.id == target.user_id)
        ).scalar_one()


class HandleHold(Base):
    """A released handle reserved in one org for 30 days (GRPH-1787), cloud only."""

    __tablename__ = "handle_holds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"))
    handle: Mapped[str] = mapped_column(String)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_handle_holds_org_handle", "org_id", "handle"),)


class OrgRequest(Base):
    """A user's request to found an ADDITIONAL organization (hosted-only, AL-92).

    Every account gets one org for free; founding another is privileged. A user asks
    here, an operator approves or denies, and an approved request grants exactly ONE
    additional org — ``consumed`` flips when it's spent, so approval can't be reused.
    A standing (unlimited) entitlement comes from the plan instead
    (``Plan.may_found_additional_orgs``, carried by the enterprise tier)."""

    __tablename__ = "org_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # oreq_...
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    company: Mapped[str] = mapped_column(String, default="")
    status: Mapped[str] = mapped_column(String, default="pending", index=True)  # pending|approved|denied
    consumed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decision_note: Mapped[str] = mapped_column(String, default="")


class OrgUsage(Base):
    """Per-org, per-month usage counter for plan enforcement (hosted-only, AL-75).

    Only the metered MCP-call count lives here; project/seat/shard usage is derived
    by counting rows on demand. Keyed by (org_id, period) where period is 'YYYY-MM'
    (UTC), so each month starts fresh — no reset job needed."""

    __tablename__ = "org_usage"

    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), primary_key=True)
    period: Mapped[str] = mapped_column(String, primary_key=True)  # 'YYYY-MM' (UTC)
    mcp_calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class OrgInvite(Base):
    """A pending invitation, of one of two kinds (hosted-only, AL-74b / AL-91).

    - ``kind="org"`` — seats the invitee in an EXISTING org (``org_id`` set). Created
      by an org owner/admin.
    - ``kind="platform"`` — authorizes a brand-new account to sign up and found its
      OWN org (``org_id`` NULL, since that org doesn't exist yet). Created by a
      platform operator; may carry a ``plan`` to pre-assign to the org they found.

    Both share one pipeline: the unguessable ``token`` addresses the accept link,
    ``status`` moves pending → accepted or revoked, and an invite past ``expires_at``
    is refused even while still ``pending``. Rows are kept after acceptance for
    provenance."""

    __tablename__ = "org_invites"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # inv_...
    kind: Mapped[str] = mapped_column(String, default="org", index=True)  # org | platform
    # NULL for a platform invite — the org is founded on accept.
    org_id: Mapped[str | None] = mapped_column(ForeignKey("organizations.id"), nullable=True, index=True)
    email: Mapped[str] = mapped_column(String, index=True)  # invitee (may not have an account yet)
    role: Mapped[str] = mapped_column(String, default="member")  # admin | member (never owner)
    # Platform invites only: plan to stamp on the org the invitee founds (e.g. seed a
    # design partner straight onto `team`). NULL = the default free plan.
    plan: Mapped[str | None] = mapped_column(String, nullable=True)
    token: Mapped[str] = mapped_column(String, unique=True, index=True)
    invited_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String, default="pending", index=True)  # pending|accepted|revoked
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class PasswordReset(Base):
    """A single-use link back into an account whose password is forgotten (GRPH-359).

    Modelled on `OrgInvite` — a token, an expiry, and a terminal state — with one deliberate
    difference: **the token is stored HASHED.** An invite token addresses a pending offer; a
    reset token IS a credential for an existing account, so a database read, a backup, or a
    log line containing this row must not yield a working link. `token_hash` is what the
    lookup keys on, and the plaintext exists only in the email.

    `used_at` is what makes it single-use, and it is set on SUCCESS rather than on first
    sight, so a link is not burned by a request that failed validation.
    """

    __tablename__ = "password_resets"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # pwr_...
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # sha256 of the emailed token. Unique so a collision is a database error rather than an
    # ambiguous lookup that silently resets the wrong account.
    token_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What asked for it. Not used for a decision — kept so an operator investigating "who
    # requested resets for this account" has an answer that is not just a timestamp.
    requested_ip: Mapped[str] = mapped_column(String, default="")


class CliPair(Base):
    """A device-code sign-in for the CLI (GRPH-1366).

    `gban login --pair` creates a row and prints `user_code`; a signed-in human types that code
    into the quick-start dialog, which sets `approved_user_id` to THEIR session's user. The CLI
    polls with `device_code` (stored only as a hash, and never shown to the browser) and is
    handed a token pair for `approved_user_id` and nobody else. `used_at` makes it single-use.
    """

    __tablename__ = "cli_pairs"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # clp_...
    device_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    user_code: Mapped[str] = mapped_column(String, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The approver's `User.token_version` at approval: a later sign-out-everywhere, password
    # change or reset bumps it, and redeem then refuses the pairing.
    approved_token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                                                        nullable=False)


class Machine(Base):
    """A dev machine that ran `gban setup` / `gban doctor` and reported (GRPH-1442).

    Keyed by `(user_id, machine_id)`: `machine_id` is the random id `gban` keeps in its home
    directory, so wiping that directory is a NEW machine, and two machines sharing a `label`
    stay separate (the label is display-only and never merges entries). `projects` maps a
    project id to its latest report there: `{state: clean|failed, fails, failing: [...], at}`.
    Only a report with no FAIL line counts as `clean`; a delivery that never arrived leaves no
    row at all.
    """

    __tablename__ = "machines"
    __table_args__ = (UniqueConstraint("user_id", "machine_id", name="uq_machines_user_machine"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)  # mch_...
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    machine_id: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String, default="")
    os: Mapped[str] = mapped_column(String, default="")
    gban_version: Mapped[str] = mapped_column(String, default="")
    gbfleet_version: Mapped[str] = mapped_column(String, default="")
    # Each row is one roster harness. The last test the box holds (GRPH-2761) is
    # `test_state`, `tested_at` and `last_available_at` on that row. JSON only: no new
    # column, and a row with no dated test is not `available`.
    harnesses: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # The harness bridge token `gban` read from `harness.json` (GRPH-2084), kept only from a
    # same-host report and only as `secrets.encrypt` output. Never returned by any read.
    bridge_token: Mapped[str] = mapped_column(String, default="", server_default="")
    projects: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    state: Mapped[str] = mapped_column(String, default="clean")  # clean | failed, of the latest report
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    first_reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Session(Base):
    """One sign-in (GRPH-P137 Sessions, migration 0299).

    Every `gban login` (password or `--pair`) and every browser sign-in writes one row. The
    refresh token carries its id (`sid`), so a refresh of a revoked session is refused, and
    `gban logout` / Settings' Sign out revoke exactly one session while `User.token_version`
    stays the sign-out-everywhere lever (bumping it revokes every row here).

    `machine_id` is the random id `gban` keeps in its home directory — the same value
    `Machine` is keyed by — stored as the plain id, NOT a FK: a sign-in may precede the
    machine's first report, and removing a machine row must not erase where a sign-in
    happened. `label` is the display name captured at sign-in (the hostname for a CLI).

    The idle window is the refresh lifetime (`settings.refresh_token_days`), counted from
    the last activity by the session OR by any live key it owns (`ApiKey.session_id`), so a
    drain that runs every day keeps its session alive without a `gban` command.
    """

    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # ses_...
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String)  # cli | browser
    machine_id: Mapped[str | None] = mapped_column(String, nullable=True)
    label: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Membership(Base):
    __tablename__ = "memberships"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    role: Mapped[str] = mapped_column(String, default="member")  # owner/admin/member
    access: Mapped[str] = mapped_column(String, default="read")  # write/read/none
    # Where this row came from: `direct` (a human granted it) or `team` (a grant wrote it).
    #
    # **Authorization never reads this — it reads `access`.** `origin` exists only so D8
    # can refuse a direct edit on a derived row, and so revocation knows what it may
    # recompute. Keeping it out of every permission decision is what holds this feature
    # to being administrative rather than a change to the hottest path in the app.
    origin: Mapped[str] = mapped_column(String, default="direct", server_default="direct")

    user: Mapped[User] = relationship(back_populates="memberships")
    project: Mapped[Project] = relationship(back_populates="memberships")

    # One row per (user, project). PRD-21 AC 9e, and the backstop that makes a racing
    # `teams.recompute` fail loudly instead of writing a second row: a duplicate is not
    # merely untidy, because `db.scalar` returns whichever row it finds first and a
    # revocation that recomputes the wrong one leaves access behind.
    __table_args__ = (
        UniqueConstraint("user_id", "project_id", name="uq_membership_user_project"),
    )


class Team(Base):
    """A named group inside an org whose grants write project access in bulk (PRD-21 D5).

    Teams are **additive** to the two tiers that already exist: `OrgMembership`
    (owner > admin > member) still governs the org, `Membership` still governs a project,
    and a team is the instrument that writes the second in bulk.
    """

    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # tm_...
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_team_name"),)


class TeamMember(Base):
    """Who is in a team. Membership here grants nothing by itself — the team's *grants*
    are what write access, and they write it as real `Membership` rows."""

    __tablename__ = "team_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("team_id", "user_id", name="uq_team_member"),)


class TeamGrant(Base):
    """A team's access to one project — the unit of access administration.

    A grant **materializes**: creating or changing one writes `Membership` rows rather
    than adding a resolution step to `can_read` / `can_write`. Those two are the hottest
    authorization path in the application and every route depends on them; resolving team
    closure at read time would change the risk profile of the whole app for a feature that
    is fundamentally administrative. Materialized, the blast radius is one sync function
    with a test suite, and every existing authz test keeps its meaning.
    """

    __tablename__ = "team_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    access: Mapped[str] = mapped_column(String, default="read")  # write | read
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("team_id", "project_id", name="uq_team_grant"),)


#: A filed item the linking project took back before the linked project claimed
#: it (GRPH-2578). A tag, not a status: that project never sets status. Claim
#: skips a row that carries it. Missing means not withdrawn.
LINK_WITHDRAWN_TAG = "link:withdrawn"

#: A person or a planner asks for a fix to be cherry-picked onto the long-lived
#: `stable` branch (GRPH-2622). A builder does not set this. The `backport`
#: column tracks whether that cherry-pick has landed; the tag is the request.
BACKPORT_TAG = "backport: stable"
BACKPORT_STATES = ("marked", "pending", "on_stable", "conflict")


class Item(Base):
    __tablename__ = "items"

    # FROZEN at issue time and never rewritten — identity, not display (PRD-13). The key
    # a human sees is rendered from the project's current tag + `number`; retagging a
    # project must not move this or any of the eleven other columns that reference it.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    # Per-project, per-kind sequence. Unique within the project, so two projects can both
    # have a number 235 — which is exactly what the old global counter prevented.
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String, default="backlog")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    touchpoints: Mapped[list] = mapped_column(JSON, default=list)  # files/globs/modules the item affects
    #: The one area of the project this item belongs to (GRPH-3486), by name. Suggested from the
    #: touchpoints until a person or planner chooses (`area_chosen`); a removed area stays here.
    area: Mapped[str | None] = mapped_column(String, nullable=True)
    #: True once a person or planner set or cleared `area`; a later touchpoint change never
    #: overwrites a chosen area.
    area_chosen: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    #: Where this item's work LANDS: `repo` (files in a worktree) or `deploy` (a running
    #: system — a hosted platform, a live database, a secret store). GRPH-832.
    #:
    #: Beside `touchpoints` because it is the same declaration one level up: touchpoints say
    #: WHICH files, this says whether files are the whole of it. A `deploy` item is refused to
    #: every seat — no delegation, no divvy — and only a signed-in person can set or clear it,
    #: which is enforced by which ROUTE carries the field rather than by a check: the REST
    #: patch takes a bearer JWT and no agent credential reaches it.
    reach: Mapped[str] = mapped_column(String, default="repo", server_default="repo")
    #: A planner's recorded acknowledgement that this item's prose reads like deployment work
    #: but the work is confined to the worktree (GRPH-2727). `{by, reason, at}` — attributed,
    #: so a later delegation can say WHOSE acknowledgement it used. NULL means nobody has
    #: acknowledged it. Unlike `Delegation.reach_acknowledged`, which lasts for one delegation,
    #: this lives on the item and `_refuse_by_reach` honours it for every later delegation.
    #: Editing the item's description clears it, so changed text is judged again. It never
    #: overrides a `reach=deploy` declaration: that refusal comes first and is a person's.
    reach_ack: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: WHICH repository this item builds in (GRPH-2690, P127 "Several repositories per
    #: project"), normalized like `Project.repo_url` (`github.com/acme/api`). NULL builds in
    #: the project's first repository (`items.item_repo`), so every row that predates the
    #: column keeps building where it always did. A drain claims only its own repository's.
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    #: What KIND of change this is: `feature`, `fix`, `chore`, or empty = NOT RECORDED
    #: (GRPH-1358), so a release can say which of its changes are new features. Empty is not
    #: "not a feature": rows that predate the column stay empty, because guessing would put a
    #: confident wrong answer in the release notes. Values: `services/items.py:KINDS`.
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    #: True on a task that was past `backlog` when the "type before `next`" rule shipped
    #: (GRPH-3485, migration `0365`): it may be in `next` with no type. Never set on a task
    #: filed after that, so a new task with no type is held to the rule from `blocked` too.
    kind_exempt: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    effort: Mapped[int] = mapped_column(Integer, default=0)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    blocker: Mapped[str] = mapped_column(String, default="")
    date: Mapped[str] = mapped_column(String, default="")  # display date from design
    reporter: Mapped[dict] = mapped_column(JSON, default=dict)
    pr: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    github_url: Mapped[str] = mapped_column(String, default="")  # linked issue/PR
    # Proof-on-done (AL-53): receipts that match evidence to the completion claim —
    # a list of {kind: test|url|screenshot|health|note, detail, url}.
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    # Assignment / agent claiming (feature A).
    assignee: Mapped[str] = mapped_column(String, default="")  # durable owner (human or agent)
    # WHO MADE IT. Written when the item is claimed and never cleared — distinct from
    # `claimed_by`, which is the LEASE and is correctly released by End wave, bounce and the
    # stale-lease sweep.
    #
    # They were one column, and that is how two defects happened: `sign_off` cleared it and the
    # audit trail went with it (GRPH-376), and End wave cleared it on items still in REVIEW, so
    # `independent(reviewer, None)` read "nothing to be independent of" and an agent could sign
    # off its own work (GRPH-377). One column carrying two meanings; releasing one destroyed
    # the other.
    built_by: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    claimed_by: Mapped[str | None] = mapped_column(String, nullable=True)  # agent holding the lease
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # --- the review handoff (PRD-17 D3) ---
    # Where the work landed. Travels to the reviewer, who otherwise cannot see the diff:
    # each worker edits in its own worktree, so "look at the branch" is the only handoff
    # that works across processes on different machines.
    branch: Mapped[str] = mapped_column(String, default="")
    # The agent that signed off. THE load-bearing invariant of PRD-17 is that this is never
    # equal to `claimed_by` — an agent cannot pass its own work. Kept as data rather than
    # inferred from the event log so the assertion at sign-off is a column comparison.
    reviewed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # The signer's declared `{tier, vendor, model}` at sign-off (GRPH-945). Copied, not joined:
    # an agent row's capabilities can change or the row can go, and what the item has to say is
    # what reviewed it THEN — a cheap-on-cheap sign-off must stay distinguishable afterwards.
    reviewed_by_capabilities: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # THE IN-FLIGHT HOLD, which is a different fact from the verdict above and now has its own
    # columns (GRPH-395). `claim_review` used to lease by writing `reviewed_by` — one column
    # meaning both "somebody is reviewing this" and "somebody signed this off" — and nothing
    # ever cleared the first meaning: no expiry, no sweep, and `release_item` refuses a
    # reviewer because a reviewer holds no `claimed_by`. A reviewer that died kept the item out
    # of every other reviewer's candidate list permanently, while it sat in `review` looking
    # like ordinary queued work.
    #
    # This lease expires like the others. A NULL `review_claimed_at` beside a set
    # `review_claimed_by` reads as ALREADY EXPIRED, which is what the 0071 backfill relies on
    # to free every item the old behaviour stranded.
    review_claimed_by: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    review_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                               nullable=True)
    # HOW MANY TIMES the review has been taken without a verdict (GRPH-771). A loop that
    # re-takes an item every time its hold lapses looks, on any single read, exactly like a
    # reviewer who started a moment ago — "taken 7 times, no verdict" is the sentence that
    # separates them. Cleared at sign-off and at bounce: a verdict is the thing it counts the
    # absence of.
    review_takes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0",
                                              default=0)
    # A bounced item goes back to its AUTHOR first (PRD-17 D-f): the agent that wrote it has
    # the context, and letting the fleet re-divvy it immediately would hand a stranger a
    # half-finished change plus a review comment about code they have never seen.
    bounce_pinned_to: Mapped[str | None] = mapped_column(String, nullable=True)
    # When the pin lapses. A pin without an expiry is a permanent assignment to an agent
    # that may already be dead, which is the queue silently losing an item.
    bounce_pinned_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # WHY it came back (GRPH-378). `bounce` has always REQUIRED a reason and then dropped it:
    # no column held it, the event meta carried only the principal, and the author was handed
    # the item back with nothing to act on — the exact failure the requirement exists to
    # prevent. Kept after the pin lapses and after the next sign-off: "this was bounced once,
    # and here is what for" is history worth having, and clearing it would leave the author
    # reading a blank field for the one question they need answered.
    bounce_reason: Mapped[str] = mapped_column(String, default="")
    # The reviewer's recorded KIND for the last bounce (GRPH-2369, P121 "Bounce kind"):
    # `defect` (the work was wrong — risk class high) or `record` (the record was incomplete —
    # standard). NULL when the reviewer named none, and NULL stays unknown: the review gate rows
    # leave such a bounce out rather than guess its class from the reason text.
    bounce_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    # Who sent this item back the last time (GRPH-3544): `{"kind": "reviewer" | "program",
    # "agent": <agent id or null>}`. A reviewer's bounce names its agent; a delivery bounce or
    # a server return (red CI, conflict, gone branch) is `program`. NULL means never returned,
    # or returned before this column existed: unknown, not "nobody".
    bounced_by: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # The API key each author registered on (GRPH-P168 / GRPH-3501): `{author: key_id or null}`.
    # Kept on the item so the review-key check still works after the key is renewed or revoked,
    # or the agent row is gone. NULL means nobody recorded a key: never read that as a
    # different key. A recorded `null` value is the same third answer for that author.
    author_keys: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # Spec traceability (feature D): the PRD + section this item implements.
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The project's maintenance line this item belongs to (GRPH-1681). Holds the line's
    # FROZEN id, never a rendering, like `prd_id`. Mutually exclusive with `prd_id`. Only
    # a `fix` may carry it, or a `chore` filed through a project link: `check_line`.
    line_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Filed through a project link (GRPH-2577). All four stay null on an item that was
    # not: omitting the object is "not filed through a link", and a null object on every
    # row would say the same thing. `filed_by_agent_id` and `filed_waiting_item_id` are
    # null when that fact was absent, which a read says in words.
    filed_from_project_id: Mapped[str | None] = mapped_column(String, nullable=True)
    filed_by_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    filed_by_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    filed_waiting_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # `security` or empty (GRPH-1683); only a fix carries it.
    severity: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    prd_section: Mapped[str] = mapped_column(String, default="")
    # The section text AS IT WAS when this item was decomposed out of it (GRPH-360).
    #
    # `description` already carries a copy of that text, but a copy cannot answer "has the
    # source moved" — it can only be compared against the PRD by a human reading both. On
    # PRD-17, nine of eleven items had drifted from the approved body and `prd_coverage`
    # still read 100%, because it matches items to sections BY NAME and so measures
    # existence rather than agreement.
    #
    # Empty means "never fingerprinted", which is every item created before this column and
    # every item made by hand. Those are reported as UNKNOWN, never as clean — an item whose
    # source might have moved and an item whose source demonstrably has not are different
    # answers, and collapsing them is how this defect stayed invisible in the first place.
    # The commit an adapter last OBSERVED for this item, written whether its run passed or
    # failed (GRPH-555). The completion gate compares an attestation's commit against this,
    # so a receipt that has been overtaken by a later push stops opening the gate.
    #
    # Empty means nobody has reported one. That is the truthful state for an install with no
    # such adapter, and the gate falls back to the weaker "was this ever attested" there —
    # see `items.update_item`, where the choice is argued.
    head_commit: Mapped[str] = mapped_column(String, default="", server_default="",
                                             nullable=False)
    # When a PR was FIRST linked to this item (GRPH-567). The completion gate refuses `done`
    # for a short interval afterwards, so CI has time to run and an outcome cannot be
    # recorded before the run it rests on exists.
    #
    # First link wins and is never rewritten: re-posting the same URL must not restart the
    # clock, or the cooldown is escaped by the cheapest possible action. NULL means no PR has
    # been linked, and such an item is not delayed at all.
    pr_linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                          nullable=True, default=None)
    prd_section_hash: Mapped[str] = mapped_column(String, default="")
    # Set when a human decides a divergence is intentional (the item was narrowed after a
    # spike, retitled, annotated with findings). Holds the hash that was acknowledged, so a
    # LATER edit to the same section flags again rather than staying silent forever.
    prd_section_ack: Mapped[str] = mapped_column(String, default="")
    # When this item was attached to that PRD (GRPH-243). `created_at` cannot answer it:
    # an item raised months earlier and linked after approval is scope ADDED, and reading
    # its creation time would file it as original scope — under-reporting exactly the
    # growth this feature exists to surface. NULL means the link predates this column;
    # scope-drift falls back to `created_at` and reports how many it had to infer, rather
    # than backfilling a timestamp nobody recorded.
    prd_linked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The governing baseline version when work on this item STARTED — stamped at claim,
    # or at the move to `in_progress` for work that never took a lease (GRPH-242). If the
    # PRD has rebaselined since, this item is being built against superseded intent, and
    # that is a derived fact rather than a notification: it does not stop being true
    # because someone dismissed it. NULL means work started before this was recorded, and
    # no claim about which intent it targeted can honestly be made.
    baseline_at_claim: Mapped[str | None] = mapped_column(String, nullable=True)
    # The contract versions this item's work started against (GRPH-2580). Null
    # means it did not start against a contract: a first version published later
    # is not a change of something this item started on. A map of link id to
    # {spec_id, version, content_hash}, written once and never overwritten.
    contract_at_start: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # What the holder has acknowledged, per link id: the contract's content hash,
    # or "" when the contract was gone and that absence was acknowledged. Null
    # means nobody has acknowledged a contract change. A later version, a new
    # hash, flags again.
    contract_ack: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Fidelity (AL-68): `low` = specifiable in words now; `high` = needs a prototype
    # to answer (the grill → prototype → grill handoff). Routes prototype-first work.
    fidelity: Mapped[str] = mapped_column(String, default="low")  # low | high
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    # When the item last ARRIVED at `done` (GRPH-1134 / PRD-60 D2), for "done in the last N
    # days" windows and auto-hide. `updated_at` cannot answer it: retitling a finished item
    # bumps it. NULL whenever the status is not `done`. Written by `_stamp_done_at` below,
    # never by hand. Migration 0145 backfilled rows that were already done.
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A structured decision wait (GRPH-1137 / PRD-60 D7): `{question, options, answer, notify}`
    # on a `wait:decision` item. NULL on every other item. `answer` is written once by
    # `waits.answer_wait`; `notify` names the live holders to tell, `notified` those told.
    decision: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Closed WITHOUT delivering anything (GRPH-1671): `{kind, of, reason, by, at}`, where
    # `kind` is `duplicate` or `superseded` and `of` is the item (or, for superseded, the PRD)
    # that carries the work instead. NULL on every item that was not closed this way. Written
    # only by `items.resolve_item`, cleared when the item leaves `done`. A resolved item is
    # `done` but never `delivered` — see the property below.
    resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Hide this blocker from triage until then (GRPH-1137). NULL = not snoozed.
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Cherry-pick of this item onto `stable` (GRPH-2622). NULL means it is not a
    # backport. The tag without a column is "marked, not started". A missing or
    # unknown state is `marked`, and `on_stable` is true only for that exact state,
    # so an empty column never reads as the fix having reached stable.
    backport: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    @property
    def backport_public(self) -> dict | None:
        """What the board reads. None when this item is not a backport.

        `on_stable` is a separate boolean from `state` so a client that only
        checks the boolean cannot treat a missing column as landed.
        """
        raw = self.backport if isinstance(self.backport, dict) else None
        tagged = BACKPORT_TAG in (self.tags or [])
        if raw is None and not tagged:
            return None
        state = str((raw or {}).get("state") or "")
        if state not in BACKPORT_STATES:
            state = "marked"

        def _text(key: str) -> str:
            value = (raw or {}).get(key)
            return value if isinstance(value, str) else ""

        return {
            "target": "stable",
            "state": state,
            "on_stable": state == "on_stable",
            "pr": _text("pr"),
            "main_commit": _text("main_commit"),
            "stable_commit": _text("stable_commit"),
            "branch": _text("branch"),
            "needs_signoff": bool((raw or {}).get("needs_signoff")),
        }

    @property
    def delivered(self) -> bool:
        """`done` AND carrying work (GRPH-1671). An item closed as a duplicate or as
        superseded is `done` so it leaves the board, but it delivered nothing: the item its
        `resolution` points at carries the delivery. Every count of what a PRD section has
        delivered reads this, never `status == "done"` alone.

        A `framing` close (GRPH-2433) is the exception: the item framed a section whose
        work its dependencies built and signed off, so its section IS delivered."""
        if self.status != "done":
            return False
        return not self.resolution or (self.resolution or {}).get("kind") == "framing"

    # The backstop for the mint path (services/items.py): even if minting is bypassed
    # or two agents race, the database refuses a duplicate number within a project.
    __table_args__ = (UniqueConstraint("project_id", "number", name="uq_item_number"),)

    project: Mapped[Project] = relationship()

    @property
    def holder(self) -> dict | None:
        """`{agent, vendor, model}` for whoever holds this item, or None (GRPH-2942).
        `items.holder_identity` decides; a detached item looks nothing up."""
        if not self.claimed_by:
            return None
        from app.services import items

        return items.holder_identity(object_session(self), self)

    @property
    def decision_public(self) -> dict | None:
        """What GET /api/items returns for a decision wait (GRPH-3347, GRPH-3351): asker
        identity, this version's ruling and arbiter tries, and live arbiter status.
        `waits.decision_read` decides."""
        if not self.decision:
            return None
        from app.services import waits

        return waits.decision_read(self)

    @property
    def question_state(self) -> str | None:
        """`checking` | `response_needed` | None (GRPH-P75 D1); `waits.question_state` decides.
        None when detached: serialization must not raise over a field absent on most rows."""
        session = object_session(self)
        if session is None:
            return None
        from app.services import waits

        return waits.question_state(session, self)

    @property
    def key(self) -> str:
        """The user-visible key, rendered from the project's CURRENT tag (PRD-13)."""
        return tagging.render(self.project.tag, "item", self.number)

    @property
    def prd_key(self) -> str | None:
        return _key_of(self, self.prd_id, "prd")

    @property
    def line_key(self) -> str | None:
        return _key_of(self, self.line_id, "line")

    @property
    def filed_from(self) -> dict | None:
        """Provenance of an item filed through a project link, or None.

        None means this item was not filed through a link. A filed item always
        names the linking project. `agent_id` is null when the call had no agent.
        `waiting_item_id` is the waiting item's rendered key, the stored id when
        that item is gone, or null when none was named.
        """
        if not self.filed_from_project_id:
            return None
        waiting = None
        if self.filed_waiting_item_id:
            session = object_session(self)
            other = session.get(Item, self.filed_waiting_item_id) if session is not None else None
            waiting = other.key if other is not None else self.filed_waiting_item_id
        out = {
            "project_id": self.filed_from_project_id,
            "agent_id": self.filed_by_agent_id,
            "key_id": self.filed_by_key_id,
            "waiting_item_id": waiting,
        }
        # Present only when withdrawn. A missing key is "still filed", and a
        # false on every other row would read as a check that did not happen.
        if LINK_WITHDRAWN_TAG in (self.tags or []):
            out["withdrawn"] = True
        return out


@event.listens_for(Item.status, "set", active_history=True)
def _stamp_done_at(item: Item, value, oldvalue, _initiator) -> None:
    """Keep `done_at` in step with `status` on EVERY writer (GRPH-1134).

    An attribute event rather than a line in `update_item`, because status is written in at
    least five places (update_item, sign_off, release_item, gitops, waits) and a
    sixth will be added. A stamp in only one of them would leave items signed off with no
    `done_at`. Re-setting `done` on a done item keeps the original time. Leaving `done` clears
    it, so a reopened item that is finished again gets a new time.
    """
    if value == "done":
        if oldvalue != "done":
            item.done_at = utcnow()
    else:
        item.done_at = None


class FlowStage(Base):
    """One stage an item passed through, from entering it to leaving it (GRPH-2976, P146).

    Written by ONE recorder (`services/flow_stages.record`), reached from a session flush hook
    so every service that changes an item's status or claim lands here without a call of its
    own. An item has at most one open row (`ended_at` NULL) at a time, so its stage times add
    up to its total. `derived` rows were rebuilt from the event log by the backfill, not
    observed live.
    """

    __tablename__ = "flow_stages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # CASCADE: a stage row is a fact about its item and nothing else. Items and projects are
    # deleted by raw statements in several places (request-triage undo, decoy teardown,
    # project delete), and a row left behind would refuse every one of them.
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"),
                                         index=True)
    #: Values: `services/flow_stages.py:STAGES`.
    stage: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    derived: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # Never read. Declared so the unit of work inserts the project and the item before a row
    # the flush hook adds in the SAME flush (an item created and recorded at once): a bare
    # foreign key does not order inserts, and the row would land first and fail its key.
    _item: Mapped[Item] = relationship(Item)
    _project: Mapped[Project] = relationship(Project)


class FlowCiJob(Base):
    """One finished CI job on an item's pull request, with its times (GRPH-2979, P146).

    Written by `services/flow_ci.store` from the CI read `ci_pull` already makes when a head
    reaches a verdict, so no poll is added per item. `queued_at` is when the job asked for a
    runner (the Actions route carries it; a check-run does not), `started_at` when a runner
    took it and `completed_at` when it finished. A missing time is stored as NULL and the
    job's run reads as not measured, never as zero. CI overlaps review, so these rows are
    never part of the stage record's total.
    """

    __tablename__ = "flow_ci_jobs"
    __table_args__ = (UniqueConstraint("item_id", "head_commit", "job_key",
                                       name="uq_flow_ci_jobs_item_commit_job"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # CASCADE for the same reason as `flow_stages`: a timing is a fact about its item only.
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"),
                                         index=True)
    head_commit: Mapped[str] = mapped_column(String)
    #: The run the job belongs to: the workflow run id and attempt on the Actions route, the
    #: check suite id on the check-runs route, else the commit. Jobs of one run share it.
    run_key: Mapped[str] = mapped_column(String)
    #: The job's own id from the forge, so a second read of the same head stores nothing new.
    job_key: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String, default="")
    conclusion: Mapped[str] = mapped_column(String, default="")
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                          nullable=True, index=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ArtifactRecommendation(Base):
    """What a promoted lesson should BECOME (GRPH-307 / PRD-16).

    One row per (tier, scope) rather than per lesson. PRD-16's acceptance is explicit: two
    lessons landing on the same tier and scope produce ONE recommendation, the second
    superseding the first — not two competing creates that a reviewer has to reconcile by
    hand and that would install two files doing the same job.

    `supersedes_id` keeps the earlier one rather than overwriting it, so "this grew from
    three lessons over two weeks" stays readable. Same append-only reasoning as the
    baseline chain: the record of how a decision was reached is the part you cannot
    reconstruct later.
    """

    __tablename__ = "artifact_recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    # fact | rule | hook | skill | agent | allowlist | update | delete
    tier: Mapped[str] = mapped_column(String)
    # What this artifact would OWN — the keyword scope a later lesson matches against to
    # become an `update` rather than a duplicate `create`.
    scope: Mapped[str] = mapped_column(String, default="")
    title: Mapped[str] = mapped_column(String, default="")
    reasoning: Mapped[str] = mapped_column(Text, default="")
    # The shard ids this recommendation rests on. Evidence, not decoration: the drafting
    # step re-renders from the current lesson set and needs to know what that set is.
    lesson_ids: Mapped[list] = mapped_column(JSON, default=list)
    # An `update` verdict names the artifact it would amend. NULL on a create.
    target: Mapped[str | None] = mapped_column(String, nullable=True)
    # queued | approved | rejected | superseded. A reviewed row is never flipped back to
    # queued by a later run — that is why classification skips lessons already carrying one.
    status: Mapped[str] = mapped_column(String, default="queued", index=True)
    supersedes_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    graded_by: Mapped[str] = mapped_column(String, default="", nullable=False)
    # ---- drafting (GRPH-308) ------------------------------------------------------------
    # The artifact ITSELF — the thing someone could install today, not a summary of one.
    draft: Mapped[str] = mapped_column(Text, default="", nullable=False)
    draft_path: Mapped[str] = mapped_column(String, default="", nullable=False)
    # `file_additive` may install on approval; `shared_surgery` never writes. A property of
    # the TARGET, not of the artifact's quality — a perfect edit to AGENTS.md is still an
    # edit to a file other things live in.
    install_class: Mapped[str] = mapped_column(String, default="", nullable=False)
    # sha256 of (statement + evidence): an unchanged lesson set costs zero model calls
    # across runs, which is what makes a scheduled pass affordable to leave switched on.
    draft_hash: Mapped[str] = mapped_column(String, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class ArtifactUsage(Base):
    """That a generated artifact was used, and when (GRPH-309 / PRD-16).

    Only ever written by something that OBSERVED a use — a skill invoked by name, an agent
    spawned, a generated hook reporting its own firing. Never inferred from silence.

    That constraint is the whole design. PRD-16: *"A fabricated signal here deletes working
    hooks."* An artifact that works produces no evidence it works — a rule everyone follows
    is mentioned least of all — so absence of a row here means "not observed", never "not
    used", and the staleness sweep must only ever run against artifacts whose absence of use
    is genuinely observable.
    """

    __tablename__ = "artifact_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recommendation_id: Mapped[int] = mapped_column(Integer, index=True)
    # skill invocation | agent spawn | hook self-report. Named so a later reader can tell
    # a first-party signal from a self-reported one without guessing.
    signal: Mapped[str] = mapped_column(String, default="")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class ArtifactTombstone(Base):
    """A retired artifact, and everything needed to bring it back (GRPH-309 / PRD-16).

    *"Retirement archives with a tombstone recording original path, use count, and a
    one-command restore. Never an unrecoverable delete."*

    The contents are kept in full. A retirement that discarded them would make the decision
    irreversible on the strength of a usage count — and a usage count is exactly the kind of
    evidence that turns out to have been measuring the wrong thing.
    """

    __tablename__ = "artifact_tombstones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recommendation_id: Mapped[int] = mapped_column(Integer, index=True)
    path: Mapped[str] = mapped_column(String, default="")
    contents: Mapped[str] = mapped_column(Text, default="")
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")
    retired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ArtifactInventoryItem(Base):
    """An artifact that EXISTS on disk, whoever wrote it (GRPH-354 / PRD-16).

    `ArtifactRecommendation` holds only what this pipeline generated, so usage telemetry was
    blind to every skill, hook, agent and rule a human wrote by hand — reporting a population
    of zero on an install whose `.claude/` directory was full of them. Those are the artifacts
    actually spending context on every turn.

    Read-only by construction. A row here means "this was seen"; it never authorises writing,
    moving or deleting the file it describes.

    `state` carries the three findings that matter, and they are genuinely different claims:

      present  — the file is there. If it is machine-owned, it still matches what we rendered.
      forked   — machine-owned, and a human has since EDITED it. `install_plan` must refuse to
                 re-render this: updates are full re-renders, so re-rendering silently
                 discards their edit — the exact trust failure propose-only exists to prevent.
      orphaned — inventoried before, absent from the latest scan of the same root. Flagged,
                 never retired: a file missing from one scan may be an unmounted volume, and
                 retiring on that reading deletes working artifacts.
    """

    __tablename__ = "artifact_inventory"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    # The root this file was found under. Kept so a scan of one root can only ever orphan
    # rows from THAT root — scanning `~/.claude` must not mark a `~/work/.cursor` artifact
    # missing merely because this pass never looked there.
    root: Mapped[str] = mapped_column(String, default="", index=True)
    path: Mapped[str] = mapped_column(String, index=True)
    # skill | agent | hook | rule — the same vocabulary artifacts.py classifies into, so a
    # discovered rule is unmeasurable for exactly the reason a generated one is.
    tier: Mapped[str] = mapped_column(String, default="")
    content_hash: Mapped[str] = mapped_column(String, default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    # Set when this file matches a generated artifact's `draft_path`. NULL = human-authored,
    # which is the majority and the whole point of the table.
    recommendation_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    state: Mapped[str] = mapped_column(String, default="present", index=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Enrolment(Base):
    """A SEAT: one role, one project, one session, redeemable once (PRD-19 E1).

    The credential says who you are and what you may never exceed; this says what you ARE, for
    this run. Splitting them is the whole PRD: an MCP client sends one static header, so
    welding the role into it forced a credential per role — and a client that stores one
    config for every agent (Cursor) then cannot run a fleet at all.

    **A seat, not a role.** Two workers need two enrolments. That is not a preference: if
    independence derives from the enrolment, two agents redeeming one code share a session and
    cannot review each other — a wave that looked correctly provisioned would have review
    silently disabled inside it.

    **Single use, and there is deliberately no `max_uses`.** It reads as a harmless
    convenience for restarts and is the same independence bug wearing different clothes. A
    crashed agent is recovered by REISSUE, which mints a fresh seat pointing back at the dead
    one — so the recovery leaves a record instead of erasing the evidence.

    **Not a credential.** It grants a role inside an already-authenticated call and expires in
    half an hour, which is what makes it safe to paste into a prompt — the thing humans were
    going to do with the API key otherwise.
    """

    __tablename__ = "enrolments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # Stored hashed, shown once, exactly like an API key — a seat is short-lived but it is
    # still a bearer token for the minutes it lives.
    code_hash: Mapped[str] = mapped_column(String, index=True)
    # The display fragment, so the Fleet view can name a seat it can no longer show.
    code_prefix: Mapped[str] = mapped_column(String, default="")
    role: Mapped[str] = mapped_column(String)
    wave: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Who issued it. Exactly one of these is set: a human from the Fleet view, or a PLANNER
    # via `mint_enrolment` (E7). Planner-only is the containment — a worker that could mint
    # would build an item, mint itself a reviewer seat, register fresh, and sign its own work
    # past an authorship ban keyed on agent id.
    issued_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    minted_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # A BOUND seat (PRD-36 D1): the item the child will claim at registration, and the
    # delegation that asked for it. NULL on both is today's seat — the child takes work
    # through the divvy. Worker-role only: steering a reviewer to one item is refused.
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True)
    #: The scope this seat was minted for (GRPH-827). NULL is unscoped. Read by every
    #: self-claim path, so a child cannot walk past the wave that provisioned it: the
    #: supervisor's `--prd` bounds what is DELEGATED, and this bounds what the child takes
    #: on its own. Not a ForeignKey, for the reason `Item.prd_id` is not — it holds another
    #: entity's frozen id, and a delete there must not reach into a credential's history.
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The maintenance line this seat was minted for (GRPH-1685). Same role as `prd_id` and
    #: exclusive with it: a seat has at most one scope. NULL is not line-scoped.
    line_id: Mapped[str | None] = mapped_column(String, nullable=True)
    delegation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: A REVIEW-ONLY seat (GRPH-988): may hold review work, may never take build work. Not a
    #: role — `reviewer` merged into `worker` in S3 (PRD-39) and a worker both builds and
    #: reviews, so the distinction this carries is about ONE POWER, not about a job title.
    #: A supervisor told to build nothing (`--max-workers 0`) mints these for the children it
    #: spawns to drain the review queue; before this, those children held plain worker seats
    #: and the first one that called `claim_next` built an item its own wave was forbidden to
    #: build. False is the default and what every seat minted before this column was.
    review_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                              nullable=False)
    #: A BOUND-ONLY seat (GRPH-1089). Opt-in. Once the item this seat is bound to has left
    #: `in_progress`, `claim_review` and `claim_next` refuse and name that item. False — the
    #: default, and every seat minted before this column — keeps today's behaviour: a bound
    #: child finishes its item and then reviews other agents' work. `gbfleet until` does not
    #: set it, because a wave relies on that review. Mutually exclusive with `review_only`,
    #: and meaningless without `item_id`; both combinations are refused at mint.
    bound_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                             nullable=False)
    #: The BATCH this seat belongs to (GRPH-2495): the id of the batch's first seat, the one
    #: bound to the seed item. NULL on the seed itself and on every seat that is not a batch
    #: mate. A batch is one worker redeeming several bound seats, so its agent rows are ONE
    #: process: `fleet.independent` answers False for two agents whose seats share a batch,
    #: without either declaring a parent. Written by the server from `delegate(batch_of=)`.
    batch_of: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    #: The run this seat belongs to (GRPH-2214). NULL on seats minted before runs.
    run_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    #: What the supervisor launched on this seat (GRPH-3117): some of `{vendor, model, tier,
    #: effort}`, written by `fleet.record_seat_launch` before the child registers and laid
    #: over what the child declares. NULL is "no supervisor said", never "no model".
    launched: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # The seat this one replaces, when a dead one was reissued. The chain IS the audit trail.
    reissued_from: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                          nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Run(Base):
    """One supervisor's drain, opened at its first seat mint (GRPH-2214, GRPH-P112).

    Written by the server from records it already receives: the seat mint opens it, the
    `drained`/`stalled` drain alert closes it. Every other fact is read by joining on the
    run's seats. A NULL field is "not recorded" and is serialized as such, never as a blank
    or a zero.
    """

    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String)
    #: `prd` | `line` | NULL (unscoped); `scope_id` is the stored id.
    scope_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    scope_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    machine: Mapped[str | None] = mapped_column(String, nullable=True)
    minted_by: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: `drained` | `stalled` | `stopped` | `expired` | NULL while open.
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Agent(Base):
    """A process that connects to this instance and does work (PRD-17 D1).

    **Nothing counted agents before.** `agent_id` was a self-declared string defaulting to
    the API key's name (`mcp_server.py`), so three terminals sharing a key were one agent to
    the server — nothing could assign roles between them, nothing could stop one reviewing
    its own work, and the roster's basic question (who is out there) had no answer.

    `state` is `idle|working|reviewing|offline`, and **`offline` is derived from
    `last_seen_at`, never stored as a transition.** An agent that dies does not say so, and
    a stored status would read healthy for a process killed an hour ago.

    Agent death needs no new mechanism: past its presence TTL the item leases lapse into the
    existing stale-reclaim path (`items._is_claimable`) and reservations expire. The lease
    timeout that already ships IS the death detector.

    **An agent's PRESENCE is ephemeral; its ROW is not. Never delete one.** Durable work
    references these ids — `Item.claimed_by` and `Item.reviewed_by` hold them as plain
    strings, not foreign keys — so reaping an offline agent dangles those references with no
    error, and the review record ends up pointing at nothing. Worse, `keys.mint` allocates
    `max(number) + 1`, so a deleted row frees its number: `GRPH-A3` would then name two
    different agents at different times and the audit trail could no longer distinguish them.
    Neither failure raises. Offline agents are hidden from the roster, the same way a rejected
    shard is kept for provenance and never surfaced.
    """

    __tablename__ = "agents"

    # Frozen at issue time and rendered as `<TAG>-A<n>` (PRD-13). A per-project sequence
    # rather than a uuid because agents are NAMED in the Fleet view — "GRPH-A3 is stuck" —
    # and because simultaneous registrations on one key then get distinct ids by
    # construction, which is the property PRD-17 asks for.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    number: Mapped[int] = mapped_column(Integer)
    # The credential this agent authenticated with — hence the roles it is ELIGIBLE for.
    api_key_id: Mapped[str | None] = mapped_column(ForeignKey("api_keys.id"), nullable=True)
    # "claude-opus-5 @ macbook:wt-2". Duplicates are ALLOWED and that is deliberate: two
    # identical windows on one machine is a legitimate fleet shape, and de-duplicating by
    # label would merge two real agents into one — the exact bug this table exists to fix.
    label: Mapped[str] = mapped_column(String, default="")
    active_role: Mapped[str] = mapped_column(String, default="worker")
    role_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a poll response actually DELIVERED the directive. `assigned > acked` means
    # the next response must carry it — the comparison IS the outbox, so there is no queue
    # table to drift out of step with the roster.
    role_acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # {vendor, model, tier, readonly, host}. `vendor` is load-bearing: a Claude reviewer
    # approving Claude work is a different agent but not a different error distribution.
    capabilities: Mapped[dict] = mapped_column(JSON, default=dict)
    worktree: Mapped[str] = mapped_column(String, default="")
    branch: Mapped[str] = mapped_column(String, default="")
    #: The last thing this agent was told no for, and why (GRPH-774): `{tool, reason, at,
    #: count}`. A server VERDICT, so it lives here rather than in `capabilities`, which is
    #: what the agent declares about itself and is echoed back as such.
    last_refusal: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # An orphaned branch is DERIVED from `branch` + presence — see `fleet.has_orphaned_branch`
    # (GRPH-396). It used to be a column written in one place, inside `quarantine()`, which is
    # only reachable by an agent making refused calls: so the flag fired for the DRIFTING agent
    # and never for the DEAD one, which is the case it exists for. Deriving it also keeps the
    # dismissal guard honest, since that guard reads the same definition everyone else does.
    # The agent that spawned this one, when it declares itself a subagent (GRPH-361). NULL for
    # a top-level process, which is almost all of them. Self-reported like `worktree` and
    # `vendor` — the server cannot see inside a call tree — but a declared parent is checked
    # where it matters, and the undeclared case is caught by the credential+host rule instead.
    parent_agent_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # The enrolment this agent consumed at registration (PRD-19 E2). NULL is the DEFAULT and
    # means un-enrolled: the single-agent posture, `all-in-one`, no role gate. Two agents that
    # consumed DIFFERENT enrolments are independent by construction, which is what lets a
    # client storing one credential for everything still run a fleet.
    enrolment_id: Mapped[str | None] = mapped_column(ForeignKey("enrolments.id"), nullable=True,
                                                     index=True)
    state: Mapped[str] = mapped_column(String, default="idle", index=True)
    # DISMISSED from the roster by a human — not deleted. The row is referenced by
    # `Item.claimed_by`, `reviewed_by` and `built_by` as PLAIN STRINGS, so deleting one dangles
    # those with no error; and `keys.mint` allocates max(number)+1, so a freed number would let
    # `GRPH-A3` name two different agents at different times and the audit trail could no
    # longer tell them apart. Hiding is the only safe removal.
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The MCP connection this agent registered over (PRD-19 E9a). Issued at `initialize` and
    # echoed by the client, so a later `tools/list` on the same connection can be attributed to
    # THIS agent rather than only to the credential — which several agents share by design.
    #
    # NOT AUTHORITY. It says which agent a request probably belongs to, for trimming the
    # manifest and for sharper refusals; the seat still decides what may be called. A forged or
    # replayed id buys its holder a different tool list and nothing else.
    #
    # Nullable because most callers never send one: a client that predates this, or one that
    # drops the header, simply gets the untrimmed manifest it gets today.
    mcp_session_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # What the agent SAYS it is doing (PRD-34 D5): one line and the paths it is editing,
    # carried on `heartbeat`. Self-reported like `worktree` and `branch`, and rendered as
    # such with its age — never in the observed style. Last-write-wins; the history is the
    # `reported` rows in `agent_calls`, written only when this changed (D6/D17).
    status_text: Mapped[str] = mapped_column(String(200), default="", server_default="")
    status_files: Mapped[list] = mapped_column(JSON, default=list)
    status_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The `Entitlement` ids this runner says it can run (PRD-62 S2), declared at
    #: `register_agent`. TRUSTED, NOT VERIFIED: the server checks the ids exist in the
    #: project's org and nothing more — it cannot see a vendor sign-in. A runner that claims
    #: one it does not hold costs a failed spawn (§11). A column rather than a key inside
    #: `capabilities`, because `capabilities` is accepted verbatim and this one is validated
    #: and plan-gated on the way in.
    entitlement_ids: Mapped[list] = mapped_column(JSON, default=list)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    project: Mapped[Project] = relationship()

    @property
    def key(self) -> str:
        """The user-visible key, rendered from the project's CURRENT tag (PRD-13)."""
        return tagging.render(self.project.tag, "agent", self.number)


class AreaReservation(Base):
    """A touch-area an agent holds while work is in flight (PRD-17 D-d).

    Collision clustering already partitions the backlog into sets that provably do not share
    files, but a partition is computed once and the fleet moves afterwards. A reservation is
    the running claim on top of it, so a second agent asking for work is not handed something
    that overlaps an edit already underway.

    `expires_at` rather than an explicit release: the agent holding it may die, and a
    reservation nothing can expire is a file nobody may touch again. It shares the lease
    clock, so one number governs claims, reservations, the bounce pin, and presence together.
    """

    __tablename__ = "area_reservations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    # A path, glob or module — the same vocabulary as `Item.touchpoints`, so the reservation
    # and the collision map are comparable without a translation step.
    area: Mapped[str] = mapped_column(String, index=True)
    # Whether this area was PREDICTED for the item rather than declared on it (PRD-20 D4).
    # An item with no touchpoints has its areas inferred from the code map, and the graph
    # draws that hold as a dashed guess rather than a solid claim — a reservation the fleet
    # will honour either way, but not a fact the same way a human-written touchpoint is.
    #
    # Persisted rather than recomputed. `claim_cluster` knows it at write time and it is a
    # property OF THE HOLD: re-deriving it later would ask the current divvy about a
    # partition that has since moved, and answer about a different cluster than the one
    # actually held.
    predicted: Mapped[bool] = mapped_column(Boolean, default=False,
                                            server_default=false(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class IngestWatermark(Base):
    """How far ingest got in one source (GRPH-304 / PRD-16).

    The watermark is OPAQUE to everything but the adapter that wrote it: a line count here,
    a byte offset or a row cursor elsewhere. A core that knows which is a core that has to
    learn every harness, and that is exactly the coupling the adapter interface exists to
    avoid.

    Keyed by (adapter, source) so two harnesses reading the same path — an archive replayed
    through a second parser, say — do not overwrite each other's progress.
    """

    __tablename__ = "ingest_watermarks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    adapter: Mapped[str] = mapped_column(String)
    source: Mapped[str] = mapped_column(String)
    watermark: Mapped[str] = mapped_column(String, default="")
    events_seen: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (UniqueConstraint("adapter", "source", name="uq_ingest_source"),)


class MemoryShard(Base):
    __tablename__ = "memory_shards"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    # The review judge's last verdict, and the exact question it answered (GRPH-P15
    # follow-up). Keyed on a digest of the CONTEXT the judge was shown — candidate text,
    # the published memory it was checked against, the linked item, the code match — plus
    # the model and the sample count, so anything the verdict actually depends on changing
    # invalidates it, and nothing else does.
    #
    # Only SUCCESSFUL verdicts are stored. A grader that was unreachable, split with
    # itself, or answered unparseably said something about that moment, not about this
    # candidate; caching it would turn a transient failure into a permanent property of
    # the shard, which is this codebase's oldest defect wearing a cache.
    review_judge_key: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    review_judge_verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The keep/quality judge's last verdict (GRPH-1242), so the stale queue can show a
    # recommendation without asking a model on page load. Carries `key` (judge identity +
    # text) and `text_sha` (the text alone) beside the verdict: a background pass re-asks on
    # a key mismatch, and a read refuses a verdict about words the shard no longer says.
    # Successful verdicts only, for the same reason as `review_judge_verdict`.
    keep_judge_verdict: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    scope: Mapped[str] = mapped_column(String, default="global")  # global/item
    source: Mapped[str] = mapped_column(String, default="")
    # Lifecycle (AL-49): agent self-reports enter as `candidate` and only reach the
    # default retrieval path once a human `publish`es them. `rejected` is kept for
    # provenance but never surfaces in search. `origin` records who/what wrote it.
    status: Mapped[str] = mapped_column(String, default="published", index=True)  # candidate|published|rejected
    origin: Mapped[str] = mapped_column(String, default="")  # user:<handle> | agent:<key> | agent:auto-extract
    embedding = mapped_column(EmbeddingType(settings.embed_dim), nullable=True)
    fresh: Mapped[bool] = mapped_column(Boolean, default=False)
    # Auto-triage provenance (AL-227): set when the scorer published/rejected this
    # shard without a human. `scoring_source` ("" = human-only) marks an auto-action
    # and names the signal ("similarity" | "llm"); `auto_confidence` is the score it
    # acted on. Powers the "recent auto-actions" lane and keeps every auto-action undoable.
    scoring_source: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    auto_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Whether this row went through the redactor (GRPH-305). False on anything written
    # before it existed — which is NOT the same as clean, and the whole reason this is
    # recorded rather than inferred from the text looking fine.
    scrubbed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                           nullable=False)
    # Not `scope`. Promoting does not clear project_id.
    reach: Mapped[str] = mapped_column(
        String, default="project", server_default="project", nullable=False, index=True
    )
    # "" = unclassified. Empty is a state, not a missing value.
    lesson_class: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    # pitfall | convention | principle; "" = unclassified. Not `lesson_class` (a different
    # taxonomy on the Lessons catalog). Existing rows stay "" — no backfill guess.
    shard_class: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False
    )
    # NULL is unmeasured. SET NULL so a deleted user does not stay a countable ghost.
    actor_user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # NULL is unmeasured. Ingest leaves this NULL; do not backfill from project_id.
    attributed_project_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Set when a human or an applied recommendation retires a published shard. NULL means
    # never retired. Restorable for `RETIRE_RECOVERY_DAYS` after this; finality is computed
    # from this timestamp, so there is no sweep to forget to run.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a person confirms a stale shard is still right (Keep). `age_state` measures
    # the staleness clock from the later of this and `created_at`.
    kept_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # {path: content_hash} of the code-graph nodes behind the originating item's touchpoints,
    # taken at publish and again at Keep (GRPH-1213). `origin_path_state` reports `changed`
    # only when a current hash differs from this. NULL means no baseline was taken (a shard
    # published before this existed, or with nothing hashed to cite), which reads `unknown`.
    cited_code_hashes: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    @property
    def item_key(self) -> str | None:
        return _key_of(self, self.item_id, "item")


class LessonOutcome(Base):
    """One counted thing that happened to a published lesson.

    Not a score. Effectiveness reads this list; an empty list is unknown, not 1.0.
    """

    __tablename__ = "lesson_outcomes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    shard_id: Mapped[str] = mapped_column(ForeignKey("memory_shards.id"), index=True)
    # caught | missed | applied | contradicted
    kind: Mapped[str] = mapped_column(String)
    # human | recurrence | evidence
    source: Mapped[str] = mapped_column(String)
    related_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    related_shard_id: Mapped[str | None] = mapped_column(String, nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Request(Base):
    __tablename__ = "requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # frozen; see Item.id
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    number: Mapped[int] = mapped_column(Integer)  # renders as <TAG>-R<number>
    type: Mapped[str] = mapped_column(String)  # bug/feature/enhancement/feedback
    title: Mapped[str] = mapped_column(String)
    detail: Mapped[str] = mapped_column(Text, default="")  # submitter's full description
    by: Mapped[str] = mapped_column(String, default="")
    votes: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String, default="new")  # new/triaging/linked/declined/merged/snoozed
    linked_to: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True)
    ago: Mapped[str] = mapped_column(String, default="")  # display string from design
    source_url: Mapped[str] = mapped_column(String, default="")  # page the widget was on
    meta: Mapped[dict] = mapped_column(JSON, default=dict)  # user_agent, app_version, custom
    attachment_ids: Mapped[list] = mapped_column(JSON, default=list)  # screenshot ids
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # PRD-43 D5: operator publish mark. NULL = unpublished (not on public boards).
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # PRD-43 D3: unguessable tracking token (stored hashed). The URL is the capability.
    track_token_hash: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    # PRD-60 D6: triage actions. `snoozed_until` hides a `snoozed` request from the queue until
    # then. `merged_into` is the frozen id of the request or item a `merged` request points at
    # (no FK: it may name either table).
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    merged_into: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (UniqueConstraint("project_id", "number", name="uq_request_number"),)

    project: Mapped[Project] = relationship()

    @property
    def key(self) -> str:
        return tagging.render(self.project.tag, "request", self.number)

    @property
    def linked_to_key(self) -> str | None:
        return _key_of(self, self.linked_to, "item")


class Line(Base):
    """A project's maintenance line (GRPH-1681): at most one per project.

    Identity only — a frozen id, a per-project number and a title. It deliberately has no
    body, status, version, grill, baseline or close, so nothing that reads a PRD can read it.
    The key renders with its own kind letter (`<TAG>-L<number>`), which is what stops a line
    id resolving as a PRD. `project_id` is unique: the one-line rule is the schema's, not
    only the service's.
    """

    __tablename__ = "lines"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # frozen; see Item.id
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), unique=True)
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String, default="Maintenance")
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped["Project"] = relationship()

    __table_args__ = (UniqueConstraint("project_id", "number", name="uq_line_project_number"),)

    @property
    def key(self) -> str:
        return tagging.render(self.project.tag, "line", self.number)


class Prd(Base):
    __tablename__ = "prds"

    # Identity is ``(project_id, id)`` (GRPH-2537). The stored id is still frozen on an
    # unlinked box. A linked box may rewrite it when the console renumbers the spec; two
    # projects on one box may each hold the console's ``PRD-1``.
    id: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    number: Mapped[int] = mapped_column(Integer)  # renders as <TAG>-P<number>
    title: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="draft")  # draft/review/approved
    version: Mapped[str] = mapped_column(String, default="v0.1")
    body: Mapped[str] = mapped_column(Text, default="")
    linked: Mapped[list] = mapped_column(JSON, default=list)  # linked item ids
    # A rebaseline that has been REQUESTED but not yet earned (AL-241). Holds the
    # requester's words until the grill completes, then travels onto the new baseline and
    # is cleared. Non-null means "this PRD is being re-interrogated", which is exactly
    # the state a UI needs to distinguish from an ordinary first-time review.
    pending_rebaseline: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The terminal record (GRPH-244): when, against which baseline, in which mode, and
    # what was decided about every piece of intent that had nothing delivered. A SNAPSHOT
    # — it never recomputes. If it did, a closed PRD could silently acquire undelivered
    # sections nobody ever dispositioned, and the gate would be a thing that passed once
    # rather than a thing that holds. Non-null means closed, which is why there is no
    # separate flag to disagree with it.
    close_record: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Lineage (GRPH-246). A PRD created to carry intent DROPPED from an earlier one points
    # back at it, and names the baselined sections it inherited. Both are needed: the link
    # alone says a successor exists, and `promoted_sections` is what makes the chain from
    # original intent, through what was dropped, to what came next actually walkable.
    # Holds the frozen id, never a rendering — see GRPH-319.
    supersedes_prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The creating USER (P75 D2), never the key: a key can be revoked or deactivated and the
    # owner must not move with it. NULL for PRDs created before the column or with no user.
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    promoted_sections: Mapped[list] = mapped_column(JSON, default=list)
    # Provenance of a PRD filed through a project link (GRPH-2914), the facts an item
    # carries under the same names. NULL project = not filed through a link; NULL agent =
    # the call had none.
    filed_from_project_id: Mapped[str | None] = mapped_column(String, nullable=True)
    filed_by_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    filed_by_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Opt-in to a standing watcher (GRPH-P115 D2): a PRD-approved watcher starts only PRDs
    # that carry this. Per PRD, set by a person who owns the PRD or administers the project.
    watcher_opt_in: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # The merge choice of the opt-in (GRPH-P115 D2): off by default, so a watcher-started
    # drain opens pull requests and stops; on, it merges on sign-off as `--merge` does.
    watcher_merge: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # Who set `watcher_opt_in` last (GRPH-2406, GRPH-2726): NULL never set, `person` switched
    # on the PRD's page, `project_setting` turned on at approval by the project's own override,
    # `org_setting` turned on at approval because the project inherits the org default. A
    # person's choice is never overridden, so an explicit opt-out survives a rebaseline's
    # re-approval.
    watcher_opt_in_source: Mapped[str | None] = mapped_column(String, nullable=True)
    # Where the CURRENT interrogation starts in the transcript (GRPH-322). A rebaseline is
    # a new statement of intent and has to earn approval on its own answers; without this
    # the previous grill's answers grade it, and "we edited the spec to match what we
    # built" is approved by a conversation about the spec it replaced. The transcript
    # itself stays whole — history is append-only. Only the EVIDENCE WINDOW moves.
    grill_from_seq: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # Why the LAST grading attempt produced no verdict, or "" when it produced one
    # (GRPH-485 on the read path). `classify_grill` already returns this, and
    # `answer_grill` already relays it — but it lived only in that one response, so every
    # later read of the grill saw stale outcomes with nothing to say they were stale. An
    # author answering in the UI got "still outstanding" whether the grader was down or
    # their answer was thin, which is the loop GRPH-485 was written to end. Persisting it
    # is what lets `grill_state` tell those apart on a plain GET.
    grill_ungraded_reason: Mapped[str] = mapped_column(
        Text, default="", server_default="", nullable=False
    )
    # Where "answers that moved nothing" starts counting: the seq of the turn AFTER the
    # one on the transcript when a dimension outcome last CHANGED. A BOUNDARY, like
    # `grill_from_seq` above — storing the last moving seq instead would make the default
    # `0` mean both "never moved" and "moved at seq 0", and seq 0 is a real turn.
    #
    # Stamped rather than derived because a DEFERRAL is progress and cites no turn:
    # `turn_seq` names the answer a verdict cites, a deferral cites none, and repurposing
    # that field to mean "when this changed" would put a pointer where provenance is read.
    grill_progress_seq: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # The questions the latest `grill_prd` round asked, and where in the transcript it
    # asked them (GRPH-2184): `{"from_seq": <seq of the next turn then>, "questions": [...]}`.
    # NOT a turn — `grill_prd` writes no turn (GRPH-513/1123). It is what lets `completion`
    # hold the grill while a question that was put to the author has no answer yet, instead
    # of completing on dimensions a grader judged resolved from earlier answers.
    grill_round: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Content hash of each spec draft this PRD owned at the last grill answer
    # (GRPH-3267): `{slug: content_hash}`. Approval locks only a draft the grill
    # read; a save or a link after that answer does not match and holds.
    grill_spec_hashes: Mapped[dict] = mapped_column(
        JSON, default=dict, server_default="{}", nullable=False
    )
    updated: Mapped[str] = mapped_column(String, default="")  # display date from design
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    # When the BODY last changed, which `updated_at` cannot say (GRPH-430). That column
    # carries `onupdate`, so it moves for any row write — and answering a grill writes the
    # row whenever the answer changes the derived status. The body would then look freshly
    # edited at exactly the moments it had not been touched. Written only when the text
    # actually differs; see `prds.update_prd`.
    body_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=True
    )
    # Minted locally because the console allocator could not be reached (GRPH-2537).
    # Cleared when ``POST /api/sync/specs/ids`` names the id, before the spec is pushed.
    # A clash on the push never renumbers a row this flag is still set on.
    spec_id_provisional: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "id", name="pk_prds"),
        UniqueConstraint("project_id", "number", name="uq_prd_number"),
    )

    project: Mapped[Project] = relationship()

    @property
    def key(self) -> str:
        return tagging.render(self.project.tag, "prd", self.number)

    @property
    def linked_keys(self) -> list[str]:
        return [_key_of(self, i, "item") for i in (self.linked or [])]

    @property
    def filed_from(self) -> dict | None:
        """Provenance of a PRD filed through a project link, or None when it was not.

        `withdrawn` is present only when the filing project took the PRD back."""
        if not self.filed_from_project_id:
            return None
        out = {
            "project_id": self.filed_from_project_id,
            "agent_id": self.filed_by_agent_id,
            "key_id": self.filed_by_key_id,
        }
        if (self.close_record or {}).get("mode") == "withdrawn":
            out["withdrawn"] = True
        return out

    @property
    def closed_at(self) -> datetime | None:
        """When close_prd ran, from the close record; None if never closed (legacy rows too)."""
        raw = (self.close_record or {}).get("closed_at")
        return datetime.fromisoformat(raw) if raw else None


class GrillTurn(Base):
    """One turn of a PRD's grill, owned by the SERVER (AL-296 / PRD-15 D4).

    The grill used to live entirely in the client: it posted the whole transcript to
    `/grill/stream` and `/grill/apply`, and nothing was kept. That was fine while the
    grill was advisory. It stops being fine now that approval is derived from it — the
    server has to be able to answer "has this PRD been grilled, and is anything still
    open?" without trusting a caller to tell it.

    Distinct from the memory shards `capture_grill_decisions` writes, and deliberately
    so. Those hold the durable CONTENT of each decision and flow through Memory review;
    this holds the STRUCTURE of the conversation — what was asked, what came back, in
    what order. Merging them would make one of the two jobs worse.

    Append-only. A grill on a PRD is one continuing conversation, so re-opening it adds
    rounds rather than replacing them; the earlier rounds did happen.
    """

    __tablename__ = "grill_turns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    # Position in the conversation. Unique per PRD so a double-submit can't interleave.
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String)  # "agent" (question) | "user" (answer)
    text: Mapped[str] = mapped_column(Text, default="")
    # Where an ANSWER came from (AL-299): "human" — typed in an authenticated session —
    # or "agent" — relayed by an agent from what a person told it in chat. Both are
    # legitimate; the relayed path is what keeps the coding-agent loop frictionless, so
    # it is recorded rather than blocked. Empty for questions, which nobody supplies.
    via: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    actor: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "prd_id"], ["prds.project_id", "prds.id"],
            onupdate="CASCADE", ondelete="CASCADE", name="fk_grill_turns_prd",
        ),
        UniqueConstraint("project_id", "prd_id", "seq", name="uq_grill_turn_seq"),
    )


class GrillDimension(Base):
    """One dimension's outcome for a PRD's grill (AL-297 / PRD-15 D1).

    "The grill ran out of objections" has to mean the same thing everywhere, or
    `approved` denotes something different on every instance and PRD-12's baselines stop
    being comparable to each other. Four fixed dimensions, three outcomes each.

    `deferred` is the load-bearing one. Real specs leave things open, and "we are
    consciously not deciding X yet" is itself a decision — so it completes rather than
    blocks, and rides onto the baseline where later drift on that point reads as expected
    instead of as a surprise. What must never pass is an IMPLICIT non-answer counted as an
    answer, which is exactly what naming `deferred` separately makes visible.

    A dimension with no row here is `unanswered`. Absence is the honest default: it means
    nobody put the question, which is not the same as an author declining to answer it.
    """

    __tablename__ = "grill_dimensions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    dimension: Mapped[str] = mapped_column(String)  # see prds.DIMENSIONS
    outcome: Mapped[str] = mapped_column(String)  # resolved | deferred | unanswered
    note: Mapped[str] = mapped_column(Text, default="")  # why — the deferral reason, etc.
    # Which provider set the bar (AL-299): a real model id, "stub" for the offline
    # mechanical rule, or "author" for an explicit deferral. A stub-graded dimension
    # means "an answer was recorded", not "an answer was good" — without this on the
    # record the two are indistinguishable to anyone reading a baseline later.
    graded_by: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    # Which turn settled it, for traceability back into the conversation — the ANSWER the
    # verdict cites, resolved to its global `GrillTurn.seq`. NULL when the citation could
    # not be mapped: a wrong pointer is worse than none, because it reads as provenance.
    turn_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "prd_id"], ["prds.project_id", "prds.id"],
            onupdate="CASCADE", ondelete="CASCADE", name="fk_grill_dimensions_prd",
        ),
        UniqueConstraint("project_id", "prd_id", "dimension", name="uq_grill_dimension"),
    )


class WorkClassification(Base):
    """The platform judge's read on one completed item against its PRD's goal (GRPH-249).

    One row per item — the LATEST judgement, not a history. A classification is a derived
    read of "does this work serve the goal", and the thing worth keeping is what that
    answer is now; the audit trail of who claimed what lives on `Verdict`, which is
    append-only precisely because it holds claims rather than derivations.

    **Its ceiling is bounded and stated rather than implied.** This judge sees item text,
    evidence and the code graph. It never sees a diff. It assesses subject-matter alignment
    well and delivery correctness not at all, so `serves` means "this is about the right
    thing", never "this works".
    """

    __tablename__ = "work_classifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    # serves | enables | unrelated | undecidable. `enables` is DERIVED from the link graph,
    # never asked of the model — typed links plus blocked_by/unblocks already encode it,
    # and the LLM is spent only on the semantic call.
    outcome: Mapped[str] = mapped_column(String)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    # Which bar was applied: a real model id, or "stub" when nothing is configured. A
    # stub-graded row means "not assessed", and without this on the record that is
    # indistinguishable from "assessed and found fine" (the AL-299 rule).
    graded_by: Mapped[str] = mapped_column(String, default="", nullable=False)
    # The intent this was judged against. A baseline change invalidates prior judgements,
    # so a classification with no baseline stamped could never be known to be current.
    baseline_version: Mapped[str] = mapped_column(String, default="")
    # THE single source of truth for whether this needs recomputing. Eager recompute is a
    # warm-up on the lazy path rather than a second design, so both routes agree by
    # construction instead of by care.
    stale: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # A low-confidence `unrelated` is not acted on — it defers to sign-off. Only a
    # high-confidence one self-flags (the AL-227 auto-triage pattern).
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (UniqueConstraint("item_id", name="uq_classification_item"),)


class Verdict(Base):
    """A sign-off judgement about a PRD, with the provenance that makes it arguable.

    PRD-12 is blunt that an agent-side signer *moves* the self-attestation problem rather
    than solving it, so the mitigation is falsifiability rather than trust: a verdict
    cites, the citations are validated against things that exist, and who signed it is on
    the record. **A verdict is a claim with provenance, never truth**, and every field here
    exists to keep that readable rather than to make it more believable.

    `outcome` is stored as given. The sign-off taxonomy belongs to the agent judge
    (GRPH-252); this row owns whether a verdict is admissible and who stands behind it,
    and inventing the vocabulary here would fix it before the component that uses it
    exists.
    """

    __tablename__ = "verdicts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    # The baseline this was judged against. A verdict outlives the intent it was made
    # about, and without this it silently reads as a judgement of the current spec.
    baseline_version: Mapped[str] = mapped_column(String, default="")
    # Which piece of intent this verdict is ABOUT — a baselined section, the intent atom
    # (GRPH-313). NULL is a PRD-level verdict. PRD-12 asks for "a structured verdict per
    # intent element", and one verdict for a whole PRD cannot say which part it read: an
    # auditor that covered three sections of fourteen would be indistinguishable from one
    # that covered all of them.
    section: Mapped[str | None] = mapped_column(String, nullable=True)
    outcome: Mapped[str] = mapped_column(String)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    # [{kind, ref}] — validated at submission (prds.validate_verdict) against the code
    # graph, the baseline's sections, or an item's evidence, per the citation form.
    citations: Mapped[list] = mapped_column(JSON, default=list)
    signed_by: Mapped[str] = mapped_column(String, default="")
    # Which credential submitted it. Two agents can share a display name; the key cannot
    # be borrowed by accident, so it is the identity that survives a dispute.
    api_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The signer also held a claim on work under audit — grading their own exam through a
    # second door. Flagged rather than refused: on a solo project it is unavoidable and
    # refusing would just stop anyone signing off, but it must never be invisible.
    self_signed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # WHY `self_signed` says what it says (GRPH-327): `self-signed` (overlap found),
    # `independent` (someone else's fingerprints are on the work), or `unverifiable`
    # (nothing records who built it). `self_signed: false` alone conflated the last two,
    # so a verdict on work with no recorded author read as an independent review.
    separation: Mapped[str] = mapped_column(String, default="", nullable=False,
                                            server_default="")
    # The item keys that triggered the flag, so "self-signed" is checkable rather than an
    # accusation with nothing behind it.
    self_signed_items: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "prd_id"], ["prds.project_id", "prds.id"],
            onupdate="CASCADE", ondelete="CASCADE", name="fk_verdicts_prd",
        ),
    )


class PrdVersion(Base):
    __tablename__ = "prd_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    version: Mapped[str] = mapped_column(String)
    date: Mapped[str] = mapped_column(String, default="")
    note: Mapped[str] = mapped_column(String, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    # THE agreed spec, not just another snapshot (AL-239). Set when a PRD is approved —
    # which since PRD-15 means its grill concluded, so the baseline freezes at the moment
    # the spec was demonstrably interrogated rather than when someone clicked something.
    #
    # Ordinary snapshots pile up freely; a baseline is the fixed point every later
    # judgement measures against. Post-approval edits stay legal and deliberately do NOT
    # move it — that is what makes drift measurable. If an edit moved the baseline, drift
    # would be definitionally zero and PRD-12 would report health while measuring nothing.
    is_baseline: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    # The grill outcomes as they stood at approval, so a deferral is visible ON the
    # baseline and later drift on that point reads as expected rather than as a surprise.
    grill_outcomes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Rebaselining (AL-241). Baselines form an APPEND-ONLY chain: N+1 never destroys N,
    # because learning, scope change and laundering are content-identical from the end
    # state. Only sequencing and a stated reason separate them, which is why both are
    # mandatory rather than nice to have.
    #
    # NULL on the first baseline — it supersedes nothing.
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("prd_versions.id"), nullable=True
    )
    # learning | scope-change | correction. Typed so a chain can be read at a glance:
    # a run of `correction` is a spec that was wrong, a run of `scope-change` is a
    # project that moved, and the difference matters to whoever reads it later.
    rebaseline_reason_type: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    # The requester's OWN WORDS, not a paraphrase — the `capture_grill_decisions`
    # preservation principle. A reason written by the agent that wanted the rebaseline
    # is the thing most likely to be lost when a context window clears.
    rebaseline_reason: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    requested_by: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        ForeignKeyConstraint(
            ["project_id", "prd_id"], ["prds.project_id", "prds.id"],
            onupdate="CASCADE", ondelete="CASCADE", name="fk_prd_versions_prd",
        ),
    )


class ProjectTagHistory(Base):
    """A tag a project used to hold, so keys rendered under it keep resolving (PRD-13).

    One row per rename — not one per entity — so this never grows with the corpus. The
    tag is the primary key because reuse is forbidden per deployment (AL-258): letting
    two projects hold `AL` at different times would make `AL-12` ambiguous forever, and
    no ordering by date can fix that once both have an item numbered 12.
    """

    __tablename__ = "project_tag_history"

    tag: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    held_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    held_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LegacyEntityKey(Base):
    """An id issued before project tags existed, kept resolvable forever (PRD-13).

    Seeded once by the tag backfill migration and never appended to again. It exists
    because the old ids used `R-` and `PRD-` as *entity-kind* markers rather than
    project tags, so tag history cannot express them — `PRD-12` was never a project
    tagged `PRD`. Everything issued after the backfill resolves by grammar or by tag
    history instead, so this table's size is fixed at whatever the deployment had.

    `entity_id` points at a FROZEN id, so no chain can ever form here: a second retag
    doesn't invalidate these rows, because the thing they point at cannot move.
    """

    __tablename__ = "legacy_entity_keys"

    old_key: Mapped[str] = mapped_column(String, primary_key=True)  # e.g. AL-12, PRD-4
    entity_type: Mapped[str] = mapped_column(String)  # item | request | prd
    entity_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)


class Link(Base):
    """Typed relationship between two items/requests (dependency/code/semantic/tag)."""

    __tablename__ = "links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    a: Mapped[str] = mapped_column(String)
    b: Mapped[str] = mapped_column(String)
    type: Mapped[str] = mapped_column(String, default="dependency")
    confidence: Mapped[float] = mapped_column(default=1.0)
    reason: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrdRequestLink(Base):
    """Many-to-many PRD <-> request link (PRD-60 D10 / GRPH-1140)."""
    __tablename__ = "prd_request_links"

    project_id: Mapped[str] = mapped_column(String)
    prd_id: Mapped[str] = mapped_column(String)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "prd_id", "request_id", name="pk_prd_request_links"),
        ForeignKeyConstraint(
            ["project_id", "prd_id"], ["prds.project_id", "prds.id"],
            onupdate="CASCADE", ondelete="CASCADE", name="fk_prd_request_links_prd",
        ),
    )


class CollisionDecision(Base):
    """A person's (or planner's) answer to one collision cluster (PRD-60 D8 / GRPH-1138).

    Clustering is computed on every read and never decided; this is the decision. It is keyed
    by the cluster's MEMBER SET (`member_key`, the sorted ids joined), so it expires on its
    own when a member is added or removed: the cluster that now exists is not the one anybody
    answered. Expiry is judged on read against the live partition and stamped in `expired_at`.

    `links_added` is the exact list of dependency links this decision created, as [a, b]
    pairs, so undoing a serialize removes those and nothing a person authored.
    """

    __tablename__ = "collision_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    member_key: Mapped[str] = mapped_column(String, index=True)
    members: Mapped[list] = mapped_column(JSON, default=list)
    # serialize | parallel | hold | override | snooze  (services/collision.py:DECISIONS)
    decision: Mapped[str] = mapped_column(String)
    # The order serialize/hold used, leader first.
    order: Mapped[list] = mapped_column(JSON, default=list)
    links_added: Mapped[list] = mapped_column(JSON, default=list)
    snooze_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProjectEdge(Base):
    """An evidenced dependency between two projects in one org (PRD-21 D3).

    **Every edge names the file that proves it.** `evidence` is a list of
    ``{"file": ..., "fact": ...}`` — `web/package.json` declaring `@acme/core ^2.1` — and
    the API refuses an empty one. That is the whole difference between this graph and a
    guess, so it is a constraint rather than a convention.

    **No inference.** Nothing here is created from embedding similarity, shared vocabulary
    or summary overlap. Two repos that both describe "authentication" are not related; two
    repos where one's lockfile names the other are.

    **Stale, never deleted** — the same handle `CodeNode` uses, for the same reason. An
    edge whose evidence is no longer declared goes `fresh = False` and renders faint. A
    relationship that quietly disappeared is information; deleting it silently is the
    absence-reads-as-clean failure, and trimming its evidence would be worse still — a
    relationship with no explanation. Purging is an explicit operator action, never a timer.
    """

    __tablename__ = "project_edges"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # pe_...
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    src_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    dst_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # depends_on (manifest) | serves (declared contract) | declared (a human, with a reason)
    kind: Mapped[str] = mapped_column(String, default="depends_on")
    # The name that resolved this edge — kept so a rename is legible rather than a new edge
    # appearing from nowhere.
    resolved_name: Mapped[str] = mapped_column(String, default="")
    # [{"file": "web/package.json", "fact": "@acme/core ^2.1"}]. Never empty.
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    # `declared` edges only: why a human drew it. Required for that kind.
    reason: Mapped[str] = mapped_column(Text, default="")
    fresh: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("src_project_id", "dst_project_id", "kind", name="uq_project_edge"),
    )


class CodeNode(Base):
    """A described unit of the codebase — module / file / symbol — with an agent- or
    LLM-written summary, embedded for semantic search over structure.

    The *producer* is normally the external coding agent (it has the repo in context);
    Graphban's connected LLM is the *consumer* that reasons over what's stored. Keyed
    by (project_id, path) so a re-describe upserts. `content_hash` + `fresh` are the
    staleness handle: when a file's hash changes, the agent re-describes and the node is
    marked fresh again; a `prune` pass marks nodes it no longer saw as stale (fresh=False).
    """

    __tablename__ = "code_nodes"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # cn_...
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    path: Mapped[str] = mapped_column(String)  # app/services/items.py  or  ...items.py::create_item
    kind: Mapped[str] = mapped_column(String, default="file")  # module | file | symbol
    name: Mapped[str] = mapped_column(String, default="")  # short label
    lang: Mapped[str] = mapped_column(String, default="")  # python | ts | ...
    summary: Mapped[str] = mapped_column(Text, default="")  # what it is / does / owns
    content_hash: Mapped[str] = mapped_column(String, default="")  # source hash for staleness
    fresh: Mapped[bool] = mapped_column(Boolean, default=True)  # verified this describe pass
    # The commit this node was described AT (GRPH-54). Supplied by the describing agent,
    # which is the only party holding the repo. "" means unknown — a node described before
    # this existed, or an agent that passed none — and unknown must stay distinguishable
    # from current, because a map that cannot say when it was taken reads like a fresh one.
    revision: Mapped[str] = mapped_column(String, default="", server_default="")
    # The code map producer (`gban-codemap/<version>`) that last stamped this node's revision
    # and content_hash (GRPH-1845). "" = never stamped by a producer. A describe without the
    # producer marker does not move the revision or hash of a stamped node.
    producer: Mapped[str] = mapped_column(String, default="", server_default="")
    embedding = mapped_column(EmbeddingType(settings.embed_dim), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (UniqueConstraint("project_id", "path", name="uq_code_node_path"),)


class TouchPrediction(Base):
    """The code paths inferred from the text of an item that has no touchpoints (GRPH-3219).

    In the database, not process memory, because the API runs several workers and each would
    pay the embedding requests again. `basis` digests everything the inference read: the item's
    text, the embedding model and the project's code graph. A row whose basis is not the current
    one is not used, and the next prediction replaces it.

    No foreign keys, on purpose. The row is written on a session of its own while the caller's
    transaction may hold the item or project row locked, and a key check would then wait on its
    own caller. `collision._remember` drops the rows of finished items, and deleting a project
    takes its rows (`projects._UNLINKED_PROJECT_REFS`).
    """

    __tablename__ = "touch_predictions"

    item_id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    basis: Mapped[str] = mapped_column(String)
    paths: Mapped[list] = mapped_column(JSON, default=list)


class CodeEdge(Base):
    """A directed, typed relation between two code paths — imports / calls / owns /
    tested_by / references. Stored by *path* (not node id) so an edge may point at a node
    that hasn't been described yet (a dangling target is still information)."""

    __tablename__ = "code_edges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    src: Mapped[str] = mapped_column(String)  # path
    dst: Mapped[str] = mapped_column(String)  # path
    type: Mapped[str] = mapped_column(String, default="imports")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "src", "dst", "type", name="uq_code_edge"),
    )


class CodeRef(Base):
    """A directed link from a tracker item OR request to a code path — the bridge between
    the *work* (ideas/bugs/features) and the *code graph*. Distinct from an item's free-text
    `touchpoints` (fuzzy, glob-matched live): a CodeRef is an explicit, typed, curated edge to
    a specific path. Stored by path so it can point at a not-yet-described node."""

    __tablename__ = "code_refs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    ref_type: Mapped[str] = mapped_column(String)  # item | request
    ref_id: Mapped[str] = mapped_column(String)  # AL-12 / R-31
    path: Mapped[str] = mapped_column(String)  # code node path (may be undescribed)
    relation: Mapped[str] = mapped_column(String, default="affects")  # affects|implements|fixes|tests|references
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("project_id", "ref_type", "ref_id", "path", "relation", name="uq_code_ref"),
    )


class CodeScan(Base):
    """One scanner's report for a path at a commit (GRPH-1035 / PRD-P51 §3).

    The agent (or fleet skill) has the checkout and REPORTS findings — the server has no
    working tree, exactly like `describe_code`. Path-keyed and dangle-safe: a scan may name
    a path nobody has described yet.

    **Absence is not clean.** No row for (project, scanner, path) means never scanned.
    A row with zero findings at `scanned_sha` is clean-at-that-sha only; when head moves,
    that row becomes stale rather than quietly green.
    """

    __tablename__ = "code_scans"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # cs_...
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    # Category the overlay rolls up (security | refactor | stub | deadcode | coverage | tests | work).
    category: Mapped[str] = mapped_column(String, default="security", server_default="security")
    scanner_id: Mapped[str] = mapped_column(String)  # pip-audit | bandit | osv-scanner | ...
    scanner_version: Mapped[str] = mapped_column(String, default="", server_default="")
    path: Mapped[str] = mapped_column(String)  # repo-relative prefix, e.g. backend/
    scanned_sha: Mapped[str] = mapped_column(String, default="", server_default="")
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Who reported — untrusted agent input carries provenance so a weak scanner's "clean"
    # is distinguishable from a thorough one's.
    reported_by: Mapped[str] = mapped_column(String, default="", server_default="")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Producer outcome (GRPH-1125): complete | tool_missing | not_applicable | incomplete.
    result: Mapped[str] = mapped_column(String, default="complete", server_default="complete")
    # A `config` record's three sub-results (GRPH-3159, P152 S1), JSON
    # {settings|encryption|logging: complete|not_applicable|incomplete|tool_missing|not_read}.
    # Empty for every other category. `not_read` is never clean.
    sub_results: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A complete `secrets` row's scan state (GRPH-3185, P152 S2), JSON
    # {tool, version, rules_hash, last_commit}: what the next run compares to decide whether
    # it may read only the commits added since. Empty for every other row (= no state).
    scan_state: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A complete `inventory` row's two totals (GRPH-3186, P152 S2): unique components (package
    # type, name, version) and those with no licence recorded. Kept on the record after its
    # inventory file is replaced, so an older record still shows its counts. None elsewhere.
    inventory_components: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_no_licence: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        # Every report is a row; the newest per scanner+path is the cell (GRPH-1128).
        Index("ix_code_scans_project_scanner_path", "project_id", "scanner_id", "path"),
        Index("ix_code_scans_project_category_path", "project_id", "category", "path"),
    )


class ScanInventory(Base):
    """The latest complete dependency inventory of a project (GRPH-3186, P152 S2).

    One row per project. A complete `inventory` record replaces it, and the replaced
    document is gone: an older record keeps its counts and reads "inventory no longer kept".
    A record that did not complete never touches it. Downloaded only through the
    authenticated route, by a caller who can read the project's scan results.
    """

    __tablename__ = "scan_inventories"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    scan_id: Mapped[str] = mapped_column(String)  # the complete code_scans row it came from
    scanned_sha: Mapped[str] = mapped_column(String)
    scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    components: Mapped[int] = mapped_column(Integer, default=0)
    no_licence: Mapped[int] = mapped_column(Integer, default=0)
    # JSON: {tool, tool_version, components: [{type, name, version, licences}]}.
    document: Mapped[str] = mapped_column(Text, default="", server_default="")


class ScanFinding(Base):
    """One finding inside a CodeScan. Summaries are untrusted agent data."""

    __tablename__ = "scan_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(ForeignKey("code_scans.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    path: Mapped[str] = mapped_column(String, default="", server_default="")  # more specific path
    severity: Mapped[str] = mapped_column(String, default="medium", server_default="medium")
    summary: Mapped[str] = mapped_column(Text, default="", server_default="")
    # Optional link into tracker / code graph / PRD — empty means none.
    link_kind: Mapped[str] = mapped_column(String, default="", server_default="")  # item|code|prd|""
    link_ref: Mapped[str] = mapped_column(String, default="", server_default="")
    # Optional grain (GRPH-1127): npm audit identity, knip rollups, etc.
    advisory_id: Mapped[str] = mapped_column(String, default="", server_default="")
    dependency: Mapped[str] = mapped_column(String, default="", server_default="")  # direct|transitive
    fixed_version: Mapped[str] = mapped_column(String, default="", server_default="")
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Which `config` sub-result the finding counts under (GRPH-3159); empty elsewhere.
    sub_result: Mapped[str] = mapped_column(String, default="", server_default="")

    __table_args__ = (
        Index("ix_scan_findings_scan_id", "scan_id"),
        Index("ix_scan_findings_project_id", "project_id"),
    )


class AppTopology(Base):
    """One current app-topology record per project (GRPH-1098 / PRD-P55 §2).

    The server never holds the repo, so a producer that does posts the map. One row
    per project; a valid post replaces it. `previous_mapped_sha` is the sha the
    replaced row was mapped at, kept for display — not a history of the map.
    No row means unmapped, which is not "this app calls nothing".
    """

    __tablename__ = "app_topologies"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    producer_id: Mapped[str] = mapped_column(String, default="")
    producer_version: Mapped[str] = mapped_column(String, default="")
    mapped_sha: Mapped[str] = mapped_column(String, default="")
    mapped_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # The replaced record's mapped sha. "" on the first post — there was no previous.
    previous_mapped_sha: Mapped[str] = mapped_column(String, default="", server_default="")
    # The posting credential. Distinct from producer_id, which the producer declares
    # (gban's name and version). A caller-supplied producer is not who held the key.
    posted_by: Mapped[str] = mapped_column(String, default="", server_default="")
    components: Mapped[list] = mapped_column(JSON, default=list)
    infrastructure: Mapped[list] = mapped_column(JSON, default=list)
    external_services: Mapped[list] = mapped_column(JSON, default=list)
    unresolved: Mapped[list] = mapped_column(JSON, default=list)
    edges: Mapped[list] = mapped_column(JSON, default=list)
    # What the producer read and did not read (GRPH-2171). None = not reported, which
    # is not "complete": a consumer cannot tell a partial map from a full one without it.
    coverage: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)


class Milestone(Base):
    __tablename__ = "milestones"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    phase: Mapped[str] = mapped_column(String)  # mvp | post | later
    title: Mapped[str] = mapped_column(String)
    tag: Mapped[str] = mapped_column(String, default="")
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class McpToolStat(Base):
    __tablename__ = "mcp_tool_stats"

    tool: Mapped[str] = mapped_column(String, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0)


class PlatformConfig(Base):
    """Per-project platform + integration settings (Phase 5). One row per project."""

    __tablename__ = "platform_config"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    llm_mode: Mapped[str] = mapped_column(String, default="stub")  # legacy: stub | local | cloud
    local_base_url: Mapped[str] = mapped_column(String, default="http://localhost:11434")
    local_model: Mapped[str] = mapped_column(String, default="llama3.1:8b")
    cloud_provider: Mapped[str] = mapped_column(String, default="anthropic")
    cloud_model: Mapped[str] = mapped_column(String, default="claude-opus-4-8")

    # Provider registry (F1 redesign): the active chat provider id + per-provider config
    # (dict keyed by provider id → {api_key, base_url, chat_model, embed_model}). API keys
    # are stored here write-only — never returned raw (see provider_config).
    active_chat_provider: Mapped[str] = mapped_column(String, default="")
    providers: Mapped[dict] = mapped_column(JSON, default=dict)

    # Public sharing (AL-73): a project is publicly readable ONLY when it opts in.
    # The unguessable share_token is how public links address the project, so the
    # raw project_id is never needed (and, in hosted mode, never accepted) — that
    # closes the "name any project_id unauthenticated → cross-tenant read" hole.
    public_share_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    share_token: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)

    # PRD-43 D1: ingest credential split from the public URL. The ingest token is
    # rotatable, stored hashed, prefixed gbfb_ so leaks are greppable. The public_path_id
    # is the guessable URL segment (routing, not auth).
    ingest_token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    ingest_token_prefix: Mapped[str] = mapped_column(String, default="", server_default="")
    public_path_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)

    # PRD-43 D4: per-surface flags replacing the single public_share_enabled switch.
    intake_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    public_form_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    public_roadmap_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    public_issues_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    public_requests_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    # PRD-43 D3: whether the project requires identity on public submit.
    capture_identity: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)

    github_connected: Mapped[bool] = mapped_column(Boolean, default=False)
    github_account: Mapped[str] = mapped_column(String, default="")
    github_repo: Mapped[str] = mapped_column(String, default="")
    github_scope: Mapped[str] = mapped_column(String, default="")

    gdrive_connected: Mapped[bool] = mapped_column(Boolean, default=False)
    gdrive_account: Mapped[str] = mapped_column(String, default="")
    gdrive_folder: Mapped[str] = mapped_column(String, default="")

    # Local↔cloud hybrid privacy (AL-137, D8): when False, a linked local instance never
    # pushes THIS project's code graph — the summaries describe proprietary source and some
    # teams won't send them off-network. Cloud-side triage/collision-clustering is then weaker.
    sync_graph: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(), nullable=False)

    # Spam protection for the public feedback endpoints.
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, default=20)
    turnstile_sitekey: Mapped[str] = mapped_column(String, default="")  # public; rendered in widget
    turnstile_secret: Mapped[str] = mapped_column(String, default="")  # server-side verify only

    @property
    def turnstile_secret_set(self) -> bool:
        """Whether a secret is configured — surfaced to the UI without leaking it."""
        return bool(self.turnstile_secret)

    @property
    def provider_config(self) -> dict:
        """Per-provider config for the UI — api keys reduced to a `key_set` bool, never raw."""
        out: dict = {}
        for pid, c in (self.providers or {}).items():
            out[pid] = {
                "base_url": c.get("base_url", ""),
                "chat_model": c.get("chat_model", ""),
                "embed_model": c.get("embed_model", ""),
                "key_set": bool(c.get("api_key")),
            }
        return out


class RequestComment(Base):
    """PRD-43 D7: operator comment on a request. Default private; tagged public explicitly."""

    __tablename__ = "request_comments"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # rcom_...
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    # NULL for a submitter comment: the submitter has no user row, the tracking token is
    # their credential (PRD-60 D9 / GRPH-1139).
    author_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    author_kind: Mapped[str] = mapped_column(
        String, default="operator", server_default="operator", nullable=False
    )  # operator | submitter
    body: Mapped[str] = mapped_column(Text, default="")
    visibility: Mapped[str] = mapped_column(
        String, default="private", server_default="private", nullable=False
    )  # private | public; absence of the tag is private (PRD-43 D7)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RequestAction(Base):
    """PRD-60 D6: one triage action on a request, with what undo needs to reverse it.

    `prior` is the request's state before the action; `after` is its state right after, which
    undo compares to the live row so a change made since is refused rather than overwritten.
    `data` holds action-specific restore detail (created item id, moved voter rows)."""

    __tablename__ = "request_actions"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # ract_...
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    action: Mapped[str] = mapped_column(String)  # accept/merge/decline/snooze
    prior: Mapped[dict] = mapped_column(JSON, default=dict)
    after: Mapped[dict] = mapped_column(JSON, default=dict)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RequestVote(Base):
    """PRD-43 D6: anonymous public vote on a published request. voter_key is a hash of the
    server-signed cookie id, not an email or IP."""

    __tablename__ = "request_votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(ForeignKey("requests.id"), index=True)
    voter_key: Mapped[str] = mapped_column(String)  # hash of signed cookie id
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (UniqueConstraint("request_id", "voter_key", name="uq_request_vote"),)


class Attachment(Base):
    """A public-uploaded image (bug screenshot) referenced by a feedback request.
    Bytes live in the DB; served public-read by unguessable id."""

    __tablename__ = "attachments"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    content_type: Mapped[str] = mapped_column(String, default="image/png")
    size: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    # The project this key's agent writes to by default. NULL = global key (the agent
    # must pass project_id per call, or it falls back to the default project).
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    name: Mapped[str] = mapped_column(String, default="agent key")
    prefix: Mapped[str] = mapped_column(String)  # e.g. gb_sk_ab12 for display
    hashed_key: Mapped[str] = mapped_column(String)
    scopes: Mapped[list] = mapped_column(JSON, default=list)
    # Which roles an agent authenticating with this key may hold (PRD-17 D2). The CEILING,
    # not the assignment: `assign_role` may move an agent within this list and never past it,
    # so a compromised or over-eager client cannot promote itself into `reviewer`.
    # Existing keys are backfilled to all three, so nothing in flight breaks.
    roles: Mapped[list] = mapped_column(JSON, default=list)
    # Which optional tool tiers appear in this key's manifest (GRPH-571). NULL/[] = core
    # only, which is the DEFAULT and not a legacy state: `tool_tiers.visible` treats "no
    # tiers" as "no tiers" rather than "all tiers", because defaulting existing keys to
    # everything would make tiering a no-op on precisely the keys already in the wild.
    #
    # Never an authorisation field. A tool absent from the manifest still dispatches for an
    # authorised key — `scopes` and `roles` above decide what may be CALLED, this decides
    # only what is ADVERTISED.
    tool_tiers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Tags keys the Fleet view minted for one wave, so "End wave" revokes exactly those and
    # never a key a human made by hand (PRD-17 D-g). NULL = hand-minted, never swept.
    fleet_wave: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # Which surface minted this key: web, gban_setup, gban_swamp_setup or fleet. NULL =
    # unknown (an older gban sends nothing) — NOT `web`. Drives the Keys tab's row actions.
    origin: Mapped[str | None] = mapped_column(String, nullable=True)
    # The POSTURE this credential was minted for (PRD-17). `single` means all-in-one was
    # chosen deliberately; NULL means unspecified — a legacy key, or one a fleet shares.
    #
    # Without this the two are indistinguishable: an all-in-one mint writes all three roles,
    # which is byte-identical to a key that never set any. So a `role_hint` from a client
    # config file could silently narrow a posture the human picked in the UI, costing that
    # agent `done` and `sign_off` with nothing to indicate the choice had been overridden.
    posture: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The one PRD this key may claim work in (GRPH-1973, P96 "Key"). NULL is unlimited —
    #: every key minted before this column. Set, it bounds every agent registered on the key
    #: the way `Enrolment.prd_id` bounds a seat, and the key is pinned to the PRD's project.
    #: A frozen id, not a ForeignKey, for the reason `Enrolment.prd_id` gives.
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: A REVIEW-SEAT key (GRPH-3087, P149 "Running code from outside"): the one review-only
    #: enrolment this key may register on, and the one item it reviews. Both set or both
    #: NULL; NULL is every key minted before this change, which behaves as it did. Set, the
    #: key registers only on that seat, does only a reviewer's calls on that item, reaches
    #: only the MCP endpoint and the routes `gbfleet up` calls to start a child, and dies
    #: with the seat (`authz.require_review_seat_key_call`, `verify_api_key`). Frozen ids,
    #: not ForeignKeys, for the reason `prd_id` gives.
    review_seat_id: Mapped[str | None] = mapped_column(String, nullable=True)
    review_item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: An ARBITER key (GRPH-3109, P153 "The arbiter's key"): the one review-only enrolment
    #: this key may register on, and the one decision wait (question) it may recommend an
    #: answer to. Both set or both NULL; NULL is every other key. Set, the key registers only
    #: on that seat, reads only in the question's project, recommends only on that question,
    #: reaches only the MCP endpoint, and authenticates no one once the seat is revoked or
    #: the question is answered (`authz.require_arbiter_key_call`, `verify_api_key`).
    arbiter_seat_id: Mapped[str | None] = mapped_column(String, nullable=True)
    arbiter_question_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: A SPEC-REVIEW key (GRPH-3467, P165 "The reviewer"): the one review-only enrolment this
    #: key may register on, and the one system spec (`slug`) it reviews. Set, the key reads the
    #: spec, the code, items and rules and records that one review, and every tool that builds,
    #: edits a spec, files an item, signs off or approves is refused
    #: (`authz.require_spec_review_key_call`). Dies with its seat (`verify_api_key`).
    spec_review_seat_id: Mapped[str | None] = mapped_column(String, nullable=True)
    spec_review_slug: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The WATCHER key (GRPH-3426, P163 "Keys"): the whole-server arbiter watcher's key. It
    #: belongs to no project (`project_id` NULL does NOT mean "every project" for it), never
    #: expires or idles out, and reaches only `/api/arbiter` (`deps.ARBITER_WATCHER_KEY_ROUTES`).
    arbiter_watcher: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                                  nullable=False)
    #: A BUILD-ONLY key (GRPH-3503): a drain mints one per builder. It builds as an
    #: ordinary worker key and is refused `claim_review`, `sign_off` and `bounce`.
    #: False is every key minted before this change.
    build_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                             nullable=False)
    last_used: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Where the deployment using this credential says it can be reached (PRD-21 D6).
    #
    # **A hint, never a guarantee.** The cloud stores nothing pointing back at a box —
    # `SyncLink.cloud_url` runs the other way — so this is self-reported on the push. The
    # same machine answers at different addresses from different networks:
    # `http://ubuntu-srv:8080` is correct on that LAN and meaningless anywhere else. The
    # console therefore renders it as text and then links it, rather than offering a button
    # that dead-ends in a connection error, and a per-user override lives in localStorage.
    #
    # It sits on the credential because **one key is one deployment** — the cloud stores no
    # other deployment identity, which is what makes naming the key at mint time
    # load-bearing.
    base_url: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Lifecycle (AL-72): NULL expires_at = non-expiring; revoked is a soft kill switch.
    # verify_api_key rejects a key that is past expiry or revoked.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # The session this key belongs to (GRPH-P137, migration 0299). NULL = no session owns
    # it — a key minted before sessions existed, or one a later surface mints without one.
    # Key owners (GRPH-2720) records the owner at mint; this link is what lets a session's
    # idle window read the activity of the keys it owns, and Settings count them per session.
    session_id: Mapped[str | None] = mapped_column(ForeignKey("sessions.id"), nullable=True, index=True)
    # Exactly one owner after GRPH-2720 (migration 0300): `session`, `person`, or `org`.
    # NULL = minted before owners; those keys keep working (GRPH-2722 adopts them).
    owner_kind: Mapped[str | None] = mapped_column(String, nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # The single act that revoked this key: sign_out, idle, adoption, owner_ending, or
    # person. NULL on a live key, and on a key revoked before this column existed.
    revoked_act: Mapped[str | None] = mapped_column(String, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when `revoked_act` is `person`: who pressed Revoke. NULL otherwise.
    revoked_by_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    # The key that replaced this one (setup replace, adoption, renewal). History: stays
    # set even after the successor is itself revoked. On a LIVE unowned key: adopted, and
    # kept valid until it goes unused for the idle window (GRPH-2812).
    successor_id: Mapped[str | None] = mapped_column(ForeignKey("api_keys.id"), nullable=True)
    # Adoption (GRPH-2722, migration 0301). On a NEW key: the unowned key it replaces; the
    # new key's first successful call supersedes that one. NULL = not an adoption successor.
    # The key that asked for this one to be minted (a bench run's key). Set, this key is
    # refused as soon as that key is revoked, expired or gone. NULL = not minted on a key's say.
    minted_by_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    adopts_key_id: Mapped[str | None] = mapped_column(
        ForeignKey("api_keys.id"), nullable=True, index=True)
    # On an OLD (unowned) key: why the last adoption of it failed, and when. NULL = no
    # failure recorded — not "adopted"; a key nobody tried to adopt reads the same.
    adoption_error: Mapped[str | None] = mapped_column(String, nullable=True)
    adoption_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When this unowned key's 30-day idle window started (GRPH-2722). Migration 0301
    # stamps it to the moment owners shipped, so a key last used before that still
    # authenticates on ship day; adoption restarts it. NULL = the window has not started;
    # `lapse_act` does not revoke. Owned keys leave this NULL.
    unowned_idle_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="api_keys", foreign_keys=[user_id])


class SyncState(Base):
    """Per-PRD last-synced snapshot for the Drive/filesystem sync — powers conflict
    detection (flag when both sides changed since last sync). Keyed as a PRD is, by project
    and id: two projects on one box may each hold `PRD-2` (GRPH-3149)."""

    __tablename__ = "sync_state"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    prd_id: Mapped[str] = mapped_column(String, primary_key=True)
    file_name: Mapped[str] = mapped_column(String, default="")
    last_hash: Mapped[str] = mapped_column(String, default="")
    # The store object's hash (sha256 of its bytes) after the last sync (GRPH-3017): a run
    # reads the body only when the listed hash differs. "" matches nothing.
    object_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SyncStorageConfig(Base):
    """This box's sync storage (GRPH-1320). ONE row, no `project_id`: a box fact.

    `folder_path` is the whole setup — a local folder, not an account; pointing it at a Google
    Drive Desktop folder is how Drive is reached. Each project syncs `<folder>/<project_id>/PRDs`.
    `blob_dir` holds content-addressed bytes (`<blob_dir>/<aa>/<sha256>`); the ledger row is the
    record. Empty means the default under `settings.sync_dir`. `id` is always
    `services/sync_storage.SINGLETON_ID`. The `last_*` columns are what the last run said.
    """

    __tablename__ = "sync_storage_config"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    folder_path: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                             nullable=False)
    blob_dir: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                          nullable=False)
    #: `` (never run) | ok | failed | not_run (folder unreadable). A failed export rolls nothing back.
    last_export_status: Mapped[str] = mapped_column(String(16), default="", server_default="",
                                                    nullable=False)
    last_error: Mapped[str] = mapped_column(String(400), default="", server_default="",
                                            nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)
    # Publish destination on this box (GRPH-1761). One pair for the deployment, beside the
    # folder path. `destination_source` is `` (unset) | local | org. `previous_path` is the
    # path a link replaced; it is shown and never used as the next publish target. Empty
    # pull state means this box has not pulled, which is not the same as a pull that got
    # no answer (`unknown`).
    repo_path: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                           nullable=False)
    repo_branch: Mapped[str] = mapped_column(String(255), default="", server_default="",
                                             nullable=False)
    previous_path: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                               nullable=False)
    received_url: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                              nullable=False)
    received_branch: Mapped[str] = mapped_column(String(255), default="", server_default="",
                                                 nullable=False)
    destination_source: Mapped[str] = mapped_column(String(16), default="", server_default="",
                                                    nullable=False)
    publish_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    destination_pull_state: Mapped[str] = mapped_column(
        String(16), default="", server_default="", nullable=False)
    destination_pull_reason: Mapped[str] = mapped_column(
        String(400), default="", server_default="", nullable=False)
    # Publish credential (GRPH-1762). `credential_mode` is `` (not set) | file | git. `git`
    # means the box uses whatever credential its git installation already has for the remote;
    # `file` names a file on this box. The path and the bytes never leave the box: no
    # response, console push, repo file or publish error carries them. A destination change
    # that turns publishing off leaves both columns as they are.
    credential_mode: Mapped[str] = mapped_column(String(8), default="", server_default="",
                                                 nullable=False)
    credential_path: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                                 nullable=False)
    # Last publish result (GRPH-1765). `publish_result` empty: no push has finished, shown as
    # `not_run`. The `published_*` columns are the last commit this box published; a failed
    # push leaves them as they were. `previous_url`/`previous_branch` are the org pair an
    # unlink or a changed URL replaced — shown, never a publish target.
    publish_result: Mapped[str] = mapped_column(String(32), default="", server_default="",
                                                nullable=False)
    publish_reason: Mapped[str] = mapped_column(String(400), default="", server_default="",
                                                nullable=False)
    publish_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_commit: Mapped[str] = mapped_column(String(64), default="", server_default="",
                                                  nullable=False)
    published_remote: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                                  nullable=False)
    published_branch: Mapped[str] = mapped_column(String(255), default="", server_default="",
                                                  nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    previous_url: Mapped[str] = mapped_column(String(1024), default="", server_default="",
                                              nullable=False)
    previous_branch: Mapped[str] = mapped_column(String(255), default="", server_default="",
                                                 nullable=False)
    # Last rule-pull outcome the push consults (GRPH-1764). Empty is "no failure
    # remembered": the ledger's not_pulled or pulled stands, which is not the same as
    # `unknown` (a pull that failed — specs wait until a later pull succeeds) or
    # `not_published` (a pull that returned no version). Not the destination pull.
    rule_pull_state: Mapped[str] = mapped_column(String(16), default="", server_default="",
                                                 nullable=False)
    rule_pull_reason: Mapped[str] = mapped_column(String(400), default="", server_default="",
                                                  nullable=False)


class CiPullNote(Base):
    """One sentence the CI pull loop stored for every worker (GRPH-1822).

    The loop runs in the leader process. `GET /health` and the done refusal run
    on whichever worker the request hits. A module global is true in one process
    of N, so the sentence lives here.

    `key` is `__last_error__` for the loop's last error, or `owner/repo@sha` for
    one head. A missing last-error row means no pass has finished — not the same
    as a row whose `body` is empty, which is a pass that read what it needed.
    An observation row exists only while that head has a reason and no
    `suite_green` yet.
    """

    __tablename__ = "ci_pull_notes"

    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    body: Mapped[str] = mapped_column(Text, default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CodeSyncState(Base):
    """Per-project manifest of the code graph last pushed to the linked cloud tenant (AL-139):
    `manifest` is {path: content_hash} of what the cloud confirmed — the diff base for an
    incremental, resumable push. Updated per confirmed batch so an interrupted push resumes."""

    __tablename__ = "code_sync_state"

    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    manifest: Mapped[dict] = mapped_column(JSON, default=dict)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SpecPublish(Base):
    """The version of each PRD this box last published to the console (GRPH-1676).

    One row per published PRD: the `base_hash` the console confirmed. A PRD whose current
    hash differs is published on the next sync; a row whose PRD is gone, or whose project
    stopped publishing specs, is purged from the console and then dropped here. The project
    name rides on the row because a purge must still name the project after it is deleted."""

    __tablename__ = "spec_publish"

    prd_id: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String)

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "prd_id", name="pk_spec_publish"),
    )
    project_name: Mapped[str] = mapped_column(String, default="", server_default="")
    base_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    #: Spec sync protocol 2 (GRPH-2531): the console's `base_hash` for the version this box
    #: holds — the `parent_hash` of its next push. `base_hash` above is then the hash of the
    #: body as it was at the last sync, so a body that hashes differently is an unpushed change.
    #: Empty until a protocol 2 console answered for the spec.
    held_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Spec sync protocol 2: when this spec is not on the console. Set when a pull came back
    #: without it (GRPH-2532) or a push was refused `unknown_parent` (GRPH-2536) — the console
    #: purged it or never held that parent. The box keeps its PRD and does not push it again
    #: by itself. NULL = on the console as far as the box knows; a pull that serves it clears it.
    not_on_console_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class SpecReview(Base):
    """A security review of one system spec version at one code commit (GRPH-3470, P165).

    A record, not spec text: an approved version is locked and a review can come later, so
    recording one never makes a spec version. `sound` and `not_checked` are both required
    and non-empty — a review never reads as "secure" without saying what it left unread."""

    __tablename__ = "spec_reviews"
    __table_args__ = (Index("ix_spec_reviews_spec", "project_id", "slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    slug: Mapped[str] = mapped_column(String)
    spec_version: Mapped[str] = mapped_column(String)
    commit: Mapped[str] = mapped_column(String)
    reviewer: Mapped[str] = mapped_column(String, default="", server_default="")
    sound: Mapped[list] = mapped_column(JSON)
    not_checked: Mapped[list] = mapped_column(JSON)
    # GRPH-3472: what was reviewed, statements that are not true, decisions for the owner,
    # and each section's hash at review time (so a later version names what changed).
    model: Mapped[str] = mapped_column(String, default="", server_default="")
    independent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    not_true: Mapped[list | None] = mapped_column(JSON, nullable=True)
    decisions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    section_hashes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # GRPH-3469: fingerprints this review submitted, including ones already stored, so a
    # finding recorded again is not shown as carried forward.
    submitted_fingerprints: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SpecReviewSetting(Base):
    """A system spec's `security review` setting (GRPH-3465, P165): required or not.

    One row per spec slug, written only when a person sets it. Without a row the setting is
    the proposal computed from the spec. Turning it off needs `reason`, shown with `set_by`."""

    __tablename__ = "spec_review_settings"
    __table_args__ = (Index("ux_spec_review_settings_spec", "project_id", "slug", unique=True),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    slug: Mapped[str] = mapped_column(String)
    required: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    reason: Mapped[str] = mapped_column(String, default="", server_default="")
    set_by: Mapped[str] = mapped_column(String, default="", server_default="")
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SpecFinding(Base):
    """One finding of a security review (GRPH-3471, P165).

    `summary` is what the spec section, exports and tickets say. `details` is how the problem
    works: kept on the box, shown only to people who can write, and never placed in a
    published or exported spec, a pull request, a ticket or a console report. `fingerprint`
    (severity + summary) is what makes recording the same review twice file nothing new."""

    __tablename__ = "spec_findings"
    __table_args__ = (Index("ix_spec_findings_spec", "project_id", "slug"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    slug: Mapped[str] = mapped_column(String)
    review_id: Mapped[str] = mapped_column(ForeignKey("spec_reviews.id"))
    severity: Mapped[str] = mapped_column(String)
    summary: Mapped[str] = mapped_column(String)
    details: Mapped[str] = mapped_column(String, default="", server_default="")
    fingerprint: Mapped[str] = mapped_column(String)
    item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # GRPH-3472: where in the spec, how it was confirmed, what to do, and how it ended.
    spec_part: Mapped[str] = mapped_column(String, default="", server_default="")
    confirmation: Mapped[str] = mapped_column(String, default="not confirmed",
                                              server_default="not confirmed")
    recommendation: Mapped[str] = mapped_column(String, default="", server_default="")
    state: Mapped[str] = mapped_column(String, default="open", server_default="open")
    fixed_by_item: Mapped[str | None] = mapped_column(String, nullable=True)
    accepted_by: Mapped[str | None] = mapped_column(String, nullable=True)
    accepted_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    accepted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RemoteSpec(Base):
    """A spec whose home is ANOTHER deployment, as last read from the console (GRPH-1677).

    Read-only on this box: never a `Prd` row, so nothing here can be edited, approved or
    decomposed. `home` names the deployment that owns it and `base_hash` is the version it
    published. Replaced whole on each pull. Against a protocol 1 console a spec it stops
    serving is dropped; against a protocol 2 console (GRPH-2532) the copy is kept and
    `not_on_console_at` says when the pull first came back without it."""

    __tablename__ = "remote_spec"

    prd_id: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String)

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "prd_id", name="pk_remote_spec"),
    )
    project_name: Mapped[str] = mapped_column(String, default="", server_default="")
    title: Mapped[str] = mapped_column(String, default="", server_default="")
    home: Mapped[str] = mapped_column(String, default="", server_default="")
    base_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    body: Mapped[str] = mapped_column(Text, default="", server_default="")
    pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    not_on_console_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class SyncProject(Base):
    """A local project mapped to a cloud project (GRPH-1517, P67 L4). A project with no row is
    local only. `last_push_result` is `ok | refused | unknown`, with `last_push_reason`; both
    are null until the first push, which reads as *pending* (mapped, never pushed)."""

    __tablename__ = "sync_project"

    local_project_id: Mapped[str] = mapped_column(String, primary_key=True)
    #: "" on a migrated key link: the key was pinned to one cloud project server-side and the
    #: box never learned its id. The mapping still exists, so the project keeps pushing.
    cloud_project_id: Mapped[str] = mapped_column(String, default="", server_default="")
    #: The cloud project's tag (GRPH-1562), shown as `☁ TAG`. Written when the project is
    #: mapped and refreshed on every projects read; "" (or null) until known, shown `☁ ?`.
    cloud_project_tag: Mapped[str | None] = mapped_column(
        String, default="", server_default="", nullable=True)
    #: `digests` (today's push; the default, including every row that predates GRPH-1733)
    #: or `sync` (full replica, D2). Local-only is the absence of a row, not a third value.
    sync_level: Mapped[str] = mapped_column(
        String, default="digests", server_default="digests", nullable=False)
    #: What the cloud may propose back: `read_only`, `comments` (default, D4), `proposals`.
    cloud_permission: Mapped[str] = mapped_column(
        String, default="comments", server_default="comments", nullable=False)
    #: Who turned full sync on, and when (D8). Sync keeps running after that person leaves;
    #: these columns are the audit, not a grant. Null on a row that was never opted in.
    enabled_by: Mapped[str | None] = mapped_column(String, nullable=True)
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: A purge the console has not confirmed (GRPH-1738). ``digests`` or ``local`` is the
    #: level waiting on ``DELETE`` 200. Null means no purge is owed — a different fact
    #: from a purge that succeeded, which clears this and the manifest together.
    pending_purge: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Exclusive cursor for `GET /api/sync/proposals`. Empty until the first page.
    #: A 304 does not clear it: the console sends no cursor on an idle poll.
    proposal_cursor: Mapped[str] = mapped_column(
        String, default="", server_default="", nullable=False)
    #: `ETag` from the last proposal page. Sent back as `If-None-Match`.
    proposal_etag: Mapped[str | None] = mapped_column(String, nullable=True)
    #: When this box last attempted a proposal pull. The next poll is this plus
    #: the interval `poll_interval` computes (60s, or 10s while a decision is open).
    proposal_polled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: Set by `after_push` so the next pass pulls immediately. Cleared when a
    #: pull is attempted, including one the console did not answer.
    proposal_pull_now: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    last_push_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_push_result: Mapped[str | None] = mapped_column(String, nullable=True)
    last_push_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    #: ``429`` answers to entity pushes in a row, and the last ``Retry-After`` (GRPH-2803).
    rate_limit_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False)
    rate_limit_retry_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: When the wait after an unanswered push ends. Stored so any worker can report it.
    push_held_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: The console's choice for this project (GRPH-1978, GBC-P23): ``full``, ``summaries``,
    #: or null — not read yet, or the console sent null. Both null and ``summaries`` count as
    #: ``summaries``. The console narrows the box's ``sync_level``; it never widens it.
    console_sync: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Is this box the project's home on the console? Null is "the console did not say",
    #: which pushes as before; only an explicit false stops ``prd``/``comment``/``wait``.
    console_home: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: May this box share host names, recommendations and arbiter status with the console
    #: (GRPH-3438)? Off for every row. Only a box admin changes it; it adds to full sync and
    #: never changes the level. Read it through `project_sync_lifecycle.details_may_go_out`.
    share_details: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    #: The ``effective_sync`` the console last answered 200 to, for this mapping. Null until
    #: the first report. Holders go out only while this is ``full``.
    reported_sync: Mapped[str | None] = mapped_column(String, nullable=True)
    #: GRPH-3440: the ``sends`` list (comma-joined, sorted) and the ``detail_sharing`` value the
    #: console last answered 200 to. Null: never reported. Gates open only while these say so;
    #: sharing turned off leaves "on" here until a report is confirmed, so Settings can say the
    #: deletion is not confirmed.
    reported_sends: Mapped[str | None] = mapped_column(String, nullable=True)
    reported_detail_sharing: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=True)


class SyncOutbox(Base):
    """One dirty entity waiting to be pushed (GRPH-1733, P89 D11).

    The primary key is the entity, so a later change updates this row instead of inserting
    another. That collapse is what keeps the outbox inside its 100 MB cap: the table holds
    at most one row per entity, however many times the entity changes before the flush.

    `change_class` is the best pending change (`status`, `new`, `edit`, `history`). It is
    not in the column list the slice named, and it has to be stored anyway: once several
    changes have collapsed into this row, the class is no longer recoverable from the
    version and the hash, and `due()` orders by it.
    """

    __tablename__ = "sync_outbox"

    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String, primary_key=True)
    entity_id: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    hash: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    dirty_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_dirty_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    parked_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    parked_contract: Mapped[str | None] = mapped_column(String, nullable=True)
    change_class: Mapped[str] = mapped_column(
        String, nullable=False, default="edit", server_default="edit")


class SyncManifest(Base):
    """What the console has confirmed for one entity (GRPH-1733).

    The flush writes this after a batch is accepted. Capture does not. A missing row means
    the entity has never been confirmed, which is a different fact from an empty hash.
    """

    __tablename__ = "sync_manifest"

    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String, primary_key=True)
    entity_id: Mapped[str] = mapped_column(String, primary_key=True)
    # The wire version confirmed by the console: a counter in 0..2^53-1
    # (GRPH-1815). BIGINT because this column once held the 63-bit hash
    # version_of() returned, and INTEGER overflowed on confirm (GRPH-1768).
    # sync_outbox.version stays the capture counter, not this value.
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    hash: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SyncProposal(Base):
    """One cloud proposal this box has already decided (GRPH-1737, P89 D10).

    The id is the console's proposal id. The row is written in the same
    transaction as the apply, so a re-delivery finds it and does not apply
    again. `reported` stays false until `POST /api/sync/proposals/outcomes`
    accepts this status. A failed report is retried from this row; the apply
    is not.
    """

    __tablename__ = "sync_proposal"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    # The item's wire version when the proposal conflicted. BIGINT so a row
    # written while versions were 63-bit hashes still loads (GRPH-1768).
    current_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reported: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=True)


class SyncLink(Base):
    """Instance-wide link to a cloud tenant (AL-141) — the web-managed counterpart of the
    `graphban link` CLI. A self-hosted box pushes its code graph to `cloud_url`,
    authenticating with a `sync`-scoped org key held encrypted at rest (`api_key_enc`, the
    same Fernet-at-rest as provider BYOK keys). Singleton (`id="instance"`); a blank
    `cloud_url` means not linked — a pure local-only tool that never reaches out (the D2
    default). When present it OVERRIDES the env `SYNC_CLOUD_URL`/`SYNC_API_KEY`, so linking
    from the UI wins over a baked-in env link."""

    __tablename__ = "sync_link"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="instance")
    cloud_url: Mapped[str] = mapped_column(String, default="")
    api_key_enc: Mapped[str] = mapped_column(String, default="")  # Fernet token; never returned raw
    org: Mapped[str] = mapped_column(String, default="")  # optional label shown in the UI
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # ---- the deployment link (GRPH-1517, P67 §6 L2/L6) ----
    #: The console the engineer signs in to. `cloud_url` stays the push target.
    console_url: Mapped[str] = mapped_column(String, default="", server_default="")
    #: The engineer who approved the device code. With `org` it is the link's identity.
    linked_email: Mapped[str] = mapped_column(String, default="", server_default="")
    #: The deployment token, encrypted with SECRET_ENCRYPTION_KEY. Never returned.
    token_enc: Mapped[str] = mapped_column(String, default="", server_default="")
    #: The console's id for the deployment `token_enc` belongs to (GBC-88), from the approved
    #: poll. Sent as `previous_deployment_id` on the next sign-in so approving it revokes
    #: exactly this deployment. "" when no token is held or the console did not say.
    deployment_id: Mapped[str] = mapped_column(String, default="", server_default="")
    #: The sign-in in flight: encrypted JSON `{console_url, device_code}` written by
    #: `link/start`. Cleared by an approved poll; refused and unknown leave it alone.
    pending_device_enc: Mapped[str] = mapped_column(String, default="", server_default="")
    #: GRPH-3407: the repository scan categories the latest box-push receipt advertised, as a
    #: comma list. Kept here so every API worker and a restart read the same value. Cleared by
    #: linking and unlinking.
    scan_categories: Mapped[str] = mapped_column(String, default="", server_default="")
    #: Migrated rows only (L6): the old link key, encrypted, as it was in `api_key_enc`.
    #: Non-empty means `status.legacy`. An approved sign-in clears it.
    legacy_key: Mapped[str] = mapped_column(String, default="", server_default="")
    #: PRD-41 D11: the same toggle as org `telemetry_share`, worded for a self-hosted
    #: operator. Off by default. The hosted path stays on Organization; this is the
    #: instance that posts rollups over the sync credential.
    telemetry_share: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    last_contribution_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    last_contribution_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_floors: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_redacted_models: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_snapshot_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: GRPH-2304: the tier-routing savings rows the last contribution carried, exactly as
    #: sent, so the sync page can show what left the box. Null before the first post.
    last_savings_rows: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: This box's stable identity for registration (GRPH-2108, P109). Minted once by
    #: `services/registration.py:deployment_id` — the console `deployment_id` above when the
    #: box is already linked, else a fresh uuid — and never changed after, so every
    #: registration from this box names the same deployment. Never derived from hostname/IP.
    instance_id: Mapped[str] = mapped_column(String, default="", server_default="")
    #: GRPH-3440: did the console's last box-push receipt list `triage_facts` / `detail_sharing`?
    #: Kept with the link so a restart or a second worker still knows before any new receipt;
    #: forgotten when the box links to another console.
    triage_facts_seen: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    detail_sharing_seen: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class LinearIntegration(Base):
    """Per-org Linear OAuth link (PRD-P10 §Linear integration adapter).

    One row per org ↔ Linear workspace. The access token and webhook secret are
    encrypted at rest via ``security.secrets`` — the same Fernet path as provider
    BYOK keys. The tracker is authoritative: this adapter reads issues, subscribes
    to webhooks, and writes back only the constrained set (status, comments, assignee).

    ``org_id`` mirrors ``Credential.org_id``: NULL on self-host (one workspace, no
    tenant boundary), populated on hosted installs so one org's Linear link cannot
    reach another's.
    """

    __tablename__ = "linear_integrations"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # linteg_...
    org_id: Mapped[str | None] = mapped_column(
        ForeignKey("organizations.id"), nullable=True, index=True
    )
    access_token_enc: Mapped[str] = mapped_column(String, default="")
    webhook_secret_enc: Mapped[str] = mapped_column(String, default="")
    workspace_id: Mapped[str] = mapped_column(String, default="")
    workspace_name: Mapped[str] = mapped_column(String, default="")
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    last_sync_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_webhook_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @property
    def token_set(self) -> bool:
        return bool(self.access_token_enc)


class SyncFingerprint(Base):
    """Outbound write fingerprint for echo suppression (PRD-P10 / GRPH-188).

    When the hub writes back to the tracker (status, assignee, comment), it records
    a fingerprint keyed by (link_id, issue_id, field, expected_version). When the
    tracker's webhook echoes that same change back, the fingerprint matches and the
    hub drops it — only unrecognized changes count as real external edits.

    Do NOT confuse with IdempotencyKey: that maps agent create-tool retries; this
    maps outbound tracker writes.
    """

    __tablename__ = "sync_fingerprints"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    link_id: Mapped[str] = mapped_column(
        ForeignKey("tracker_links.id"), nullable=False, index=True
    )
    issue_id: Mapped[str] = mapped_column(String, nullable=False)
    field: Mapped[str] = mapped_column(String, nullable=False)
    expected_version: Mapped[str] = mapped_column(String, nullable=False)
    write_token: Mapped[str] = mapped_column(String, nullable=False)
    consumed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_sync_fingerprints_lookup", "link_id", "issue_id", "field"),
    )


class TrackerMirror(Base):
    """Mirrored issue state from the external tracker (PRD-P10 / GRPH-188).

    The hub stores the latest snapshot of each mirrored issue. Reconcile diffs
    incoming Linear state against this to detect external edits. Tracker-owned
    fields (title, description, status, assignee) apply on the hub immediately;
    Graphban-only fields (local links, provenance, memory) are never overwritten.
    """

    __tablename__ = "tracker_mirror"

    issue_id: Mapped[str] = mapped_column(String, primary_key=True)
    link_id: Mapped[str] = mapped_column(
        ForeignKey("tracker_links.id"), nullable=False, index=True
    )
    tracker_kind: Mapped[str] = mapped_column(String, default="linear")
    identifier: Mapped[str] = mapped_column(String, default="")
    title: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_status: Mapped[str] = mapped_column(String, default="backlog")
    assignee_id: Mapped[str | None] = mapped_column(String, nullable=True)
    assignee_name: Mapped[str] = mapped_column(String, default="")
    labels: Mapped[list] = mapped_column(JSON, default=list)
    tracker_updated_at: Mapped[str] = mapped_column(String, default="")
    version: Mapped[str] = mapped_column(String, default="")
    url: Mapped[str] = mapped_column(String, default="")
    mirrored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Alert(Base):
    """An inbox row for one user (GRPH-P75 D4). The only kind is `response_needed`: a decision
    wait was handed to a person. `item_id` is the wait; answering it sets `cleared_at`."""

    __tablename__ = "alerts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String, default="response_needed")
    item_id: Mapped[str] = mapped_column(String, index=True)
    title: Mapped[str] = mapped_column(String, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Drain notices (GRPH-1913, P99): `drain_drained` / `drain_stalled` rows carry the PRD and no
    # wait (`item_id` is ""). NULL on every `response_needed` row. `pushed_at` is when Web Push
    # last fired for this row, read by the 30-minute throttle.
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WatcherReport(Base):
    """A standing watcher's latest cycle in a project (GRPH-2342): one row per watcher tag.

    The watcher posts each cycle with its own `--every`; Home reads the stuck watcher's row to
    say "unknown, watcher not reporting" instead of a zero stalled-drain count when the last
    report is older than that interval plus the restart margin."""

    __tablename__ = "watcher_reports"

    project_id: Mapped[str] = mapped_column(String, primary_key=True)
    watcher: Mapped[str] = mapped_column(String, primary_key=True)
    event: Mapped[str] = mapped_column(String(32), default="")
    every_seconds: Mapped[int] = mapped_column(Integer, default=0)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DecomposeJob(Base):
    """One `decompose_prd` call that may outlive its request (GRPH-2377).

    In the database, not process memory, because the API runs several worker processes on
    Postgres and a resend or a poll lands on whichever one is free. `live_key` is the call's
    hash while the job answers a resend and null afterwards; it is unique, so the insert is
    the claim and only one worker runs a given call. `heartbeat_at` is written by the worker
    while it runs: a `running` row whose heartbeat stopped is a job whose process died.
    `prd_id` is not a foreign key — the row is gone within the hour and must not hold a PRD."""

    __tablename__ = "decompose_jobs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    live_key: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    creates: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running|done|failed|lost
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PushSubscription(Base):
    """One browser's Web Push subscription for a user (GRPH-1528, P75 D4). A user may have
    several. A 404/410 from the push service deletes the row; any other failure sets
    `failed_at` and keeps it."""

    __tablename__ = "push_subscriptions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    endpoint: Mapped[str] = mapped_column(Text)
    p256dh: Mapped[str] = mapped_column(String, default="")
    auth: Mapped[str] = mapped_column(String, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VapidKey(Base):
    """The generated VAPID key pair for browser push (GRPH-1582). One row under the fixed id
    `vapid`, so workers starting at once race to one winner. `private_key` is stored through
    `security.secrets.encrypt`. Never rotated by the server: a new pair invalidates every
    browser subscription, so only the VAPID_* environment variables replace it."""

    __tablename__ = "vapid_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    public_key: Mapped[str] = mapped_column(String)
    private_key: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TlsAuthority(Base):
    """The box's own certificate authority and its current server leaf (GRPH-1634, P83 D2).
    One row under the fixed id `box`, so workers starting at once race to one winner. Both
    private keys are stored through `security.secrets.encrypt`; no API returns either."""

    __tablename__ = "tls_authority"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    ca_cert: Mapped[str] = mapped_column(Text)
    ca_key: Mapped[str] = mapped_column(Text)
    ca_not_after: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    leaf_cert: Mapped[str] = mapped_column(Text, default="")
    leaf_key: Mapped[str] = mapped_column(Text, default="")
    leaf_names: Mapped[str] = mapped_column(Text, default="[]")  # JSON list the leaf covers
    leaf_not_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    leaf_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TlsName(Base):
    """A name the box's certificate covers and Caddy may ask for (GRPH-1634). `source` is
    auto|operator; `origin` is hostname | network address | seen as Host | operator."""

    __tablename__ = "tls_names"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    source: Mapped[str] = mapped_column(String)
    origin: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TlsCustom(Base):
    """Tier 2/3 certificate (GRPH-1637, P83 D3): an uploaded chain + key, or a Let's Encrypt
    request. One row under the fixed id `box`. The uploaded key goes through
    `security.secrets.encrypt`; no API returns it. `state` is active | expired | pending |
    failed. `redirect_on` is the http->https switch, meaningful only while a tier 2/3 is active."""

    __tablename__ = "tls_custom"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String)  # upload | letsencrypt
    state: Mapped[str] = mapped_column(String)
    box_address: Mapped[str] = mapped_column(String)
    cert_chain: Mapped[str] = mapped_column(Text, default="")
    cert_key: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String, default="")
    not_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    warnings: Mapped[str] = mapped_column(Text, default="[]")  # JSON list of codes
    redirect_on: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class McpSignin(Base):
    """The one address MCP clients sign in at (GRPH-3068, P148 Discovery). One row under the
    fixed id `box`, like `tls_custom`. `address` is the https origin an admin chose in
    Settings, HTTPS; empty means "the HTTPS address the box reports". Every address in the
    OAuth metadata is built from it, never from a request's Host header."""

    __tablename__ = "mcp_signin"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    address: Mapped[str] = mapped_column(String(300), default="")
    # GRPH-3069, P148 Client registration: an admin may turn Client ID Metadata Documents
    # off (a box with no internet access cannot fetch them); the box then advertises dynamic
    # registration only.
    metadata_documents: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    updated_by: Mapped[str] = mapped_column(String, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthClient(Base):
    """An MCP client that may ask a person to sign in (GRPH-3069, P148 Client registration).

    `kind` is `metadata` — `client_id` is the https address of its Client ID Metadata
    Document, fetched and cached here (`fetched_at`) — or `dynamic`, registered through
    `POST /api/oauth/register` (RFC 7591) with a random `client_id`. A dynamic client nobody
    approved (`approved_at` empty) is refused once `expires_at` has passed: one day after it
    registered. `redirect_uris` must be matched exactly, except a loopback address's port.
    Public clients only: no secret is issued or stored."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # metadata | dynamic
    client_name: Mapped[str] = mapped_column(String(200), default="")
    client_uri: Mapped[str] = mapped_column(String(512), default="")
    redirect_uris: Mapped[list] = mapped_column(JSON, default=list)
    registered_from: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthConnection(Base):
    """One person's approval of one client for one project (GRPH-3069 adds the table; P148
    Approval fills it). `scope` is what the person approved (`mcp:read` or `mcp:read
    mcp:write`); `revoked_at` ends this one connection without touching any other."""

    __tablename__ = "oauth_connections"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    scope: Mapped[str] = mapped_column(String(100), default="mcp:read")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OAuthToken(Base):
    """A credential issued on a connection (GRPH-3069 adds the table; P148 Tokens fills it):
    `kind` is `code` (single use, `used_at`), `access` or `refresh`. Only the SHA-256 of the
    secret is stored (`token_hash`). A code carries the `redirect_uri` and PKCE
    `code_challenge` it was issued for."""

    __tablename__ = "oauth_tokens"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_connections.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # code | access | refresh
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    redirect_uri: Mapped[str] = mapped_column(String(1000), default="")
    code_challenge: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GitHubApp(Base):
    """The org's own GitHub App, connected to this box (GRPH-2631, P134). ONE row under the
    fixed id `box`, like `TlsAuthority`: the App is a fact about the deployment, not about a
    project, and every drain host serving any of its projects acts as the same App.

    `private_key` goes through `security.secrets.encrypt` and no API returns it — only
    `key_fingerprint`, which is stored beside it so the page can name the key even when
    `SECRET_ENCRYPTION_KEY` has been rotated and the ciphertext no longer opens.

    The manifest flow's CSRF `state` lives here too, single-use and expiring: the callback is
    a browser redirect from GitHub and carries no bearer token, so the state is the only thing
    tying it to the operator who started the flow.

    `reach` is the last measured answer per repository, not a live read. Opening the page must
    not spend the App's own rate allowance, and "never checked" has to stay distinguishable
    from "checked, and the App is not installed there".
    """

    __tablename__ = "github_app"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    app_id: Mapped[str] = mapped_column(String(32), default="", server_default="", nullable=False)
    slug: Mapped[str] = mapped_column(String(120), default="", server_default="", nullable=False)
    name: Mapped[str] = mapped_column(String(120), default="", server_default="", nullable=False)
    #: The org login the App was created in. The App belongs to that org, not to Graphban.
    owner: Mapped[str] = mapped_column(String(120), default="", server_default="", nullable=False)
    html_url: Mapped[str] = mapped_column(String(300), default="", server_default="", nullable=False)
    private_key: Mapped[str] = mapped_column(Text, default="", server_default="", nullable=False)
    key_fingerprint: Mapped[str] = mapped_column(String(120), default="", server_default="",
                                                nullable=False)
    key_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    manifest_state: Mapped[str] = mapped_column(String(64), default="", server_default="",
                                               nullable=False)
    manifest_org: Mapped[str] = mapped_column(String(120), default="", server_default="",
                                              nullable=False)
    #: Who started the flow. The callback is a browser redirect with no bearer token, so this
    #: is the only way the connection it completes is attributed to a person rather than to
    #: nobody — an audit row with an empty actor reads as "no one did this".
    manifest_started_by: Mapped[str] = mapped_column(String, default="", server_default="",
                                                     nullable=False)
    manifest_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                                 nullable=True)
    #: `{"owner/repo": {state, installation_id, detail}}` from the last reach check.
    reach: Mapped[dict] = mapped_column(JSON, default=dict)
    reach_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reach_problem: Mapped[str] = mapped_column(String(300), default="", server_default="",
                                               nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class IdempotencyKey(Base):
    """Maps an agent-supplied idempotency key to the resource a create tool produced,
    so a retried call returns the original resource instead of a duplicate."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    tool: Mapped[str] = mapped_column(String)
    resource_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Event(Base):
    """Append-only audit log: who did what, when (AL-43). One row per accepted
    mutation, written at the boundary (MCP dispatcher + REST) so the actor's
    identity is captured — the ledger in Graphban."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor_type: Mapped[str] = mapped_column(String)  # user | apikey | system
    actor_id: Mapped[str] = mapped_column(String, default="")
    actor_label: Mapped[str] = mapped_column(String, default="")  # display name/handle
    surface: Mapped[str] = mapped_column(String)  # mcp | rest | public
    action: Mapped[str] = mapped_column(String)  # e.g. create_item, revoke_api_key
    target_type: Mapped[str] = mapped_column(String, default="")
    target_id: Mapped[str] = mapped_column(String, default="")
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class AgentCall(Base):
    """One accepted-or-refused MCP call, attributed to the AGENT that made it (PRD-34 D2).

    Telemetry, not the audit ledger. `Event` is one row per accepted MUTATION, attributed to
    the credential and kept forever (AL-43). This table is every call — reads included, which
    is most of what a working agent does — attributed to the agent, and swept by age
    (`AGENT_CALL_RETENTION_DAYS`). Growing `events` ten-fold with reads would change what
    Activity is; a feed that skipped reads would show the same idle roster Live already does.

    `agent_id` is NULL when the call could not be attributed (D3): no `agent_id` argument and
    no single live agent on the connection. That row still counts, per credential — the board
    shows the number rather than guessing which agent on a shared key made the call.

    `target` is ONE string from a per-tool allowlist (D4): an item id, a query, a path. Never
    the arguments, never the result. `files` is the only JSON column and it holds paths a
    `reported` row carried, nothing else.
    """

    __tablename__ = "agent_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True, index=True)
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"), index=True)
    source: Mapped[str] = mapped_column(String(16), default="observed")  # observed | reported
    tool: Mapped[str] = mapped_column(String(64), default="")
    target: Mapped[str] = mapped_column(String(120), default="")
    ok: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str | None] = mapped_column(String(200), nullable=True)
    files: Mapped[list | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_agent_calls_agent_ts", "agent_id", "ts"),
        Index("ix_agent_calls_project_ts", "project_id", "ts"),
    )


class FleetProfile(Base):
    """A user's harness taste (PRD-37 D3): which harnesses to consider, in order, and how to
    weigh the axes. One row per user with a NULL `project_id` is the default; a row naming a
    project overrides it there. Facts about harnesses live in the committed matrix and rules
    in `Project.fleet_policy`; this table holds only preference, which is why nothing here can
    add a harness the matrix lacks or keep one the policy removed.

    `defaults` is an ordered ALLOWLIST; empty means every matrix row is considered. `weights`
    is `{cost, quality, latency, locality}` each 0–1, normalised by the reader; a weight of 0
    is indifference, never exclusion — that is `excludes`. `mix` is a harness→share map
    (GRPH-865); null is winner-take-all. A mix never removes a row — that is policy.
    """

    __tablename__ = "fleet_profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    defaults: Mapped[list] = mapped_column(JSON, default=list)
    weights: Mapped[dict] = mapped_column(JSON, default=dict)
    excludes: Mapped[list] = mapped_column(JSON, default=list)
    #: PRD-41 D20: soft per-sign-off token target. Null means no target and rank-scaling
    #: applies (D16). A number here never removes a row — that is `fleet_policy.caps`.
    budget_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: GRPH-865: target share of recent matrix launches per harness. Null is no mix.
    mix: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: PRD-62 D6 (GRPH-1255): this user's capacity-routing rung order. Null follows the
    #: project policy's ladder. Read through `fleet_profiles.ladder_of`, which keeps only the
    #: rungs the policy allows: a profile reorders or drops rungs, it never adds one back.
    ladder: Mapped[list | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_fleet_profiles_user_project", "user_id", "project_id", unique=True),
    )


class TierOverride(Base):
    """One cell of a deployment's tier map: which model a harness runs for a tier (GRPH-1003).

    `fleet/src/gbfleet/matrix.toml` is TOML package data inside the published wheel, so before
    this a deployment could not retune its own fleet without a release. This row is the retune.

    **It is an override, never the source of truth** — the packaged matrix stays the default
    and this layers on top of it. Two consequences the shape carries rather than a comment
    promising:

    - A cell with no row resolves from the packaged matrix. Clearing the tier map DELETES rows,
      so "cleared" and "never set" are the same state and neither can read as an empty map —
      an empty tier map would silently route nothing, which is this repo's recurring defect
      class wearing a new hat.
    - `model` names a model the catalog already carries for this harness, refused at write time
      by `fleet_matrix.set_overrides`. Nothing here can add a harness or a model the committed
      facts do not name, which is the same containment `FleetProfile` states for taste.

    Per-project, like `fleet_policy`: the Fleet page is project-scoped and the supervisor reads
    it off the project's `fleet_status`. The cost is understood and deliberate — two boxes on
    the same release can route a wave differently, so anything reading a wave's routing must
    read this and never infer it from the wheel version.
    """

    __tablename__ = "tier_overrides"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    harness: Mapped[str] = mapped_column(String)
    tier: Mapped[str] = mapped_column(String)
    model: Mapped[str] = mapped_column(String)
    #: When this cell was last retuned. A map nobody can date is a map nobody can argue with.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("ix_tier_overrides_cell", "project_id", "harness", "tier", unique=True),
    )


class HarnessModelInventory(Base):
    """The models one harness offers on one machine, as the harness itself listed them (GRPH-2279).

    `models` is a JSON list, or NULL when the harness cannot be asked. NULL (unknown) and `[]`
    (the harness listed no models) are different facts and must stay different. `asked_at` is
    when the harness was asked, not when the report arrived: an older report never replaces a
    newer one.
    """

    __tablename__ = "harness_model_inventory"
    __table_args__ = (
        UniqueConstraint("project_id", "machine", "harness", name="uq_harness_model_inventory"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    machine: Mapped[str] = mapped_column(String(200))
    harness: Mapped[str] = mapped_column(String(80))
    binary_version: Mapped[str] = mapped_column(String(64), default="")
    models: Mapped[list | None] = mapped_column(JSON, nullable=True)
    asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Delegation(Base):
    """One delegation: what a planner asked for, and what turned up to do it (PRD-35).

    Written by `delegate` BEFORE the child exists — that is the point. The only trace of a
    delegation used to be `Agent.parent_agent_id`, set when the child registered, so a child
    that died first left nothing. `expired` (open past its own `lease_seconds`) is the third
    state this row exists to show.

    `requested_tier` is what the delegator typed; `declared_model` / `declared_tier` are
    copied from the child's `capabilities` at link time and never gate anything (D8).
    `outcome` and `closed_reason` are STORED at the event that produced them, because a
    historical attempt's ending cannot be re-derived from the item once a later attempt has
    moved it (D9). `open` / `claimed` / `expired` are derived from the row and the clock.
    """

    __tablename__ = "delegations"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    delegated_by: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    # The child, once a claim by a DECLARED child of `delegated_by` links it (D7): one that
    # registered with `parent_agent_id` (inside the delegator's turn) or on a seat the
    # delegator minted (a spawned process — which must NOT declare a parent, see
    # `register_agent`). `linked_by` says which: `parent` | `seat`.
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    linked_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    lane: Mapped[str] = mapped_column(String(16))            # frontend | backend | mixed
    requested_tier: Mapped[str] = mapped_column(String(16))  # cheap | frontier
    declared_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    declared_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    note: Mapped[str] = mapped_column(String(200), default="")
    # signed_off | bounced | blocked | released | stale_base — set once, at the transition.
    # `stale_base` is a drain that handed the child a base from before a dependency
    # merged (GRPH-2778). It is not a failed attempt and does not escalate.
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: GRPH-2786. `work` (a reviewer's bounce or a block on the work) or `delivery`
    #: (gbfleet CI red, conflict with the base, no PR / no commits). NULL on a bounce
    #: is unread as delivery: `tier_for` escalates it, the same as a work bounce.
    #: Released and stale-base rows leave this NULL; those outcomes already keep the tier.
    #: GRPH-3288. `dependency` is a block that wrote no commit while a dependency was
    #: still open, stored when the block is written so a later commit cannot reclassify it.
    failure_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The bounce reason copied at the outcome, so a later bounce cannot rewrite this
    #: attempt's listing (the S-attempt cap names each attempt's reason). Empty when
    #: the attempt did not bounce, except for the mark of a red head that reopened the item
    #: without a bounce (`delegation.on_red_hold`, GRPH-3210).
    bounce_reason: Mapped[str] = mapped_column(String, default="")
    # withdrawn (the owner re-delegated) | superseded (someone else claimed the item).
    closed_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    closed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Copied at write so `expired` is stable when the setting later changes (D18).
    lease_seconds: Mapped[int] = mapped_column(Integer, default=600)
    #: The delegator said, deliberately, that this item's prose reads like deployment work and
    #: the work is confined to the worktree anyway (GRPH-832). Recorded rather than merely
    #: checked: an acknowledgement nobody can look up afterwards is a dialog box, not a record.
    reach_acknowledged: Mapped[bool] = mapped_column(Boolean, default=False,
                                                     server_default=false())
    #: WHOSE item-level reach acknowledgement let this delegation through (GRPH-2727). The
    #: author recorded on `Item.reach_ack` when that acknowledgement — rather than the
    #: delegator's own `acknowledge_reach` argument — is what `_refuse_by_reach` honoured.
    #: NULL when no item acknowledgement was used (the delegator acknowledged it themselves,
    #: or the item's prose read clean). Recorded so a drain that never typed the argument can
    #: still say whose judgement it relied on.
    reach_ack_by: Mapped[str | None] = mapped_column(String, nullable=True)
    #: PRD-41 D5 / S2: the item's capabilities from touchpoints at `delegate` time. Copied
    #: onto `AttemptTelemetry.capabilities_at_delegate` at derive so the exit-time set can
    #: grow without losing what the resolver read.
    capabilities_at_delegate: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: GRPH-P105 D3: `decider` or `holdout` when this is the item's first delegation and the
    #: tier asked is the one the `delegation.tier` decider suggested; an `s`
    #: delegation's basis (`S_BASES`); `red_ci` when repeated red CI raised the tier (GRPH-3210); null otherwise. Copied
    #: onto `AttemptTelemetry.tier_source` at derive.
    tier_basis: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: GRPH-2315: the tier scorer head (`tier_for(...)["head"]`) that routed this delegation,
    #: set with `tier_basis`; null otherwise. Copied onto `AttemptTelemetry.tier_head`.
    tier_head: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        Index("ix_delegations_item_created", "item_id", "created_at"),
        Index("ix_delegations_delegator_created", "delegated_by", "created_at"),
    )


class BlockPiece(Base):
    """One piece of a block, as the block's child item (GRPH-2840, P141 "Ledger and telemetry").

    Addressed `<block item>/<piece>`, the name its `Block-Piece` commit line already uses. It
    is a row of its own and not an `items` row on purpose: a piece is never claimed, reviewed,
    merged or counted as PRD work by itself, and every reader of `items` (claim, backlog,
    coverage, a drain's open items) would otherwise have to know to leave it out.

    The block record in the block's description says what the pieces ARE. This row holds what
    happened to one. `services/pieces.py` is the only writer.
    """

    __tablename__ = "block_pieces"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    piece: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    job: Mapped[str] = mapped_column(Text, default="", server_default="")
    touchpoints: Mapped[list] = mapped_column(JSON, default=list)
    #: waiting | running | done.
    state: Mapped[str] = mapped_column(String(16), default="waiting", server_default="waiting")
    #: The latest attempt's. NULL is "no attempt recorded", not a default tier.
    tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    vendor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Every attempt, oldest first; `services/pieces.py` documents the shape.
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    #: `signed_off`, written when the block's review signs off. NULL while the block is open.
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("item_id", "piece", name="uq_block_piece"),)


class AttemptTelemetry(Base):
    """One finished delegation, as the thing that teaches (PRD-38 D1).

    `Delegation` records what was asked and what turned up; this records how it WENT, in the
    terms a comparison needs: what kind of work it was (lane, task class, size band), who ran
    it (vendor, model, binary version), how it ended, and — the field the whole table exists
    for — **how it came to be sampled**. A rate over attempts that were all somebody's first
    choice is a measurement of the preference, not of the harness, and `sampled` is what lets
    a reader see that rather than average it away (D6).

    Two writers, no ordering between them (D3). The server derives its half at the outcome
    event. The supervisor posts the rest: `chosen_*` before the child starts, keyed by the
    enrolment because no delegation is linked yet, and the runtime fields at child exit. Either
    may land first; whichever creates the row leaves the other half null. `derived_at` and
    `reported_at` say which halves arrived, so a missing number is legible as "not reported"
    rather than as a zero.

    Only FINISHED delegations keep a row. A runtime-only row whose delegation expires without
    an outcome is swept with it: an attempt that never ran teaches nothing about the harness,
    and keeping it would put the supervisor's failures in the harness's column.
    """

    __tablename__ = "attempt_telemetry"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # Null only while a launch post waits for its child to claim something. Unique, so the
    # route's upsert is the database's rule and not the service's habit.
    delegation_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    # How a launch post addresses a row that has no delegation yet.
    enrolment_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True, index=True)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True, index=True)
    #: GRPH-2840. The piece this attempt built, when it built one piece of a block; `item_id`
    #: is then the block. No delegation: a subagent has no seat.
    piece_id: Mapped[str | None] = mapped_column(ForeignKey("block_pieces.id"), nullable=True,
                                                 index=True)
    #: GRPH-2840. What the attempt was an attempt AT: NULL is a plain item, `piece` one piece
    #: of a block, `block` the block parent's own delegation, `unattributed` a piece attempt
    #: whose ending says nothing about the model that ran it. The last two are kept for their
    #: tokens and are in no measured cell: `harness.in_a_cell`.
    grain: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # ---- the runner (declared by the child, GRPH-732) ----
    vendor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: GRPH-2662. The model the vendor's usage record says ran, beside `model`, which
    #: stays the one the child declared. Null when that record could not be read — not
    #: a copy of the request, which would name a model that never ran.
    served_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    binary_version: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # ---- the work ----
    lane: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tier_requested: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tier_declared: Mapped[str | None] = mapped_column(String(16), nullable=True)
    task_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    size_band: Mapped[str | None] = mapped_column(String(1), nullable=True)
    #: PRD-41 D1: the set of §5 ids this attempt exercised. JSON list, never a primary
    #: label — a feature slice that touched a migration and a route contributes to both.
    capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: Touchpoints only, recorded at `delegate` (S2). Null in S1; the column exists so
    #: the exit-time set and the delegate-time set can differ without a second migration.
    capabilities_at_delegate: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: Supervisor-only (PRD-41 §6.1). Null until the exit post; a missing shape is not a
    #: zero-file diff.
    diff_shape: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    tool_errors: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt_no: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # ---- how it was sampled (D2) ----
    chosen_winner: Mapped[str | None] = mapped_column(String(96), nullable=True)
    chosen_runner_up: Mapped[str | None] = mapped_column(String(96), nullable=True)
    chosen_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: GRPH-P105 D3: how the TIER was chosen — `decider` or `holdout` — beside
    #: `chosen_source`, which is how the MODEL within the tier was resolved (`matrix`,
    #: `probe`, `explicit`). Two columns because both can apply to one attempt and readers of
    #: either (the matrix mix, probe sampling, `publish_pending`) must not see the other.
    tier_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: GRPH-2315: which scorer head routed the attempt, so savings split per scorer.
    tier_head: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: PRD-37 D8's explanation, as it stood when this child was launched: the scored
    #: shortlist, every drop with the score it would have had, and the profile that applied.
    #: A recommendation's replay re-ranks THIS, rather than simulating today's matrix over an
    #: attempt made under a different one.
    resolution: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    sampled: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The child said one vendor, the supervisor launched another. Flagged, never resolved:
    # neither side is trusted over the other, and a silent choice between them would be a
    # guess wearing a fact's clothes.
    declaration_mismatch: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                                       nullable=False)

    # ---- how it ended ----
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Null IFF the outcome is not a bounce; otherwise always one of the closed set, with
    # anything the mapper does not recognise landing on `other` rather than on null.
    bounce_category: Mapped[str | None] = mapped_column(String(16), nullable=True)
    claim_to_finish_s: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # ---- what only the supervisor knows ----
    turns_used: Mapped[int | None] = mapped_column(Integer, nullable=True)
    turn_budget: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wall_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: GRPH-2715. Where those counts came from: `ledger` (Qwen's usage file, because the
    #: stream had none) or `stream` (the vendor result record). NULL is unreported, or a
    #: row from before this column. Not the launch `chosen_source`.
    token_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 256: the gbagent budget-exhaust sentence is 76 chars and the handoff
    # refusal is longer; VARCHAR(64) truncated them on Postgres (GRPH-819).
    exit_meaning: Mapped[str | None] = mapped_column(String(256), nullable=True)
    adapter_launched: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: GRPH-2449 (P125 Warm rework): the adapter's own session id for this child, as its
    #: CLI reported it, and when its last turn ended. Stored here, in the ledger, so a drain
    #: restarted between a bounce and the rework resumes that exact session. NULL means the
    #: adapter reported none — that attempt cannot be resumed and the rework starts fresh.
    session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_turn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: GRPH-3101: the saved id of the machine that ran `session_id`, posted with it. An
    #: adapter keeps its sessions on that machine only. NULL is not recorded (an older
    #: `gbfleet`), never "this host".
    session_host: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: GRPH-2447 (P125 Warm rework): the adapter session this attempt RESUMED, posted when the
    #: supervisor starts a child with the adapter's resume. NULL means it started fresh. The
    #: item's resume count is the number of its rows where this is set — kept here so a drain
    #: restart does not reset it.
    resumed_session: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: GRPH-2447: the adapter's own "context is full" signal for this attempt, posted at
    #: child exit. NULL means the adapter reported none; the rework after a true one is fresh.
    context_full: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: GRPH-2981 (P146). Seconds `gbfleet` spent preparing this child's worktree, and seconds
    #: the child's declared test commands ran. NULL is not measured (an older `gbfleet`, or an
    #: agent it did not start) and never a zero.
    setup_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    test_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)

    derived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the supervisor reported putting this attempt's branch on the remote (GRPH-754).
    #: NULL means "not yet, or nobody is going to" — the two are told apart by whether a
    #: launch post exists, not by guessing from the null.
    branch_published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: How many supervisor posts this row has taken. A repost that changes a value is a fact
    #: about the reporting, and a silent overwrite would hide it.
    report_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    __table_args__ = (
        Index("ix_attempt_telemetry_project_finished", "project_id", "derived_at"),
        Index("ix_attempt_telemetry_cell", "vendor", "model", "lane", "tier_requested"),
    )


class HarnessRollup(Base):
    """One cell, one ISO week (PRD-38 D11).

    Recomputed from the raw rows rather than folded into, which is why `attempt_telemetry` is
    kept far longer than the charts need it: a rollup that cannot be reproduced from what it
    summarises is a number nobody can check. `median_seconds` is the median of the week's raw
    seconds; tokens are SUMS over the attempts that reported, and `tokens_reported` counts
    them, so no reader is ever handed an average that quietly divided by attempts which
    printed nothing.

    Weeks below the sample floor are written. The floor is a rule about reading a number, not
    about whether the week happened, and dropping the thin weeks would erase exactly the
    history that later lets a cell cross. A week with NO attempts is absent instead — the
    chart draws that as a gap, because no attempts and a zero rate are different claims.
    """

    __tablename__ = "harness_rollups"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    week: Mapped[str] = mapped_column(String(8), primary_key=True)  # ISO year-week, 2026-W37
    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    #: PRD-41 D3: the cell key is vendor × model × version × capability × size_band.
    #: Lane and tier left the key; `task_class` was backfilled into this column.
    capability: Mapped[str] = mapped_column(String(8), primary_key=True)
    size_band: Mapped[str] = mapped_column(String(1), primary_key=True)
    #: Retained off the key so a dump from before the re-key is still readable. New
    #: rows write empty strings; nothing aggregates on them.
    lane: Mapped[str] = mapped_column(String(16), default="", server_default="")
    tier: Mapped[str] = mapped_column(String(16), default="", server_default="")
    task_class: Mapped[str] = mapped_column(String(16), default="", server_default="")

    finished: Mapped[int] = mapped_column(Integer, default=0)
    signed_off: Mapped[int] = mapped_column(Integer, default=0)
    #: E1 alone scores protocol compliance independently of the ticket verdict.
    protocol_passed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bounced: Mapped[int] = mapped_column(Integer, default=0)
    median_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_reported: Mapped[int] = mapped_column(Integer, default=0)
    #: Signed-off attempts AMONG the ones that reported tokens — the cost proxy's
    #: denominator. Kept here because the raw rows it comes from may be past retention
    #: by the time anyone reads the chart.
    signed_off_reported: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    first_choice: Mapped[int] = mapped_column(Integer, default=0)
    fallback: Mapped[int] = mapped_column(Integer, default=0)
    explicit: Mapped[int] = mapped_column(Integer, default=0)
    unknown: Mapped[int] = mapped_column(Integer, default=0)
    probe: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: PRD-41 §7.3 / S3. Sums and counts, never an average: a missing turn is "not
    #: reported", and dividing by finished would turn that into a zero.
    turns_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    turns_reported: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    budget_hits: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    #: GRPH-3686. Existing rows default to 1; `harness.ROLL_VERSION` is what a fresh
    #: roll writes. A week behind that version is re-rolled even when `rolled_at` is
    #: newer than the telemetry, so old E1 cells (failures only) cannot survive.
    #: No Python default: a row written outside `roll()` is born at 1 and reads as stale.
    roll_version: Mapped[int] = mapped_column(Integer, server_default="1")


class PlatformRollup(Base):
    """The same cell across every org that opted in (PRD-38 D13, hosted only).

    Holds no org id and no project id, because the overlay's whole promise is that a
    contributing org sees a baseline without any org being visible in it. Which orgs are
    behind a cell survives only as a COUNT, and the count is itself a floor: a cell is served
    only with three contributing orgs, twenty attempts, and no org past 60% of them.
    """

    __tablename__ = "platform_rollups"

    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    capability: Mapped[str] = mapped_column(String(8), primary_key=True)
    size_band: Mapped[str] = mapped_column(String(1), primary_key=True)
    lane: Mapped[str] = mapped_column(String(16), default="", server_default="")
    tier: Mapped[str] = mapped_column(String(16), default="", server_default="")
    task_class: Mapped[str] = mapped_column(String(16), default="", server_default="")

    orgs_contributing: Mapped[int] = mapped_column(Integer, default=0)
    finished: Mapped[int] = mapped_column(Integer, default=0)
    signed_off: Mapped[int] = mapped_column(Integer, default=0)
    #: E1 only: protocol passes, summed from the contributing rollups (GRPH-3686). The E1
    #: cell is scored on this and never on `signed_off`. Null on every other capability,
    #: and on an E1 row written before the column existed, which readers leave out.
    protocol_passed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The largest share of `finished` any single contributor holds, 0-1. Stored rather than
    #: recomputed at read, because the raw per-org counts do not survive into this table.
    top_org_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    turns_used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    turns_reported: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    budget_hits: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    rolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RecommendationMark(Base):
    """A person has seen this card at this evidence (PRD-38 D7).

    Accepting and dismissing share a row because they mean the same thing to the page: the
    card stays quiet until its evidence moves. Two tables would let one of them forget the
    hash rule, and the returning card is the whole point — an accepted recommendation whose
    numbers later reverse must come back and say so.
    """

    __tablename__ = "recommendation_marks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    scope: Mapped[str] = mapped_column(String(8))  # project | org
    scope_id: Mapped[str] = mapped_column(String, index=True)
    card_key: Mapped[str] = mapped_column(String(200))
    evidence_hash: Mapped[str] = mapped_column(String(32))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_recommendation_marks_card", "user_id", "scope", "scope_id", "card_key",
              unique=True),
    )


class HarnessLessonMark(Base):
    """This cell has crossed the sample floor once (PRD-38 D8).

    A mark, deliberately not a counter. Crossing is an event in a cell's life, not a level it
    can re-enter, so a cell that dips under the floor and comes back drafts nothing, a new
    binary version inherits the mark (the lesson key omits the version), and rejecting the
    candidate does not clear it — a rejected lesson that re-drafts itself the next night is
    nagging dressed up as learning.
    """

    __tablename__ = "harness_lesson_marks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    #: vendor:model:capability:size_band — the cell key WITHOUT the version (PRD-41 D3).
    cell_key: Mapped[str] = mapped_column(String(200))
    first_crossed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    shard_id: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        Index("ix_harness_lesson_marks_cell", "project_id", "cell_key", unique=True),
    )


class HarnessReviewCheck(Base):
    """One later check on a review verdict (PRD-41 D6).

    F1–F3 have no ground truth at verdict time. A sign-off followed by a bug on overlapping
    touchpoints is a miss; a bounce followed by CI green on the same head and a human
    override is a false bounce. Rows rather than counters so a withdrawal (bug closed
    not-a-bug or `unrelated`) can recompute the reviewer's cells forward and back within
    90 days. One row per reviewed attempt × reviewer; `kind` and `unconfirmed` move in
    place as later events land.
    """

    __tablename__ = "harness_review_checks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    #: The BUILDER's finished attempt — the work that was reviewed.
    delegation_id: Mapped[str] = mapped_column(String, index=True)
    item_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    reviewer_agent_id: Mapped[str] = mapped_column(String, index=True)
    reviewer_vendor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reviewer_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: signed_off | bounced
    verdict: Mapped[str] = mapped_column(String(16))
    #: miss | false_bounce | confirmed | withdrawn
    kind: Mapped[str] = mapped_column(String(16))
    #: True only for a miss written at bug filing, before the bug closes.
    unconfirmed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                              nullable=False)
    #: Capabilities of the WORK reviewed, not of the reviewer.
    capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True)
    size_band: Mapped[str | None] = mapped_column(String(1), nullable=True)
    bounce_category: Mapped[str | None] = mapped_column(String(16), nullable=True)
    head_commit: Mapped[str | None] = mapped_column(String, nullable=True)
    contradicted_by: Mapped[str | None] = mapped_column(String, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    verdict_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_harness_review_checks_verdict", "delegation_id", "reviewer_agent_id",
              unique=True),
    )


class HarnessSurface(Base):
    """What one machine's harnesses load, posted by `gbfleet surface`.

    One row per project per host, replaced on the next report. The payload is names and
    source types (`user`, `seat`, `claudeJson`) — never a URL, a header, or a path.
    `skills_status` / `mcps_status` are `checked`, `partial` or `unknown`. An unknown
    list is stored as unknown, not as empty: empty would read as a child that loads
    nothing. Migration `0133`.
    """

    __tablename__ = "harness_surfaces"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    host: Mapped[str] = mapped_column(String(128), primary_key=True)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)


class CapabilityProbeRun(Base):
    """One operator-started probe panel (PRD-41 D7, D8).

    Drawn from the instance's own closed items that carry a red sabotage. Runs through
    the ordinary delegate → bound seat → review path on a scratch project with
    `sampled = probe`. One model and one leaf (or family, when the panel is too thin
    for a leaf) at a time. Nothing here starts on a schedule.
    """

    __tablename__ = "capability_probe_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    #: The project the panel was chosen FROM.
    source_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    #: The scratch project the delegations run on.
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    trigger: Mapped[str] = mapped_column(String(16))  # new_row | version_change
    vendor: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    binary_version: Mapped[str] = mapped_column(String(32), default="")
    capability: Mapped[str] = mapped_column(String(8))
    item_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    estimated_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class BenchRun(Base):
    """One opened baseline run (GRPH-P98 §4, GRPH-1856).

    The scratch project a run's children register on, so a baseline task is never an item or an
    agent on the source project. Distinct from `CapabilityProbeRun`, which is retired.
    """

    __tablename__ = "bench_runs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    vendor: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    binary_version: Mapped[str] = mapped_column(String(32), default="")
    suite_id: Mapped[str] = mapped_column(String(64))
    suite_version: Mapped[str] = mapped_column(String(32))
    #: The scratch items, in the order the tasks were named: `[{task_id, item_id}]`.
    tasks: Mapped[list | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


#: A benchmark project is one a run records as the project it CREATED (`project_id`, never
#: `source_project_id`, never the name). Deferred, so only a read that asks for it pays; a list
#: read must `undefer` it, or it costs one statement per project (GRPH-3513).
Project.is_benchmark = column_property(
    exists().where(BenchRun.project_id == Project.id).correlate_except(BenchRun), deferred=True)


class BenchBaseline(Base):
    """One posted baseline result, keyed by vendor, model, binary_version, suite id and suite
    version (GRPH-P98 §6, GRPH-1856).

    Never written to `AttemptTelemetry` and never read into a natural or probe rate: a baseline
    is shown beside the grid's cells under its own label.
    """

    __tablename__ = "bench_baselines"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    run_id: Mapped[str | None] = mapped_column(ForeignKey("bench_runs.id"), nullable=True)
    vendor: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    binary_version: Mapped[str] = mapped_column(String(32), default="")
    suite_id: Mapped[str] = mapped_column(String(64))
    suite_version: Mapped[str] = mapped_column(String(32))
    #: Per-task outcomes: `[{task_id, outcome, capabilities, tokens, wall_seconds}]`.
    outcomes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: Per-capability rollups, computed by the server from `outcomes`.
    rollups: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    #: Null when no task reported tokens: never a zero.
    tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wall_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Tasks the run planned (GRPH-2250). NULL on a record posted whole: it is complete.
    planned: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Set by the request, never inferred from which tasks ran. A quick record is never full.
    quick: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    #: The adapter the run used, as posted before `vendor` folds it to the company (`claude`
    #: under `anthropic`), and the gbfleet version that ran it (GRPH-2646). Empty: not reported.
    adapter: Mapped[str] = mapped_column(String(32), default="", server_default="", nullable=False)
    gbfleet_version: Mapped[str] = mapped_column(String(32), default="", server_default="",
                                                 nullable=False)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BenchVendorTerms(Base):
    """A person's record that a vendor's terms allow publishing its bench rows (GRPH-P135
    "Publish snapshot", GRPH-2651), with a link to those terms. One per project and vendor
    (the canonical vendor: `claude` is `anthropic`). A published snapshot omits every vendor
    without one and lists it as withheld.
    """

    __tablename__ = "bench_vendor_terms"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    terms_url: Mapped[str] = mapped_column(String(512))
    recorded_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BenchRequest(Base):
    """A person's request that the line's drain benchmark every available harness (GRPH-P108 D1).

    At most one open (`queued` or `running`) request per project. The drain claims it as a lease
    and records per-pair progress on `pairs`; a lapsed lease returns it to `queued`.
    """

    __tablename__ = "bench_requests"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    requested_by: Mapped[str] = mapped_column(ForeignKey("users.id"))
    suite: Mapped[str] = mapped_column(String(32), default="all")
    #: queued | running | done | failed | cancelled
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    claimed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: `[{vendor, model, state, baseline_id, failure, skip_reason}]`; state is pending, running,
    #: done, failed or skipped.
    pairs: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: Set only when `failed`: why the drain could not start.
    failure: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BenchSuite(Base):
    """The repo suite's version counter for one project (GRPH-P98 §3, GRPH-1857).

    The server is authoritative for the suite; a write carries `expected_version` and bumps
    this by one. There is no merge model.
    """

    __tablename__ = "bench_suites"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BenchSuiteTask(Base):
    """One adopted task of a project's repo suite: the GRPH-P98 §1 manifest fields."""

    __tablename__ = "bench_suite_tasks"
    __table_args__ = (UniqueConstraint("project_id", "task_id", name="uq_bench_suite_task"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    task_id: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    base_sha: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(256), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    acceptance: Mapped[list | None] = mapped_column(JSON, nullable=True)
    touchpoints: Mapped[list | None] = mapped_column(JSON, nullable=True)
    capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True)
    size_band: Mapped[str] = mapped_column(String(32), default="")
    check: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reference: Mapped[str] = mapped_column(Text, default="")
    expect: Mapped[str] = mapped_column(String(16), default="")
    ref: Mapped[str] = mapped_column(String(128), default="")
    #: In the suite's fixed quick sample (GRPH-P113): a quick request plans only these rows.
    quick: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    adopted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CapabilityPrior(Base):
    """The platform snapshot this instance last fetched (PRD-41 D12).

    Replaced whole on each fetch. `source` is `platform`; `n_band` is a band, never a
    count, and there is no instance identifier. The resolver reads these as D5's
    platform layer on a self-hosted box that has no in-process overlay.
    """

    __tablename__ = "capability_priors"

    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    capability: Mapped[str] = mapped_column(String(8), primary_key=True)
    size_band: Mapped[str] = mapped_column(String(1), primary_key=True)
    rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_band: Mapped[str] = mapped_column(String(16), default="")
    source: Mapped[str] = mapped_column(String(16), default="platform")
    snapshot_at: Mapped[str] = mapped_column(String(32), default="")


class CapabilitySnapshot(Base):
    """The hosted service's published prior for one date (PRD-41 D12).

    The served aggregate, so it can carry nothing the overlay does not already show:
    `n` as a band, no org, project, instance or path. Versioned by date.
    """

    __tablename__ = "capability_snapshots"

    snapshot_at: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    cell_count: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformContribution(Base):
    """One accept of a self-hosted instance's rollups (PRD-41 D11). Hosted only.

    The instance is one contributing org for every floor. Opting out writes a row with
    `opted_out` and drops the cells; the next `platform_roll` no longer sees them.
    """

    __tablename__ = "platform_contributions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    instance_id: Mapped[str] = mapped_column(String, index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    row_count: Mapped[int] = mapped_column(Integer, default=0)
    snapshot_version_seen: Mapped[str] = mapped_column(String(32), default="")
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                            nullable=False)
    floors: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    redacted_models: Mapped[int] = mapped_column(Integer, default=0)


class PlatformContributionCell(Base):
    """One contributed cell, already redacted (PRD-41 D11 / criterion 29)."""

    __tablename__ = "platform_contribution_cells"

    instance_id: Mapped[str] = mapped_column(String, primary_key=True)
    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    capability: Mapped[str] = mapped_column(String(8), primary_key=True)
    size_band: Mapped[str] = mapped_column(String(1), primary_key=True)
    model_hash: Mapped[str] = mapped_column(String(32), default="")
    finished: Mapped[int] = mapped_column(Integer, default=0)
    signed_off: Mapped[int] = mapped_column(Integer, default=0)
    first_choice: Mapped[int] = mapped_column(Integer, default=0)
    fallback: Mapped[int] = mapped_column(Integer, default=0)
    explicit: Mapped[int] = mapped_column(Integer, default=0)
    unknown: Mapped[int] = mapped_column(Integer, default=0)
    probe: Mapped[int] = mapped_column(Integer, default=0)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformSavingsCell(Base):
    """One contributed weekly tier-routing savings row (GRPH-2304, GRPH-P117). Hosted only.

    Raw sums per group, never a computed saving: the platform computes the aggregate from
    the sums. One row per box, week, scorer (as a sha256 of its name) and cheap/frontier
    `adapter:model` + binary version pair. A box's next post replaces its rows whole; an
    opt-out deletes them.
    """

    __tablename__ = "platform_savings_cells"

    instance_id: Mapped[str] = mapped_column(String, primary_key=True)
    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    scorer_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    cheap_model: Mapped[str] = mapped_column(String(128), primary_key=True)
    cheap_binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    frontier_model: Mapped[str] = mapped_column(String(128), primary_key=True)
    frontier_binary_version: Mapped[str] = mapped_column(String(32), primary_key=True)
    routed_n: Mapped[int] = mapped_column(Integer, default=0)
    routed_signed_off: Mapped[int] = mapped_column(Integer, default=0)
    routed_wall_seconds: Mapped[int] = mapped_column(BigInteger, default=0)
    routed_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    holdout_n: Mapped[int] = mapped_column(Integer, default=0)
    holdout_signed_off: Mapped[int] = mapped_column(Integer, default=0)
    holdout_wall_seconds: Mapped[int] = mapped_column(BigInteger, default=0)
    holdout_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformModelSighting(Base):
    """Which instances have reported a model string (criterion 29).

    The plain string is kept so the third sighting can un-redact *forward*. History
    written as `other` stays `other`.
    """

    __tablename__ = "platform_model_sightings"

    vendor: Mapped[str] = mapped_column(String(32), primary_key=True)
    model_hash: Mapped[str] = mapped_column(String(32), primary_key=True)
    instance_id: Mapped[str] = mapped_column(String, primary_key=True)
    model_plain: Mapped[str] = mapped_column(String(64), default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssistantThread(Base):
    """A conversation with the in-app AI assistant, scoped to one item or PRD (AL-174).

    Threads give brainstorming continuity across sessions and a durable record of what
    the assistant proposed and whether it was applied. `provider`/`model` pin which model
    drives the thread (AL-176 model picker)."""
    __tablename__ = "assistant_threads"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # th_...
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    entity_type: Mapped[str] = mapped_column(String)  # item | prd
    entity_id: Mapped[str] = mapped_column(String, index=True)
    provider: Mapped[str] = mapped_column(String, default="")
    model: Mapped[str] = mapped_column(String, default="")
    title: Mapped[str] = mapped_column(String, default="")
    # Token metering per conversation (AL-179), accumulated across turns.
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    messages: Mapped[list[AssistantMessage]] = relationship(
        back_populates="thread", cascade="all, delete-orphan", order_by="AssistantMessage.seq")


class AssistantMessage(Base):
    """One ordered turn in an AssistantThread. Carries plain content plus the structured
    tool-calling record (calls the model made, results fed back) and any staged
    proposed-actions with their approval status (AL-177 fills in the approval flow)."""
    __tablename__ = "assistant_messages"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # msg_...
    thread_id: Mapped[str] = mapped_column(ForeignKey("assistant_threads.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)  # ordering within the thread
    role: Mapped[str] = mapped_column(String)  # user | assistant | tool
    content: Mapped[str] = mapped_column(Text, default="")
    tool_calls: Mapped[list] = mapped_column(JSON, default=list)       # [{id, name, input}]
    tool_results: Mapped[list] = mapped_column(JSON, default=list)     # [{id, content, is_error}]
    proposed_actions: Mapped[list] = mapped_column(JSON, default=list) # staged writes + status (AL-177)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    thread: Mapped[AssistantThread] = relationship(back_populates="messages")


class AssistantProposedAction(Base):
    """A write the assistant proposed but has NOT executed (AL-177). Propose-then-approve:
    a write tool call is staged here as `pending`; the human `apply`s (executes + audits,
    capturing `prior_value` for reversibility) or `reject`s. Nothing mutates until approval,
    so prompt-injected content can at most propose a rejected action."""
    __tablename__ = "assistant_proposed_actions"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # pa_...
    thread_id: Mapped[str] = mapped_column(ForeignKey("assistant_threads.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    tool: Mapped[str] = mapped_column(String)          # the write tool name
    args: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[str] = mapped_column(String, default="")  # human-readable diff/summary
    status: Mapped[str] = mapped_column(String, default="pending", index=True)  # pending|applied|rejected|reverted
    prior_value: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # captured on apply for revert
    provider: Mapped[str] = mapped_column(String, default="")  # origin attribution: assistant:<provider>
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Credential(Base):
    """One LLM provider credential, owned by the deployment rather than by a project (PRD-25).

    **Keyed by ROW, not by provider kind**, and that is the decision the whole design rests on
    (D-a). The old shape was `PlatformConfig.providers`, a JSON blob keyed by provider id, which
    made "two Anthropic keys" unrepresentable: a second key could only overwrite the first. Two
    rows are simply two rows here, which dissolves collision detection, a needs-attention list,
    and the risk that such a list never empties.

    **`org_id` is what keeps "deployment-scoped" from meaning "shared across tenants."** The PRD
    says these belong to the deployment, which is exactly right for the self-hosted single-dev
    posture this was written for — but the hosted service is multi-org, and a table with no owner
    column would let one org's project point at another org's key. It mirrors `Project.org_id`
    deliberately: NULL on a self-hosted install, where every project is also NULL, so "the
    deployment" and "the null org" are the same set and the PRD's resolution order is unchanged.
    Hosted installs get isolation by construction rather than by a filter somebody must remember.

    `api_key` is encrypted at rest exactly as the legacy blob's was — same `security.secrets`
    helpers, no new mechanism and no new guarantee claimed.

    The `state` / `validation_attempts` / `next_attempt_at` / `last_error` columns are written by
    S2's bounded retry. S1 creates them and leaves them at their defaults so the migration that
    introduces the table is the only one that touches its shape.
    """

    __tablename__ = "credentials"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # cred_...
    org_id: Mapped[str | None] = mapped_column(
        ForeignKey("organizations.id"), nullable=True, index=True
    )
    kind: Mapped[str] = mapped_column(String, index=True)      # anthropic | openai | ollama | ...
    label: Mapped[str] = mapped_column(String, default="")     # what the operator called it
    base_url: Mapped[str] = mapped_column(String, default="")
    api_key: Mapped[str] = mapped_column(String, default="")   # encrypted at rest; never returned
    model: Mapped[str] = mapped_column(String, default="")

    #: `valid` once probed; `pending_validation` while retries remain; `unreachable` when they
    #: are exhausted (D-f). S1 never moves a row off the default — S2 owns the transitions.
    state: Mapped[str] = mapped_column(String, default="pending_validation", index=True)
    validation_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str] = mapped_column(String, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    @property
    def key_set(self) -> bool:
        """Whether a key is configured — surfaced to the UI without leaking it, the same way
        `PlatformConfig.provider_config` reduces the legacy blob's keys to a bool."""
        return bool(self.api_key)


class DeploymentConfig(Base):
    """Where the default and fallback credentials are named, one row per scope (PRD-25).

    **`scope` is `""` for the deployment itself and an org id under hosted multi-tenancy.** A
    nullable column would have been the obvious mirror of `Project.org_id`, but it cannot carry a
    primary key and `NULL` defeats uniqueness in Postgres — two "the deployment" rows would be
    legal and the second would be invisible. An empty string is a real value: it is unique, it is
    a usable primary key, and "the deployment's own scope" is a thing that exists exactly once.

    S1 creates this table and writes nothing to it. The default is REQUIRED in the sense D-b
    means — resolution always lands somewhere — but that is achieved by resolving onward to the
    stub when no row exists, not by a NOT NULL constraint on a table nobody has populated yet.
    S2 owns writing it, along with the delete-integrity rules that keep these pointers live.
    """

    __tablename__ = "deployment_config"

    scope: Mapped[str] = mapped_column(String, primary_key=True)  # "" = the deployment
    default_credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True
    )
    fallback_credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True
    )
    #: The one embedding credential (D-c). Chat has a default and a fallback; embedding has
    #: neither, because switching embedders rewrites every vector and a silent failover between
    #: two embedding spaces would return neighbours computed in a space nobody chose.
    embed_credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True
    )
    #: The decider credential (PRD-45 S2). A System One model that returns calibrated
    #: probabilities over a declared answer space; used for memory adjudication when configured.
    #: No fallback: a decider that does not answer degrades to similarity, which is the fallback.
    decider_credential_id: Mapped[str | None] = mapped_column(
        ForeignKey("credentials.id"), nullable=True
    )
    #: Per-job decider pointers for this scope (GRPH-P105 S1), same shape as
    #: `Project.decider_roles`. `""` scope is the platform level.
    decider_roles: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class DeciderAnswer(Base):
    """A stored decider answer, shared by every job (GRPH-P105 D5).

    Keyed by (job, head, state hash). An abstention is stored like any answer, so an
    unchanged input is never asked again; a changed state or head is a different key.
    `calibration` is the thresholds and abstain band the answer was read under.
    """

    __tablename__ = "decider_answers"
    __table_args__ = (UniqueConstraint("job", "head", "state_hash", name="uq_decider_answer"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job: Mapped[str] = mapped_column(String, index=True)
    head: Mapped[str] = mapped_column(String, default="")
    state_hash: Mapped[str] = mapped_column(String)
    answer: Mapped[dict] = mapped_column(JSON, default=dict)
    abstained: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    calibration: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TierScorer(Base):
    """A fitted logistic regression for the `delegation.tier` job (GRPH-P107 D2).

    Evaluation is standardise, dot product, sigmoid over `feature_names` only. `name` pins
    the coefficients (`tier-scorer-<yyyymmdd>-<8 hex of their hash>`). `s0` is the result of
    P105 D6's tier measure on the holdout; `corpus` the row count, date range and holdout ids
    file hash it was fitted on.
    """

    __tablename__ = "tier_scorers"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    job: Mapped[str] = mapped_column(String, default="delegation.tier")
    feature_names: Mapped[list] = mapped_column(JSON, default=list)
    means: Mapped[dict] = mapped_column(JSON, default=dict)
    scales: Mapped[dict] = mapped_column(JSON, default=dict)
    coefficients: Mapped[dict] = mapped_column(JSON, default=dict)
    intercept: Mapped[float] = mapped_column(Float, default=0.0)
    cheap_model: Mapped[str] = mapped_column(String, default="")
    corpus: Mapped[dict] = mapped_column(JSON, default=dict)
    s0: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReindexProgress(Base):
    """How far a re-index has got, PER TABLE (PRD-25 S4b, GRPH-536).

    **A single `reindex_done` counter cannot answer the question**, which is why the original
    two-integer design was amended during the grill. A crash after finishing `memory_shards`
    and before touching `code_nodes` is indistinguishable from a crash partway through
    `memory_shards` — so the restart has to choose between redoing finished work and skipping
    unfinished work, and both are wrong. Per-table rows make "in progress" and "completed"
    separate observable facts for each table.

    A row per (scope, table). Not a job table: there is no queue, no worker identity and no
    history — just how many rows there are and how many are done, which is the whole of what a
    resume needs.
    """

    __tablename__ = "reindex_progress"

    scope: Mapped[str] = mapped_column(String, primary_key=True)      # "" = the deployment
    table_name: Mapped[str] = mapped_column(String, primary_key=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    #: Set when this table is finished. Distinct from `done == total`, which is also true of a
    #: table that was empty when the run started and has since gained rows.
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LlmCallSpan(Base):
    """One row per provider call (GRPH-225): who was asked, what came back, at what cost.

    Deliberately NOT an `Event`: the audit ledger records accepted mutations with actor
    identity at the boundary; this records telemetry for calls that may never become a
    mutation (a failed extraction, a retried embed), at volumes that would bury the
    ledger. It also has its own retention — see `llm_meter.purge_expired`.

    `project_id` is a plain string, not a FK: a span must outlive the project it was
    billed to, so that deleting a project does not silently erase its cost history (the
    same reason `Event.target_id` survives deleted targets). Absence conventions, each
    load-bearing: `cost_usd` NULL means UNPRICED, never zero; `input_tokens` NULL with
    `tokens_source="none"` means the provider reports nothing and the row is a
    zero-cost local call; `feature` "" means the call site never tagged, which charts
    as its own bucket rather than polluting a real one.
    """

    __tablename__ = "llm_call_spans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    provider: Mapped[str] = mapped_column(String(32), default="", index=True)  # registry id
    model: Mapped[str] = mapped_column(String(128), default="")
    base_url: Mapped[str] = mapped_column(String(256), default="")  # custom gateways, never the key
    kind: Mapped[str] = mapped_column(String(16), default="chat")  # chat | extract | embed | tool_turn
    feature: Mapped[str] = mapped_column(String(64), default="")
    project_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    request_id: Mapped[str] = mapped_column(String(32), default="")
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tokens_source: Mapped[str] = mapped_column(String(12), default="none")  # reported | estimated | none
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    # How much of `latency_ms` was the model being loaded into memory, when the provider
    # says (Ollama reports `load_duration` on the line this already reads for token
    # counts). NULL means NOBODY SAID — a provider that does not report this is not a
    # provider that loaded in zero milliseconds, and only one of those two is a warm call.
    # Measured cold on ms-s1-ubt: 10.24s of an 11.86s call, 86% of it. Warm: a real 0.0.
    load_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    error_class: Mapped[str] = mapped_column(String(64), default="")
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Truncated model output for human-eval sampling (GRPH-644). NULL means this
    # span has nothing to label (embed, error, empty reply) — not an empty string.
    # The prompt is deliberately not stored: spans are telemetry, not a transcript.
    output_preview: Mapped[str | None] = mapped_column(String(512), nullable=True)


class TrackerLink(Base):
    """A link between an external tracker (Linear, later Jira) and a Graphban
    project, scoped to the org (PRD-10 / GRPH-186).

    When linked, the tracker is AUTHORITATIVE: Graphban mirrors read-heavy and
    writes back only canonical status transitions, comments/links, and the
    triage-board assignee. The authority flag and field-mapping config live per link.

    Write-back attribution: Graphban audit always records the acting human (required).
    A Linear comment on assignee/status writes is on by default with a per-link opt-out
    (`write_back_comment`).
    """

    __tablename__ = "tracker_links"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # trl_...
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # "linear" now; "jira" in v3. Kept as a string so a new adapter is not a migration.
    tracker_kind: Mapped[str] = mapped_column(String, default="linear")
    # The external team/project identifier (e.g. Linear team UUID).
    tracker_team_id: Mapped[str] = mapped_column(String)
    # Display name cached from the tracker (e.g. "Platform Eng").
    tracker_team_name: Mapped[str] = mapped_column(String, default="")
    # When true, the tracker is authoritative — Graphban mirrors read-heavy and
    # writes back only the constrained set (status, comments/links, assignee).
    authority: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    # Per-link field mapping: which tracker fields map to which Graphban fields.
    # Explicitly lossy and configurable. Empty dict = defaults.
    field_mapping: Mapped[dict] = mapped_column(JSON, default=dict)
    # Whether write-backs post a Linear comment attributing the acting human.
    # On by default so Linear's activity stream is not a lie; per-link opt-out.
    write_back_comment: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False
    )
    # What the hub stores for this link (PRD-10 / GRPH-194).
    # "bodies_in_hub" (default): full mirror including descriptions and comments.
    # "metadata_only": IDs/state/assignee/labels/timestamps only — bodies stay on
    # the local spoke. Under metadata_only, hub-side collision clustering is
    # unavailable (a third answer, not labels-as-cluster).
    storage_tier: Mapped[str] = mapped_column(
        String, default="bodies_in_hub", server_default="bodies_in_hub", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        UniqueConstraint("org_id", "tracker_kind", "tracker_team_id",
                         name="uq_tracker_link_team"),
    )


class LogExportConfig(Base):
    """The deployment's OTLP log-export configuration (PRD-47 S15 / GRPH-966).

    ONE row for the box, and **no `project_id` column** — that absence is the design, not an
    omission. One collector endpoint, one exporter, one queue for the whole instance, so a
    per-project row would put N panels in front of a single shared thing. This is the
    GRPH-625 argument settled again by the item's 2026-09-29 decision: what this instance
    RUNS ON is a "This box" fact. Exported records may span projects, so a record names its
    project (`services/logexport.record_attributes`) instead of the config being scoped.

    `id` is always `services/logexport.SINGLETON_ID`. The primary key exists because the
    cursors below are rewritten on every drain, and a keyless singleton has nothing to
    update.

    Redaction defaults ON and `enabled` defaults OFF: export is opt-in, and the first thing
    an operator who turns it on gets is the redacted form.

    The cursors are runtime state that happens to live beside the config. They are not in the
    PATCH schema, so saving the panel can neither rewind nor skip the export position.
    """

    __tablename__ = "log_export_config"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                          nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), default="", server_default="")
    #: `http/protobuf` | `grpc` — `services/logexport.PROTOCOLS` owns the set.
    protocol: Mapped[str] = mapped_column(String(24), default="http/protobuf",
                                          server_default="http/protobuf", nullable=False)
    #: `none` | `gzip` — `services/logexport.COMPRESSIONS`.
    compression: Mapped[str] = mapped_column(String(8), default="none", server_default="none",
                                             nullable=False)
    #: Extra headers on every batch. Values are operator-supplied and usually a token, so the
    #: API returns them masked and a PATCH that omits one keeps it — platform.py's credential
    #: rule: a redacted round-trip from the form must not wipe the stored value.
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    # What to send. Three signals, three OTLP kinds — the design's own mapping.
    send_events: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(),
                                              nullable=False)
    send_tool_calls: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(),
                                                  nullable=False)
    send_heartbeats: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                                  nullable=False)
    #: Event-action filter. Empty means every action, and the panel says so — not "nothing",
    #: and not a silent default set.
    event_types: Mapped[list] = mapped_column(JSON, default=list)
    redact_summaries: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(),
                                                   nullable=False)
    redact_client_ips: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(),
                                                    nullable=False)
    mask_api_keys: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true(),
                                                nullable=False)
    #: Highest `events.id` already handed to the collector.
    cursor_event_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                                                 nullable=False)
    #: Highest `agent_calls.id` already handed to the collector.
    cursor_call_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                                                nullable=False)
    #: Latest `agents.last_seen_at` already sampled as a heartbeat metric.
    cursor_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                                 nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class AutoUpdateConfig(Base):
    """This box's auto-update opt-in and windows (GRPH-1299). ONE row, no `project_id`.

    Same shape as `LogExportConfig`: what this instance runs on is a "This box" fact.
    `id` is always `services/auto_update.SINGLETON_ID`. Windows are local wall-clock
    times in `timezone`; `*_days` are Monday=0..Sunday=6 and name the day a window STARTS
    (a window may cross midnight). The `last_*` columns are runtime state beside the
    config and are not in the PATCH schema. `release_channel` is the Updates choice
    (GRPH-2624): Stable or Beta. A row from before that column, and a box that never
    chose, read as Stable.
    """

    __tablename__ = "auto_update_config"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                          nullable=False)
    #: Stable or Beta (GRPH-2624). Not in the auto-update PATCH: a hosted box that cannot
    #: enable auto-update can still choose which channel Check and Install follow.
    release_channel: Mapped[str] = mapped_column(
        String(16), default="stable", server_default="stable", nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", server_default="UTC",
                                          nullable=False)
    #: True once a PATCH has written `timezone` (GRPH-1302). "UTC" can be a real choice, so
    #: the panel cannot tell the untouched default from the value alone.
    timezone_set: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                               nullable=False)
    check_days: Mapped[list] = mapped_column(JSON, default=lambda: [0, 1, 2, 3, 4, 5, 6])
    check_start: Mapped[str] = mapped_column(String(5), default="02:00", server_default="02:00",
                                             nullable=False)
    check_end: Mapped[str] = mapped_column(String(5), default="05:00", server_default="05:00",
                                           nullable=False)
    install_days: Mapped[list] = mapped_column(JSON, default=lambda: [0, 1, 2, 3, 4, 5, 6])
    install_start: Mapped[str] = mapped_column(String(5), default="02:00",
                                               server_default="02:00", nullable=False)
    install_end: Mapped[str] = mapped_column(String(5), default="05:00",
                                             server_default="05:00", nullable=False)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                           nullable=True)
    last_check_state: Mapped[str] = mapped_column(String(16), default="", server_default="",
                                                  nullable=False)
    last_check_tag: Mapped[str] = mapped_column(String(64), default="", server_default="",
                                                nullable=False)
    last_auto_install_tag: Mapped[str] = mapped_column(String(64), default="",
                                                       server_default="", nullable=False)
    last_auto_install_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                                  nullable=True)
    #: `` | started | succeeded | failed
    last_auto_install_outcome: Mapped[str] = mapped_column(String(16), default="",
                                                           server_default="", nullable=False)
    last_auto_install_error: Mapped[str] = mapped_column(String(400), default="",
                                                         server_default="", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class LogExportBatch(Base):
    """One batch handed to the collector — or one Send-test-batch probe.

    This table IS the status strip's counters. `sent_24h` is a sum over it, so a zero means
    "measured, and nothing was sent" while a failed read means `None` — an em dash, never a
    zero. Deriving counts from rows rather than a running integer is what makes that
    distinction available at all: a counter that was never incremented and a counter that
    counted nothing are the same number.

    `kind="test"` rows are the operator's probe. They still show as `last_batch` (pressing the
    button and seeing nothing change is its own lie) but are excluded from `sent_24h` and
    `dropped_24h`, because a test record is not this deployment's telemetry.
    """

    __tablename__ = "log_export_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(8), default="export", server_default="export",
                                      nullable=False)  # export | test
    ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                     nullable=False)
    sent: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    dropped: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: A machine-readable failure (`no_port`, `no_endpoint`, `unreachable`, `bad_status`,
    #: `timeout`) so the panel says WHICH failure rather than "error".
    error: Mapped[str] = mapped_column(String(32), default="", server_default="")
    detail: Mapped[str] = mapped_column(String(400), default="", server_default="")
    endpoint: Mapped[str] = mapped_column(String(512), default="", server_default="")

    __table_args__ = (
        Index("ix_log_export_batches_kind_ts", "kind", "ts"),
    )


class RuleSuggestionDismissal(Base):
    """A Recommended-rules suggestion a person dismissed for one project (GRPH-1160).

    Keyed on (project, suggestion id); `fingerprint` hashes the evidence the suggestion was
    dismissed against, so it comes back when the evidence changes. Outlives the on-open cache.
    """

    __tablename__ = "rule_suggestion_dismissals"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    suggestion_id: Mapped[str] = mapped_column(String, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, default="")
    dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrgRuleSuggestionDismissal(Base):
    """An org recommendation an org admin dismissed (GRPH-1326). Keyed on (org, suggestion id);
    `fingerprint` hashes the evidence it was dismissed against, so it returns when that changes.
    Never a rule toggle (D10)."""

    __tablename__ = "org_rule_suggestion_dismissals"

    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), primary_key=True)
    suggestion_id: Mapped[str] = mapped_column(String, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, default="")
    dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Observation(Base):
    """One typed fact about how work went, derived from a record the server already holds
    (PRD-63 S1 / D2): a sabotage receipt, an attestation, a status move, a typed refusal.

    **Links and counts, never copied text** (D2) — `ref` carries ids, names of predicates and
    numbers, so the table is safe to aggregate across projects (D8). `dedupe_key` is unique per
    project, which is what lets a live write and the backfill describe the same fact without
    counting it twice. `origin` says which wrote it.
    """

    __tablename__ = "observations"
    __table_args__ = (
        UniqueConstraint("project_id", "dedupe_key", name="uq_observation_dedupe"),
        Index("ix_observations_project_kind", "project_id", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(40))
    stage: Mapped[str] = mapped_column(String(16))
    #: The library rule this implies, when the fact itself names one (a refusal does).
    rule_id: Mapped[str | None] = mapped_column(String, nullable=True)
    commit: Mapped[str | None] = mapped_column(String, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String)
    origin: Mapped[str] = mapped_column(String(16), default="live", server_default="live")
    ref: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Entitlement(Base):
    """One AI entitlement an org holds: a subscription seat, an API key, a cloud account, or a
    local model (PRD-62 S2). The registry capacity routing reads; headroom is S3's.

    **Credentials never move; work does** (D1). A `subscription` row is a fact about a person's
    own vendor sign-in on their own runner, and it has NO secret field (D2): the CHECK below
    makes `secret_ref` NULL for every kind but `api_key` and `cloud`, so the server cannot hold
    one even if a code path forgot to refuse it. For those two kinds `secret_ref` is a HANDLE —
    an env var or secrets-manager name the runner resolves — never the key itself (D3).

    The kind list in the CHECK is a literal because a model cannot import the service that owns
    the enum (`services/entitlements.SECRET_KINDS`); a test asserts the two agree.

    `token_budget` NULL means no budget was stated, never zero. `runner` names the runner this
    entitlement is bound to ("" = not bound); which runners actually DECLARE it is
    `Agent.entitlement_ids`, self-reported and unverified.
    """

    __tablename__ = "entitlements"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # ent_...
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    vendor: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String)  # subscription | api_key | cloud | local
    owner_user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True,
                                                      index=True)
    runner: Mapped[str] = mapped_column(String, default="", server_default="")
    plan_label: Mapped[str] = mapped_column(String, default="", server_default="")
    reset_cadence: Mapped[str] = mapped_column(String, default="", server_default="")
    secret_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    token_budget: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: When the owner says this entitlement next resets. Stated, never parsed from vendor text
    #: (D5); NULL = not stated, ranked after every entitlement that did state one (S4).
    next_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)

    __table_args__ = (
        CheckConstraint("secret_ref IS NULL OR kind IN ('api_key', 'cloud')",
                        name="ck_entitlements_secret_only_api_key_cloud"),
    )


class EntitlementEvent(Base):
    """One thing a runner reported about one entitlement (PRD-62 S3, the headroom ledger).

    Append-only: the D4 state is DERIVED from these rows on read (`services/headroom.py`),
    never stored, so there is no state column to drift from the events behind it. `tokens` is
    NULL when the runner reported a spend without a number — unreported, never zero.
    """

    __tablename__ = "entitlement_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entitlement_id: Mapped[str] = mapped_column(ForeignKey("entitlements.id"), index=True)
    #: spawn_start | registered | limit_hit | spawn_failed | spend | declared (register_agent)
    event: Mapped[str] = mapped_column(String(16))
    agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The vendor's own words for a limit hit or a failure, verbatim (D5).
    vendor_text: Mapped[str] = mapped_column(String, default="", server_default="")
    tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrgUtilizationReport(Base):
    """One supervisor report for org-level capacity utilization (PRD-62 S5, GRPH-1480).

    Append-only counts for the Observe Harness rollup. Absence on read is unknown, never zero.
    """

    __tablename__ = "org_utilization_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    #: `wave_ended_capacity` | `item_deferred_reset`
    kind: Mapped[str] = mapped_column(String(24))
    count: Mapped[int] = mapped_column(Integer)
    agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RoutingDecision(Base):
    """One capacity-routing decision about one item (PRD-62 S4): the attempt-record row that
    says which entitlement was chosen and why, beside the vendor and model of whoever then
    claimed it, so a claim that did not match its reservation is visible.

    `kind` is `reservation` (a soft hold, D10: `reserved_until` is its TTL, `ended_at` /
    `ended_reason` say how it stopped) or `claim` (a routed claim). A reservation is LIVE while
    `ended_at` is NULL and `reserved_until` is in the future; it ends at once when its holder
    reports a limit or a failure, not when the clock runs out.
    """

    __tablename__ = "routing_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    entitlement_id: Mapped[str | None] = mapped_column(ForeignKey("entitlements.id"),
                                                       nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String, default="", server_default="")
    reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    agent_vendor: Mapped[str] = mapped_column(String, default="", server_default="")
    agent_model: Mapped[str] = mapped_column(String, default="", server_default="")
    #: Did the claimant hold the entitlement the decision named? NULL until someone claims.
    matched: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: GRPH-1712: the ranked candidate set at decision time — the policy in force, the claimant's
    #: declared entitlements and every org entitlement with its rung, headroom state, stated
    #: reset and tie-break inputs — so a replay re-ranks THEN, not now. NULL on rows written
    #: before the column existed: those are not replayable, never "would not have moved".
    candidates: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RuleToggle(Base):
    """One scope's value for one library rule's toggle (GRPH-1262 / PRD-P63 D4).

    A row is either an org's (`org_id`) or a project's (`project_id`), never both — the
    platform default is the library's own declaration and has no row. `on` and `params` are
    each NULL when this scope does not set them, so the value resolves through to the next
    layer (project → org → platform default). `locked` is an org row's only: it fixes the
    org's value for every project in the org.
    """

    __tablename__ = "rule_toggles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String, index=True)
    org_id: Mapped[str | None] = mapped_column(ForeignKey("organizations.id"), nullable=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    on: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    #: GRPH-1777 (P91 D5): a project row's rule is `observing` while this is set — on, measured,
    #: not enforced. Promotion clears it; any other write to the row clears it too.
    observing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)

    __table_args__ = (
        CheckConstraint("(org_id IS NULL) <> (project_id IS NULL)",
                        name="ck_rule_toggles_one_scope"),
        CheckConstraint("project_id IS NULL OR NOT locked",
                        name="ck_rule_toggles_lock_is_org_only"),
        UniqueConstraint("rule_id", "org_id", name="uq_rule_toggles_org"),
        UniqueConstraint("rule_id", "project_id", name="uq_rule_toggles_project"),
    )


class RuleObservation(Base):
    """One outcome an observing rule WOULD have had (GRPH-1777 / P91 D5): `would_hold` or
    `would_refuse`. Rule history, kept for the life of the project: promotion or removal never
    purges it, and it is attributed to the rule, never to whoever proposed or adopted it."""

    __tablename__ = "rule_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    rule_id: Mapped[str] = mapped_column(String, index=True)
    outcome: Mapped[str] = mapped_column(String)
    item_id: Mapped[str | None] = mapped_column(String, nullable=True)
    commit: Mapped[str | None] = mapped_column(String, nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CustomRule(Base):
    """A rule a person wrote from a library primitive (GRPH-1774 / P91 D1).

    Scoped to a project (`project_id`) or, from S7, an org (`org_id`): exactly one. `rule_id` is
    `custom.<slug>`, unique per scope. `stage` is the primitive's, copied from the contract at
    write time; `primitive_api` is the primitive API the draft was validated against, so a
    later major break reads as UNMEASURED rather than half-enforced. `state` is `observing`
    (measured, not enforced) or `active`.
    """

    __tablename__ = "custom_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String, index=True)
    org_id: Mapped[str | None] = mapped_column(ForeignKey("organizations.id"), nullable=True)
    project_id: Mapped[str | None] = mapped_column(ForeignKey("projects.id"), nullable=True)
    primitive: Mapped[str] = mapped_column(String)
    primitive_api: Mapped[str] = mapped_column(String)
    stage: Mapped[str] = mapped_column(String)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    title: Mapped[str] = mapped_column(String)
    why: Mapped[str] = mapped_column(Text)
    claims: Mapped[str] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, default="active")
    author_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    #: GRPH-2368 / GRPH-P121: the risk class a refusal under this rule carries — `standard`
    #: unless the org (or project) that wrote it marked it `high` (`rules.RISKS`).
    risk: Mapped[str] = mapped_column(String, default="standard", server_default="standard",
                                      nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        CheckConstraint("(org_id IS NULL) <> (project_id IS NULL)",
                        name="ck_custom_rules_one_scope"),
        UniqueConstraint("rule_id", "org_id", name="uq_custom_rules_org"),
        UniqueConstraint("rule_id", "project_id", name="uq_custom_rules_project"),
    )


class RuleProposal(Base):
    """A suggested rule change, cited and direction-checked (GRPH-1775 / P91 D2).

    `kind` is `new_rule` | `turn_on` | `tighten` | `change` (a param change that loosens, or whose
    direction is `unranked`); turning a rule off is never a proposal. `rule_id`
    is the rule it targets (`custom.<slug>` for a new one). `direction` and `loosens` are computed
    by `rule_pack.direction` against the rule's resolved value, never taken from the proposer.
    `proposer_kind` is `agent` | `person` | `import`. `status` is `open` | `adopted` |
    `dismissed` | `superseded`; no MCP tool moves it off `open` (`rules.person_adopts`).
    """

    __tablename__ = "rule_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String)
    rule_id: Mapped[str] = mapped_column(String)
    primitive: Mapped[str] = mapped_column(String)
    draft: Mapped[dict] = mapped_column(JSON, default=dict)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    proposer: Mapped[str] = mapped_column(String)
    proposer_kind: Mapped[str] = mapped_column(String)
    direction: Mapped[str] = mapped_column(String)
    loosens: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    status: Mapped[str] = mapped_column(String, default="open", server_default="open")
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True)
    decided_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # GRPH-1808: an org dismissal is recorded here and leaves `status` (the project's) alone.
    org_dismissed_by: Mapped[str | None] = mapped_column(String, nullable=True)
    org_dismissed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    org_dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RuleGuidance(Base):
    """Advisory text for a requirement no primitive expresses (GRPH-1780 / P91 D8).

    Filed with a citation, `open` until a person adopts it (`rules.person_adopts`); adopted
    guidance rides in the delegation brief of an item in its `stage`. Never enforced.
    """

    __tablename__ = "rule_guidance"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    stage: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    proposer: Mapped[str] = mapped_column(String)
    proposer_kind: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="open", server_default="open")
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ImportRun(Base):
    """One rules import over a project's repo (GRPH-1951 / P92 D3).

    A record: the project, the commit read, the sources read and the sources that could not be
    read (each with why). Its proposals carry `import:<id>` as proposer.
    """

    __tablename__ = "import_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    commit_sha: Mapped[str] = mapped_column(String)
    sources_read: Mapped[list] = mapped_column(JSON, default=list)
    sources_unread: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ImportFinding(Base):
    """One finding of an import run, in one bucket: `proposed` (a rule proposal), `external`
    (enforced outside Graphban) or `gap` (guidance plus a primitive gap)."""

    __tablename__ = "import_findings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("import_runs.id"), index=True)
    bucket: Mapped[str] = mapped_column(String)
    stage: Mapped[str] = mapped_column(String)
    quote: Mapped[str] = mapped_column(Text)
    source: Mapped[dict] = mapped_column(JSON, default=dict)
    label: Mapped[str | None] = mapped_column(String, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("rule_proposals.id"), nullable=True)
    guidance_id: Mapped[int | None] = mapped_column(ForeignKey("rule_guidance.id"), nullable=True)
    # Why the pipeline refused this finding's proposal or guidance; null when it was filed.
    refused: Mapped[str | None] = mapped_column(Text, nullable=True)


class PrimitiveGapCount(Base):
    """How often a requirement of this stage and short label had no primitive (GRPH-1780).

    Stage, label and a count. Never the guidance text. Stays on the box unless the box's counts
    opt-in (`box_push`) is on.
    """

    __tablename__ = "primitive_gap_counts"
    __table_args__ = (UniqueConstraint("project_id", "stage", "label"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    stage: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class InstalledRulePack(Base):
    """A rule pack a person accepted (GRPH-1329 / PRD-P63 D10, D12). The newest row is the pack
    in force; older rows are the install history. The artifact and its signature are stored
    verbatim so every worker re-verifies and reloads the same bytes at startup."""

    __tablename__ = "installed_rule_packs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String)
    version: Mapped[str] = mapped_column(String)
    sha256: Mapped[str] = mapped_column(String(64))
    artifact: Mapped[bytes] = mapped_column(LargeBinary)
    signature: Mapped[bytes] = mapped_column(LargeBinary)
    installed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InstalledPlanGrant(Base):
    """A signed plan grant installed on a self-hosted box (GRPH-1343 / PRD-P62 D8). The newest
    `issued_at` is in force. The document and signature are stored verbatim so startup
    re-verifies the same bytes."""

    __tablename__ = "installed_plan_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(String)
    deployment_id: Mapped[str] = mapped_column(String, default="", server_default="")
    plan: Mapped[str] = mapped_column(String)
    issued_at: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[int] = mapped_column(BigInteger)
    document: Mapped[bytes] = mapped_column(LargeBinary)
    signature: Mapped[bytes] = mapped_column(LargeBinary)
    installed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RuleDecisionPull(Base):
    """BOX side (GRPH-1297): the org rule decision this linked box last applied.

    Singleton (`id="instance"`). The box pulls the cloud's published record and writes the
    org's toggles under a mirror `Organization` row of the same id, so its projects resolve
    project → org → platform exactly as a local org decision does. `applied_version` is what
    the box has actually applied, never what the cloud has published.
    """

    __tablename__ = "rule_decision_pull"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="instance")
    org_id: Mapped[str] = mapped_column(String, default="")
    applied_version: Mapped[str] = mapped_column(String, default="")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    profile: Mapped[str | None] = mapped_column(String, nullable=True)
    profile_version: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The box told the cloud it applied `applied_version`. False = report still owed.
    reported: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class BoxRuleSync(Base):
    """CLOUD side (GRPH-1297): the rule-decision version one linked box (one sync key) last
    reported applying. Written only from the box's own report, so a box that has not pulled
    keeps showing its old version."""

    __tablename__ = "box_rule_syncs"

    key_id: Mapped[str] = mapped_column(String, primary_key=True)
    org_id: Mapped[str] = mapped_column(String, index=True)
    applied_version: Mapped[str] = mapped_column(String, default="")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OrgRuleVersion(Base):
    """CLOUD side (GRPH-1297): the org's currently published rule-decision version and when it
    last moved. `changed_at` is when the version changed — a toggle set, a lock, a profile
    applied, or a toggle dropped — so a box's `overdue` is measured from the real change."""

    __tablename__ = "org_rule_versions"

    org_id: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[str] = mapped_column(String, default="")
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Document(Base):
    """A ledger row for a non-PRD governing document (GRPH-P64 "Document record").

    A PRD stays a PRD: there is no document row for the spec, and the index reads the PRD's
    baseline directly. These rows are the preamble, set constraints, compiled prompts, review
    records and canvases. The bytes of a canvas live in the blob backend, never here — the row
    holds only `blob_status` and, once stored, `blob_key`.
    """

    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("project_id", "kind", "set_id", "screen", "version",
                         name="uq_documents_identity"),
        Index("ix_documents_project_kind", "project_id", "kind"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    # preamble | set_constraints | design_prompt | design_review | canvas | reference
    # | system_spec (services/documents.py). A `system_spec` with no PRD is an idea.
    kind: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String, default="", server_default="")
    # Unique in the project for a `system_spec` (`auth-flow`). Empty for every other kind.
    # Also stored in `screen` so the existing identity unique constraint versions by slug.
    slug: Mapped[str] = mapped_column(String, default="", server_default="")
    # `major.minor` for a `system_spec` (GRPH-3258). A spec with no approved base is 0.n;
    # a draft from an approved version carries that version's major, and a lock writes the
    # next major as n.0. Minors are allocated across the whole spec and never reused
    # (GRPH-3261). Other kinds leave both at 0.
    spec_major: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    spec_minor: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The approved `major.minor` this draft started from. Empty: started from an idea,
    # which is not the same as having looked and found a base.
    spec_base: Mapped[str] = mapped_column(String, default="", server_default="")
    # The body's identity hash under the spec text rule (GRPH-3259): trailing spaces on a
    # line and the line-ending style are ignored. Empty on other kinds and on rows written
    # before the rule — empty means "not comparable", never "unchanged".
    spec_text_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    # The person who accepted this system-spec idea as built and the commit the spec was
    # written against (GRPH-3269, P156). Empty on every other row: a version locked by a
    # PRD's approval was grilled, not accepted as built. accepted_by is always `user:<id>`.
    accepted_by: Mapped[str] = mapped_column(String, default="", server_default="")
    accepted_commit: Mapped[str] = mapped_column(String, default="", server_default="")
    # Where a locked `system_spec` version stands against the system (GRPH-3268, P156).
    # Empty: approved, agreed but not built. `live`: describes the system today.
    # `superseded`: a newer version went live first, so this one never will.
    spec_state: Mapped[str] = mapped_column(String, default="", server_default="")
    # The item that was reopened or reverted after this version went live. The version
    # stays live; the flag clears when the item is done again or a person accepts a fix.
    spec_flag: Mapped[str] = mapped_column(String, default="", server_default="")
    # The credential that relayed the acceptance (GRPH-3269): an agent passing on a real
    # member's act. Empty when the person accepted signed in — no relay happened.
    relayed_by: Mapped[str] = mapped_column(String, default="", server_default="")
    # The person whose act locked this version (GRPH-3457): `user:<id>`, for a PRD's approval
    # the person whose answer completed the grill. Empty: nobody could be named, which the
    # evidence reports as `unknown`, never as independent. Rows locked before this read empty.
    approved_by: Mapped[str] = mapped_column(String, default="", server_default="")
    # What the CLI found when it checked `accepted_commit` against the repository, and when:
    # "" (no run has checked), `verified`, `not_found`, or `not_on_default`.
    commit_check: Mapped[str] = mapped_column(String, default="", server_default="")
    commit_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    commit_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    # The shape of the Stack map when this version went live (GRPH-3458): component,
    # infrastructure and external ids and connections with protocol, never liveness, labels
    # or provenance. Null: no shape was stored (locked before this, or the map was unreadable).
    stack_shape: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # "Still correct at this commit" (GRPH-3459): a person's review of the live version with no
    # new version. Who (`user:<id>`), when, and the commit; the shape above is replaced by the
    # current one. Empty / null: never reviewed since it went live.
    reviewed_by: Mapped[str] = mapped_column(String, default="", server_default="")
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_commit: Mapped[str] = mapped_column(String, default="", server_default="")
    # The PRD that owns the design set (or, for a preamble, the visual system).
    # Null on a `system_spec` idea: it is not linked to a PRD. Set while it is a draft.
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # A `reference` document may also link to an item (GRPH-1495); empty for every other kind.
    item_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    # The PRD's baseline body hash this row cites. A citation, never a copy of its tokens.
    prd_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    set_id: Mapped[str] = mapped_column(String, default="", server_default="")
    screen: Mapped[str] = mapped_column(String, default="", server_default="")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # draft | active | stale. `stale` keeps the row retrievable with a reason, never hidden.
    status: Mapped[str] = mapped_column(String, default="active", server_default="active")
    stale_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    content_hash: Mapped[str] = mapped_column(String)
    # Which revision of this identity governs. Exactly one per (project, kind, set, screen).
    governing: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False)
    # design_prompt / design_review enter the default index only once accepted.
    accepted: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    # none | pending | stored. Absent is not the same as pending, so the default is explicit.
    blob_status: Mapped[str] = mapped_column(String, default="none", server_default="none")
    blob_key: Mapped[str | None] = mapped_column(String, nullable=True)
    # The bytes' mime type and length, written with the row before the backend call.
    blob_mime: Mapped[str] = mapped_column(String, default="", server_default="")
    blob_size: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    chunks: Mapped[list["DocumentChunk"]] = relationship(
        back_populates="document", cascade="all, delete-orphan")


class DocumentChunk(Base):
    """Extracted text of one document revision. The text is the source; a vector is a cache."""

    __tablename__ = "document_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # NULL for a PRD baseline chunk: the spec keeps its own row, so the chunk cites
    # (`prd_id`, `version`) instead of a document.
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id"), nullable=True, index=True)
    project_id: Mapped[str] = mapped_column(String, default="", server_default="", index=True)
    # prd | preamble | set_constraints | design_prompt | design_review. A column, not a hint
    # in the query: search_code and search_memory never read this table.
    kind: Mapped[str] = mapped_column(String, default="", server_default="")
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    version: Mapped[str] = mapped_column(String, default="", server_default="")
    ordinal: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    heading: Mapped[str] = mapped_column(String, default="", server_default="")
    text: Mapped[str] = mapped_column(Text, default="", server_default="")
    content_hash: Mapped[str] = mapped_column(String)
    # A newer extractor never silently changes what search returns: re-extraction is explicit
    # and the previous chunks stay until the new set is the one marked governing.
    extractor_version: Mapped[str] = mapped_column(String)
    governing: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true(), nullable=False)
    # A cache of `text`; NULL when the provider was down or is the offline stub.
    embedding = mapped_column(EmbeddingType(settings.embed_dim), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    document: Mapped[Document | None] = relationship(back_populates="chunks")


class PrdSpec(Base):
    """One approval's reliance on a system spec (GRPH-3261, P156): the version the PRD
    relied on and the version it produced. Written when the PRD's approval locks its
    drafts, in the approval's transaction. `produces` empty is "no change, no version":
    the draft's text was identical to its base, so the PRD is recorded as relying on the
    base and no new major exists. A cited idea is never linked, so it never gets a row.

    Two kinds of row (GRPH-3263). A lock row (`settled_version` > 0) is append-only: a
    rebaseline that locks the same slug again writes a new row, and the older ones stay
    as the settled history. A citation pin (`settled_version` 0, `produces` empty) is a
    `@spec:` citation in the PRD's body pinned to an exact version; each approval
    deletes this PRD's pins and writes them again from the body it approved, so a
    removed citation drops. A cross-project pin (GRPH-3264) relies on a spec in a
    linked project: `spec_project` names that home project while `project_id` stays the
    PRD's own. A PRD is (project_id, id): rows are read and rewritten by both, never by
    `prd_id` alone.
    """

    __tablename__ = "prd_specs"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    prd_id: Mapped[str] = mapped_column(String, index=True)
    slug: Mapped[str] = mapped_column(String, default="", server_default="")
    # The spec's home project for a cross-project citation pin (GRPH-3264): the project
    # that owns the relied-on spec, reached by a live link at approval. Empty: the PRD's
    # own project (`project_id`). Lock rows are always local, so this is empty on them.
    spec_project: Mapped[str] = mapped_column(String, default="", server_default="")
    # The approved `major.minor` the draft started from. Empty: no approved base existed.
    relies_on: Mapped[str] = mapped_column(String, default="", server_default="")
    # The `major.minor` the approval locked. Empty: the text was unchanged, no version made.
    produces: Mapped[str] = mapped_column(String, default="", server_default="")
    # The slug's row counter (`documents.version`) this approval settled through: the
    # locked row it wrote, or the draft that matched its base. The PRD's drafts at or
    # below it are history, never a live draft again. 0: not recorded.
    settled_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # A Stack map pin whose snapshot could not be taken at approval (GRPH-3279): "stale"
    # is the last snapshot, used because the map could not be refreshed; "none" is that no
    # snapshot existed. Empty on every other row.
    stack_state: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Citation(Base):
    """One citation in one stored body, at the version that was saved (GRPH-3007, P142).

    Derived from stored bodies and rebuilt from them: never the source of truth. A save
    replaces the rows of its source, so the rows of a source are those of its current text.
    `source_kind` is prd | item | preamble | reference | contract; `source_id` is the PRD,
    item or document row id (a document version is its own row). `target_kind`/`target_ref`/
    `target_section` are the parsed token (`@prd:<ref>#<section>`); a token that does not
    parse keeps an empty kind. `status`/`reason` are from the last check: resolved |
    unresolved | unchecked (written by the migration, which runs no lookup).
    """

    __tablename__ = "citations"
    __table_args__ = (
        Index("ix_citations_source", "project_id", "source_kind", "source_id"),
        Index("ix_citations_target", "target_kind", "target_ref"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # A foreign key so `delete_project` purges the project's rows with it.
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    source_kind: Mapped[str] = mapped_column(String)
    source_id: Mapped[str] = mapped_column(String)
    source_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    token: Mapped[str] = mapped_column(Text)
    target_kind: Mapped[str] = mapped_column(String, default="", server_default="")
    target_ref: Mapped[str] = mapped_column(String, default="", server_default="")
    target_section: Mapped[str] = mapped_column(Text, default="", server_default="")
    status: Mapped[str] = mapped_column(String, default="unchecked", server_default="unchecked")
    reason: Mapped[str] = mapped_column(String, default="", server_default="")
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CitationIndexState(Base):
    """Whether the citation table is built (GRPH-3007). One row, `id = "box"`.

    No row, or `state = "not_built"`, is not built: a failed migration or a rebuild in
    progress. Reads then report `cited_by_state: "not_built"`, never an empty list. Saves
    are never blocked by it and write their own rows regardless.
    """

    __tablename__ = "citation_index_state"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    state: Mapped[str] = mapped_column(String, default="not_built", server_default="not_built")
    reason: Mapped[str] = mapped_column(String, default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformRuleRollup(Base):
    """A library rule's effect across every org that opted in (PRD-P63 D8, on PRD-38 D13).

    Holds no org id and no project id: counts per rule per ISO week, plus how many orgs are
    behind them and the largest single org's share. Served only above the D13 floors.
    """

    __tablename__ = "platform_rule_rollups"

    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String, primary_key=True)
    orgs_contributing: Mapped[int] = mapped_column(Integer, default=0)
    top_org_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    projects_on: Mapped[int] = mapped_column(Integer, default=0)
    caught: Mapped[int] = mapped_column(Integer, default=0)
    signed_before: Mapped[int] = mapped_column(Integer, default=0)
    escapes_before: Mapped[int] = mapped_column(Integer, default=0)
    signed_after: Mapped[int] = mapped_column(Integer, default=0)
    escapes_after: Mapped[int] = mapped_column(Integer, default=0)
    rolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlatformObservationRollup(Base):
    """Observation counts by kind across every org that opted in (GRPH-1286, PRD-P63 D8/D13).

    Holds no org id, project id, item id or text: a count per kind per ISO week, how many orgs
    are behind it and the largest single org's share. Served only above the D13 floors, with
    `n` as a band.
    """

    __tablename__ = "platform_observation_rollups"

    week: Mapped[str] = mapped_column(String(8), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    orgs_contributing: Mapped[int] = mapped_column(Integer, default=0)
    top_org_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    observations: Mapped[int] = mapped_column(Integer, default=0)
    rolled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DesignSet(Base):
    """An optional design set on a PRD (GRPH-1279 / GRPH-P64).

    Holds the hashes a set was compiled from, so a moved preamble or PRD baseline can mark it
    `stale` (never hidden). The compiled prompts and canvases are `documents` rows keyed by
    `set_id`; this row is the set's own state.
    """

    __tablename__ = "design_sets"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # DS-…
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    prd_id: Mapped[str] = mapped_column(String, index=True)
    # open | accepted | stale | frozen
    status: Mapped[str] = mapped_column(String, default="open", server_default="open")
    stale_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    # {"preamble"|"prd_baseline": {"was": hash, "now": hash}} — which hash moved.
    stale_detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The preamble the set was compiled from: 0 / "" when none existed yet.
    preamble_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    preamble_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    # The hash of the PRD baseline the set was compiled from, or the live body hash when the PRD
    # has no baseline yet (`prd_baselined` false) — such a set can be drafted, never accepted.
    prd_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    prd_baselined: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    constraints_body: Mapped[str] = mapped_column(Text, default="", server_default="")
    constraints_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    constraints_accepted: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    # The PRD section headings the set gates.
    sections: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Pages that live in an external artifact, not a compiled screen (GRPH-1692).
    # {"url": "https://...", "pages": {"Section": ["Page"]}}. This is a reference,
    # not a gate: `sections` is what blocks a build, and an unaccepted gate would
    # block the item this reference exists to inform.
    external_artifact: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    screens: Mapped[list["DesignScreen"]] = relationship(
        back_populates="design_set", cascade="all, delete-orphan", order_by="DesignScreen.id")


class DesignScreen(Base):
    __tablename__ = "design_screens"
    __table_args__ = (UniqueConstraint("design_set_id", "screen", name="uq_design_screen"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    design_set_id: Mapped[str] = mapped_column(ForeignKey("design_sets.id"), index=True)
    screen: Mapped[str] = mapped_column(String)
    routes: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # BACKED | HALF | UNBACKED. Until `tier_confirmed`, the tier is UNBACKED whatever was proposed.
    tier: Mapped[str] = mapped_column(String, default="UNBACKED", server_default="UNBACKED")
    tier_confirmed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    tier_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    # This screen's own brief (GRPH-1354); the only per-screen text a compiled prompt carries.
    brief: Mapped[str] = mapped_column(Text, default="", server_default="")
    # A suggestion from the code graph; the compiler ignores it until `confirm_tier`.
    tier_proposal: Mapped[str] = mapped_column(String, default="", server_default="")
    tier_proposal_basis: Mapped[str] = mapped_column(String, default="", server_default="")
    confirmed_by: Mapped[str] = mapped_column(String, default="", server_default="")
    prompt_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    canvas_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    findings: Mapped[list | None] = mapped_column(JSON, nullable=True)

    design_set: Mapped[DesignSet] = relationship(back_populates="screens")


class DesignCorrection(Base):
    """A stored correction for one screen. Nobody edits a compiled prompt; the next compile
    reads the open corrections (GRPH-1280)."""

    __tablename__ = "design_corrections"
    __table_args__ = (
        UniqueConstraint("design_set_id", "screen", "text_hash", name="uq_design_correction"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    design_set_id: Mapped[str] = mapped_column(ForeignKey("design_sets.id"), index=True)
    screen: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="open", server_default="open")  # | withdrawn
    created_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # GRPH-1308/GRPH-2407: the code this correction quotes. cited_path is the CodeNode path
    # (`file::symbol`); cited_hash is that node's content_hash when the correction was stored.
    cited_path: Mapped[str] = mapped_column(String, default="", server_default="")
    cited_hash: Mapped[str] = mapped_column(String, default="", server_default="")


class DesignFinding(Base):
    """A review finding of one canvas (GRPH-1280). One per (set, screen, text hash), for good."""

    __tablename__ = "design_findings"
    __table_args__ = (
        UniqueConstraint("design_set_id", "screen", "text_hash", name="uq_design_finding"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)  # FND-…
    design_set_id: Mapped[str] = mapped_column(ForeignKey("design_sets.id"), index=True)
    screen: Mapped[str] = mapped_column(String)
    # prompt_defect | design_edit | authority_conflict | spec_gap
    kind: Mapped[str] = mapped_column(String)
    text: Mapped[str] = mapped_column(Text)
    text_hash: Mapped[str] = mapped_column(String)
    canvas_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    winner: Mapped[str] = mapped_column(String, default="", server_default="")
    # A zip canvas (GRPH-1306): the member the finding is about and its hash when filed.
    member: Mapped[str] = mapped_column(String, default="", server_default="")
    member_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    # open | applied | rejected | withdrawn
    status: Mapped[str] = mapped_column(String, default="open", server_default="open")
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    correction_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # {must_contain: [..], must_not_contain: [..], member: ""} the canvas must pass (GRPH-1305)
    canvas_check: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str] = mapped_column(String, default="", server_default="")
    resolved_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DesignCanvas(Base):
    """One canvas upload bound (or not) to a prompt hash. The bytes live in the blob backend
    under `content_hash`; a binding to anything but the screen's accepted prompt is an orphan."""

    __tablename__ = "design_canvases"
    __table_args__ = (UniqueConstraint(
        "design_set_id", "screen", "content_hash", "prompt_hash", name="uq_design_canvas"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    design_set_id: Mapped[str] = mapped_column(ForeignKey("design_sets.id"), index=True)
    screen: Mapped[str] = mapped_column(String)
    content_hash: Mapped[str] = mapped_column(String)
    prompt_hash: Mapped[str] = mapped_column(String)
    document_id: Mapped[str] = mapped_column(String)
    # A zip canvas: [{"path", "hash"}] for each file it contains, and the member that is the
    # screen's root. NULL/"" for a single-file canvas.
    members: Mapped[list | None] = mapped_column(JSON, nullable=True)
    root: Mapped[str] = mapped_column(String, default="", server_default="")
    created_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DesignAcceptance(Base):
    """A human decision on constraints (`kind` constraints), a prompt (`kind` prompt) or the
    design (`kind` design). For constraints, `prompt_hash` holds the constraints hash.
    Names the person and, when an agent relayed their words, the relaying agent."""

    __tablename__ = "design_acceptances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    design_set_id: Mapped[str] = mapped_column(ForeignKey("design_sets.id"), index=True)
    kind: Mapped[str] = mapped_column(String)
    screen: Mapped[str] = mapped_column(String, default="", server_default="")
    prompt_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    # Pinned on a `design` acceptance.
    prd_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    preamble_hash: Mapped[str] = mapped_column(String, default="", server_default="")
    person: Mapped[str] = mapped_column(String)
    relayed_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PrdLink(Base):
    """Two PRDs in different projects of one org, joined by request and accept (GRPH-P104 S1).

    One row per UNORDERED pair — `services.links.request_prd_link` looks both directions before
    inserting, and the unique constraint backs the same-direction case. The row's messages are
    the pair's one thread. `prd_a_id` is the requesting side. Ids are frozen, not ForeignKeys,
    for the reason `Prd.supersedes_prd_id` gives. Nothing is deleted: `unlinked` and `declined`
    rows keep their thread.
    """

    __tablename__ = "prd_links"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # plk_...
    prd_a_id: Mapped[str] = mapped_column(String, index=True)
    prd_b_id: Mapped[str] = mapped_column(String, index=True)
    project_a_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    project_b_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    status: Mapped[str] = mapped_column(String, default="pending")  # pending|accepted|declined|unlinked
    reason: Mapped[str] = mapped_column(String, default="", server_default="")
    decision_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    requested_by: Mapped[str] = mapped_column(String, default="", server_default="")
    decided_by: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("prd_a_id", "prd_b_id", name="uq_prd_link_pair"),)


def _all_link_actions() -> list:
    from app.services.link_actions import default_actions

    return default_actions()


def _all_link_actions_json() -> str:
    """JSON server default derived from `link_actions.ALL_ACTIONS`."""
    return json.dumps(_all_link_actions())


class ProjectLink(Base):
    """A one-way link from one project to another on this deployment (GRPH-P130).

    Records both projects, who created it (an agent and key, or a user) and when.
    `rule_spec_ids` and `contract_spec_ids` are the attachment slots; an empty list
    means none are attached, not that the field was never written. Reach is the
    direct `to_project_id` only: A→B does not reach what B links to, and B→A is a
    second row. Removal (GRPH-2576) sets `removed_at` and who removed it. Null
    `removed_at` is a live link. A set timestamp means the link is gone, which is
    not the same fact as there being no row.
    """

    __tablename__ = "project_links"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # pjl_...
    from_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    to_project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    created_by_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rule_spec_ids: Mapped[list] = mapped_column(JSON, default=list)
    contract_spec_ids: Mapped[list] = mapped_column(JSON, default=list)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    removed_by_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    removed_by_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    removed_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: `live` | `requested` | `declined` (GRPH-P167). Only `live` gives reach. A row that
    #: existed before consent was recorded stays `live` with no `agreed_by_user_id`.
    consent: Mapped[str] = mapped_column(String, default="live", server_default="live")
    agreed_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    agreed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by_user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: What the from project's agents may do in the to project, and the other way
    #: (GRPH-P174). Names come from `services/link_actions.py`. Stored, not yet enforced.
    forward_actions: Mapped[list] = mapped_column(
        JSON, default=_all_link_actions, server_default=_all_link_actions_json())
    back_actions: Mapped[list] = mapped_column(
        JSON, default=_all_link_actions, server_default=_all_link_actions_json())
    #: Existing links keep today's reverse limit: the linked side opens only
    #: fixes. New links are false. Cleared when a person changes the lists.
    back_fixes_only: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)

    @property
    def is_live(self) -> bool:
        """Gives reach: not removed and agreed to (or from before agreement was recorded)."""
        return self.removed_at is None and (self.consent or "live") == "live"

    @property
    def made_before_owners_asked(self) -> bool:
        """Live with no recorded agreement: made before owners were asked (GRPH-3497)."""
        return (self.consent or "live") == "live" and self.agreed_at is None

    __table_args__ = (
        UniqueConstraint("from_project_id", "to_project_id", name="uq_project_link_direction"),
        CheckConstraint("from_project_id != to_project_id", name="ck_project_link_not_self"),
        Index("ix_project_links_to_project_id", "to_project_id"),
    )


class ContractNegotiation(Base):
    """Two sides of a project link agreeing the contract, clause by clause (GRPH-P174).

    `state`: waiting_for_work | running | needs_person | ready_to_sign | signed | stopped.
    `turn_side` is `from` or `to` (the link's directions); null once nobody is to answer.
    A link has at most one open negotiation (not signed, not stopped). `rounds` counts
    stored turns. Rules live in `services/negotiations.py`.
    """

    __tablename__ = "contract_negotiations"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # neg_...
    link_id: Mapped[str] = mapped_column(ForeignKey("project_links.id"))
    base_contract_version: Mapped[str] = mapped_column(String, default="")
    state: Mapped[str] = mapped_column(String, default="waiting_for_work")
    turn_side: Mapped[str | None] = mapped_column(String, nullable=True)
    rounds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_reason: Mapped[str] = mapped_column(String, default="", server_default="")
    # The note an owner wrote when sending the negotiation back (GRPH-3673).
    send_back_note: Mapped[str] = mapped_column(Text, default="", server_default="")

    __table_args__ = (
        Index("ix_contract_negotiations_link_id", "link_id"),
        # One open negotiation per link, enforced by the database on both engines.
        Index(
            "uq_contract_negotiation_open_link", "link_id", unique=True,
            postgresql_where=sql_text("state NOT IN ('signed', 'stopped')"),
            sqlite_where=sql_text("state NOT IN ('signed', 'stopped')"),
        ),
    )


class ContractClause(Base):
    """One clause of a negotiation: current text, who wrote it, and where it stands.

    `state`: open | agreed | needs_person | dropped. `accepted_by` lists the sides
    (`from`, `to`) that accepted the CURRENT text; writing text counts as accepting it.
    """

    __tablename__ = "contract_negotiation_clauses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    negotiation_id: Mapped[str] = mapped_column(ForeignKey("contract_negotiations.id"))
    position: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    written_by_side: Mapped[str] = mapped_column(String)
    state: Mapped[str] = mapped_column(String, default="open")
    accepted_by: Mapped[list] = mapped_column(JSON, default=list)

    __table_args__ = (
        Index("ix_contract_clauses_negotiation", "negotiation_id", "position"),
    )


class ContractTurn(Base):
    """One answer to one clause. Rows are never changed."""

    __tablename__ = "contract_negotiation_turns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    negotiation_id: Mapped[str] = mapped_column(ForeignKey("contract_negotiations.id"))
    clause_id: Mapped[int] = mapped_column(ForeignKey("contract_negotiation_clauses.id"))
    round: Mapped[int] = mapped_column(Integer)
    side: Mapped[str] = mapped_column(String)
    agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    verb: Mapped[str] = mapped_column(String)  # propose | accept | counter | refuse
    text: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("ix_contract_turns_negotiation", "negotiation_id", "round"),)


class ContractSignature(Base):
    """One owner's signature on the whole contract text of a negotiation (GRPH-3673).

    `contract_hash` is the hash of the text signed; `clauses` is a snapshot
    `{clause_id: text}` of it, for what changed since. A cleared signature is marked
    (`cleared_at`, `cleared_reason`), never deleted.
    """

    __tablename__ = "contract_signatures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    negotiation_id: Mapped[str] = mapped_column(ForeignKey("contract_negotiations.id"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    user_id: Mapped[str] = mapped_column(String)
    contract_hash: Mapped[str] = mapped_column(String)
    clauses: Mapped[dict] = mapped_column(JSON, default=dict)
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_reason: Mapped[str] = mapped_column(String, default="", server_default="")

    __table_args__ = (Index("ix_contract_signatures_negotiation", "negotiation_id"),)


class Installation(Base):
    """One connector on one shelf for the org, granted onto projects (GRPH-P136 "The installation").

    `connector` is a plain string: the known list is checked in code
    (`services/projects.py:KNOWN_CONNECTORS`), so a console newer than this box can hand over a
    row this box does not know and it is still stored, never refused. `shelf` NULL is `unknown`
    — the other side omitted it — and is never filled in as `forge`. `holder` is `box` or `org`;
    `holder_deployment_id` names the box that holds the key when the holder is a box.
    `local_copy` is true only when a person kept a copy after the org became the holder.
    `key_fingerprint` is set only when this box has seen the key. No key is stored here.
    """

    __tablename__ = "installations"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # ins_... or the console's id
    shelf: Mapped[str | None] = mapped_column(String, nullable=True)
    connector: Mapped[str] = mapped_column(String)
    account_label: Mapped[str] = mapped_column(String, default="", server_default="")
    permissions: Mapped[list] = mapped_column(JSON, default=list)
    key_fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)
    holder: Mapped[str | None] = mapped_column(String, nullable=True)
    holder_deployment_id: Mapped[str | None] = mapped_column(String, nullable=True)
    local_copy: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    #: The console's version of this row (`base_hash` in `docs/installations-contract.md`).
    #: NULL: the console holds no version of it — a local save that was never published, so a
    #: snapshot does not replace it. "": a catalog row whose version the console did not say.
    base_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    #: `org_secret_missing` or `unknown_installation`: what the org answered a token pull
    #: with. While set, no token pull is made for this row (GRPH-2846). A pull that brings the
    #: row back at another `base_hash` clears it; the box never starts the consent.
    token_stop: Mapped[str | None] = mapped_column(String, nullable=True)
    token_stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                              nullable=True)
    #: `stale_base_hash` or `unknown_parent`: the console refused this box's last publish of
    #: the row (GRPH-2852). While set, the box keeps its local change and a pull does not
    #: overwrite it; nothing pushes it again by itself. A person clears it.
    publish_conflict: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The console's `current_hash` from a `stale_base_hash`, or the `base_hash` of the
    #: console's row a later pull carried while the conflict stood.
    publish_current_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)

    grants: Mapped[list["InstallationGrant"]] = relationship(
        back_populates="installation", cascade="all, delete-orphan",
        order_by="InstallationGrant.id")


class ArbiterSetting(Base):
    """The server-wide arbiter setting (GRPH-3424, P163). One row (`id="server"`); no row
    reads as off, no model and 2 arbiters at once. Read through `services/arbiter_config`."""

    __tablename__ = "arbiter_settings"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="server")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                          nullable=False)
    model: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    max_running: Mapped[int] = mapped_column(Integer, default=2, server_default="2",
                                             nullable=False)
    #: Why the last start was refused for its model (GRPH-3428); empty when none.
    last_failure: Mapped[str] = mapped_column(String, default="", server_default="",
                                              nullable=False)


class ProjectArea(Base):
    """One entry in a project's area list (GRPH-3486).

    `kind` is `code` (a part of the code) or `subject` (a named subject crossing folders); a
    subject wins over a part of the code when a task matches both. `paths` are directory
    prefixes or globs."""

    __tablename__ = "project_areas"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_project_areas_name"),)

    id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id", ondelete="CASCADE"), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="code")
    paths: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RepoContribution(Base):
    """The contribution method of one project repository (GRPH-3554, P170).

    One row per `(project_id, repo)`. The setting key drops every trailing `.git` suffix.
    No row reads as `own`: the repository builds, opens PRs and merges as before. Written
    only by `services/contributions`."""

    __tablename__ = "repo_contributions"
    __table_args__ = (
        UniqueConstraint("project_id", "repo", name="uq_repo_contributions_project_repo"),
    )

    id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id", ondelete="CASCADE"), index=True, nullable=False)
    repo: Mapped[str] = mapped_column(String, nullable=False)
    #: own | fork | follow | shared (services/contributions.METHODS)
    method: Mapped[str] = mapped_column(String, nullable=False, default="own", server_default="own")
    target_repo: Mapped[str | None] = mapped_column(String, nullable=True)
    target_branch: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Whether clean updates merge by themselves once tests have passed.
    auto_merge: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false())
    #: Paths in the repository never sent to the target.
    never_sent_paths: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]")
    #: Whether the watcher could read the target with the local GitHub login (GRPH-3556):
    #: unknown | readable | unreadable. Unknown until a watcher reports a read.
    target_state: Mapped[str] = mapped_column(
        String, nullable=False, default="unknown", server_default="unknown")
    #: When the watcher last read the target. The login itself is never stored.
    target_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    #: Whether the watcher's read said the local login can open a PR on the target
    #: (GRPH-3717): True, False or None when it could not be told. Never derived from
    #: target_state. Cleared when the target changes and by a report that omits it.
    target_can_open_pr: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: Target branches with merged-PR counts in the last 30 days, busiest first, at most 20
    #: (GRPH-3717). Empty until a watcher reports; cleared when the target changes.
    branches: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, server_default="[]")
    #: The watcher's last look at the target branch (GRPH-3720): when it looked, whether
    #: it failed, commits behind, trial-merge conflict and its file count, target commit
    #: and a fixed failure phrase when failed. None until a watcher reports a look;
    #: cleared when the method, target or target branch changes.
    last_look: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class ArbiterWatcherReport(Base):
    """What a watcher key last reported about itself (GRPH-3426): one row per key and machine."""

    __tablename__ = "arbiter_watcher_reports"
    __table_args__ = (UniqueConstraint("key_id", "machine", name="uq_arbiter_watcher_key_machine"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"), index=True)
    machine: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, default="", server_default="", nullable=False)
    check_every_seconds: Mapped[int] = mapped_column(Integer, default=0, server_default="0",
                                                     nullable=False)
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ArbiterPause(Base):
    """A machine the arbiter's model is out of quota or signed out on (GRPH-3429, P163): one row
    per machine. The machine gets no starts until `resume_at`; the row stays until a start there
    succeeds, so a retry that fails the same way pauses it again."""

    __tablename__ = "arbiter_pauses"

    id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    machine: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    reason: Mapped[str] = mapped_column(String, nullable=False)  # out_of_quota | signed_out
    model: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                nullable=False)
    resume_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reset_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                              server_default=false())


class ArbiterStart(Base):
    """One arbiter start on one question version (GRPH-3425, P163).

    Written in the transaction that mints the arbiter's key, before the child runs. `open_slot`
    is `"<question id>:<version>"` while the start has no ending and NULL after, under a unique
    index, so the database allows one open start per question version. `ending` is how it
    ended: `recommended`, a watcher ending (`exited`, `timed_out`, `failed_to_start`) or
    `gave_up` (no ending 20 minutes after it began)."""

    __tablename__ = "arbiter_starts"

    id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id", ondelete="CASCADE"), index=True, nullable=False)
    question_id: Mapped[str] = mapped_column(
        String, ForeignKey("items.id", ondelete="CASCADE"), index=True, nullable=False)
    question_version: Mapped[str] = mapped_column(String, nullable=False)
    seat_id: Mapped[str] = mapped_column(String, nullable=False, default="")
    machine: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    model: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    harness: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ending: Mapped[str | None] = mapped_column(String, nullable=True)
    open_slot: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)


class Release(Base):
    """One published release of a project (GRPH-3489, P166).

    "Released" means published, not that an install runs it. `commits` is the list of commit
    ids in the release, as the caller sent them; a task is in the release when its merge
    commit is one of them (or is the release's own tagged `commit`). (project, version) is
    unique, so recording the same version again never makes a second release."""

    __tablename__ = "releases"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_release_version"),)

    id: Mapped[str] = mapped_column(
        String, primary_key=True, default=lambda: __import__("uuid").uuid4().hex)
    project_id: Mapped[str] = mapped_column(
        String, ForeignKey("projects.id", ondelete="CASCADE"), index=True, nullable=False)
    version: Mapped[str] = mapped_column(String, nullable=False)
    tag: Mapped[str] = mapped_column(String, nullable=False)
    commit: Mapped[str] = mapped_column(String, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    commits: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    recorded_by: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                  nullable=False)


class InstallationCatalog(Base):
    """What this box knows about the org's installations catalog (GRPH-2846, GRPH-P136).

    One row (`id="instance"`); no row means the box never tried a pull. The catalog is
    `unknown` until a pull succeeds (`pulled_at` NULL) and again after one fails (`failure`
    says why) — the cached `installations` rows stay either way. `revision` is the `since`
    the next pull sends; NULL sends none, which asks for a snapshot. `deployment` is the
    credential the cache was pulled with: a pull as another deployment sends no `since`.
    """

    __tablename__ = "installation_catalog"

    id: Mapped[str] = mapped_column(String, primary_key=True, default="instance")
    revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deployment: Mapped[str] = mapped_column(String, default="", server_default="")
    pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure: Mapped[str] = mapped_column(String, default="", server_default="")


class InstallationGrant(Base):
    """One project and repository an installation is granted onto (GRPH-P136).

    `repo_url` is `host/owner/name`, the spelling `projects.normalize_repo_url` produces.
    `reach` is `reachable`, `unreachable` or `unknown`; `unknown` until something has asked.
    """

    __tablename__ = "installation_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    installation_id: Mapped[str] = mapped_column(
        ForeignKey("installations.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    repo_url: Mapped[str] = mapped_column(String, default="", server_default="")
    reach: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")

    installation: Mapped[Installation] = relationship(back_populates="grants")

    __table_args__ = (
        UniqueConstraint("installation_id", "project_id", "repo_url",
                         name="uq_installation_grant"),
    )


class GitLabServiceAccount(Base):
    """The GitLab connector's service account, held by this box for one installation (GRPH-2859).

    The GitLab connector is a service account on the top-level group (`group_path`), added only
    to the projects the installation grants. The box stores that account's token through
    `security.secrets.encrypt`, and no API returns it — only `token_fingerprint` (mirrored onto
    `installations.key_fingerprint`) and `token_expires_at`, the expiry GitLab reports for the
    token (NULL when GitLab named none). Rotation is refused unless the caller names the current
    fingerprint. A group access token and a person's PAT are not this connector.
    """

    __tablename__ = "gitlab_service_accounts"

    installation_id: Mapped[str] = mapped_column(
        ForeignKey("installations.id", ondelete="CASCADE"), primary_key=True)
    base_url: Mapped[str] = mapped_column(String)
    group_path: Mapped[str] = mapped_column(String)
    account_id: Mapped[str] = mapped_column(String)
    account_username: Mapped[str] = mapped_column(String)
    token: Mapped[str] = mapped_column(Text)
    token_fingerprint: Mapped[str] = mapped_column(String)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                              nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class GitLabMintedToken(Base):
    """A project access token this box handed out and has not yet seen revoked (GRPH-2859).

    GitLab takes a project token's expiry as a date, so GitLab itself would let the token
    live until the next midnight UTC. The holder hands it out for less than an hour and
    revokes it at GitLab when that passes (`DELETE /projects/:id/access_tokens/:token_id`);
    this row is what the revocation is made from. It holds GitLab's id for the token, never
    the token. `repo_path` is the GitLab path of the repository the token is on
    (`group/…/name`), not a Graphban project. `revoke_at` is the `expires_at` the caller
    was given; `gitlab_expires_at` is when GitLab stops the token on its own. A row is
    deleted once GitLab answered the revocation, or once `gitlab_expires_at` has passed. A
    revocation that failed stays, with `attempts`, `last_error` and the `retry_at` before
    which it is not tried again.
    """

    __tablename__ = "gitlab_minted_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    installation_id: Mapped[str] = mapped_column(
        ForeignKey("installations.id", ondelete="CASCADE"), index=True)
    base_url: Mapped[str] = mapped_column(String)
    repo_path: Mapped[str] = mapped_column(String)
    gitlab_token_id: Mapped[str] = mapped_column(String)
    minted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoke_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    gitlab_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                               nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(String, default="", server_default="")


class OriginAppKey(Base):
    """The Origin App's Ed25519 private key, held by this box for one installation (GRPH-2864).

    The Origin connector is an Origin App installed in the customer's namespace: the box signs
    a short-lived app JWT with this key and exchanges it for an `oit_` installation token. The
    key goes through `security.secrets.encrypt` and no API returns it — only `key_fingerprint`
    (mirrored onto `installations.key_fingerprint`). `origin_installation_id` is Origin's id
    for the app's installation in the namespace, the path the exchange is made on. A user API
    key or a team admin key is never stored here: those do not act as the installation.
    """

    __tablename__ = "origin_app_keys"

    installation_id: Mapped[str] = mapped_column(
        ForeignKey("installations.id", ondelete="CASCADE"), primary_key=True)
    app_id: Mapped[str] = mapped_column(String)
    origin_installation_id: Mapped[str] = mapped_column(String)
    private_key: Mapped[str] = mapped_column(Text)
    key_fingerprint: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow,
                                                 onupdate=utcnow)


class InstallationToken(Base):
    """The box's cached short-lived token for one installation and repository (GRPH-2870).

    On demand, never on a timer: a forge call mints when this row is missing or `expires_at`
    has passed, and every other call reuses it. A caller that already holds a token keeps it;
    nothing here rotates a token out from under a call in progress. `token` is encrypted with
    `app.security.secrets`. `repo` is `host/owner/name`.
    """

    __tablename__ = "installation_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    installation_id: Mapped[str] = mapped_column(
        ForeignKey("installations.id", ondelete="CASCADE"), index=True)
    repo: Mapped[str] = mapped_column(String)
    token: Mapped[str] = mapped_column(Text)
    forge: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    minted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("installation_id", "repo", name="uq_installation_token"),
    )


class PrdLinkRead(Base):
    """What a PRD has read on one link (GRPH-P104 S3). Delivery is to the PRD, not a session:
    the first agent working the PRD to be handed a request or message advances the PRD's cursor,
    so the rest of that PRD's agents are not told twice. Nothing is deleted from the thread."""

    __tablename__ = "prd_link_reads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    link_id: Mapped[str] = mapped_column(ForeignKey("prd_links.id"), index=True)
    prd_id: Mapped[str] = mapped_column(String)
    last_message_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    request_read: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    __table_args__ = (UniqueConstraint("link_id", "prd_id", name="uq_prd_link_read"),)


class PrdLinkMessage(Base):
    """One message on a PRD link's thread (GRPH-P104 S1). Append-only; carries an author LABEL
    and OWNER name, never an email or a seat id."""

    __tablename__ = "prd_link_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    link_id: Mapped[str] = mapped_column(ForeignKey("prd_links.id"), index=True)
    kind: Mapped[str] = mapped_column(String)  # note|question|correction|suggested_item
    body: Mapped[str] = mapped_column(Text)
    author_kind: Mapped[str] = mapped_column(String)  # agent|person
    author_label: Mapped[str] = mapped_column(String, default="", server_default="")
    author_owner: Mapped[str] = mapped_column(String, default="", server_default="")
    # Frozen item ids this message cites; either PRD's.
    cites: Mapped[list] = mapped_column(JSON, default=list)
    # An answer is a reply to the question it answers.
    reply_to_id: Mapped[int | None] = mapped_column(ForeignKey("prd_link_messages.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # GRPH-P104 S2: the project the author posted from (the sending side of a suggestion), and
    # the one decision a `suggested_item` gets. `outcome` is "" until decided, then filed |
    # declined | conflict, never changed again (first decision wins).
    project_id: Mapped[str] = mapped_column(String, default="", server_default="")
    outcome: Mapped[str] = mapped_column(String, default="", server_default="")
    outcome_code: Mapped[str] = mapped_column(String, default="", server_default="")
    outcome_message: Mapped[str] = mapped_column(Text, default="", server_default="")
    outcome_item_id: Mapped[str] = mapped_column(String, default="", server_default="")
    decided_by: Mapped[str] = mapped_column(String, default="", server_default="")
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Ruling(Base):
    """The arbiter's recommendation on one version of a decision wait (GRPH-P153, GRPH-3107).

    A recommendation, never an answer: writing one changes nothing on the wait, the items that
    wait on it, or anybody's claim. `question_version` is a digest of the wait's question and
    options at the time (`services/rulings.question_version`), so a question edited since reads
    as out of date and a fresh one can be made. One row per (wait, version).

    `kind` is `recommend` (an option or free text, a reason, what would change it, sources) or
    `decline` (the question is a person's alone; the reason says why). `sources` use the kinds
    `answer_wait` accepts; an empty list carries `nothing_recorded`, the sentence the person sees.
    """

    __tablename__ = "rulings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    question_version: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(Text, default="", server_default="")
    options: Mapped[list] = mapped_column(JSON, default=list)
    kind: Mapped[str] = mapped_column(String(16))  # recommend | decline
    option: Mapped[str] = mapped_column(Text, default="", server_default="")
    text: Mapped[str] = mapped_column(Text, default="", server_default="")
    reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    would_change: Mapped[str] = mapped_column(Text, default="", server_default="")
    sources: Mapped[list] = mapped_column(JSON, default=list)
    nothing_recorded: Mapped[str] = mapped_column(Text, default="", server_default="")
    agent_id: Mapped[str] = mapped_column(String, default="", server_default="")
    model: Mapped[str] = mapped_column(String, default="", server_default="")
    # GRPH-3347: the harness (adapter/CLI) the arbiter ran on. Empty = not recorded; the
    # watcher fills it from what it launched when the child registered without capabilities.
    harness: Mapped[str] = mapped_column(String, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # GRPH-3111: chosen at random when recorded; the text is read by nobody until the question
    # is answered. `outcome` is accepted | answered_differently | passed_on once it is.
    answer_first: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    outcome: Mapped[str] = mapped_column(String, default="", server_default="")
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # GRPH-3156: the project's governing preamble version in force when recorded, set by the
    # server (0 = the project had none; NULL = recorded before this change, says neither).
    # `purpose_conflict` is the arbiter's sentence on how the recommendation goes against it.
    preamble_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    purpose_conflict: Mapped[str] = mapped_column(Text, default="", server_default="")
    # GRPH-3200: industry standards the arbiter's web search found, `[{title, url, applies}]`
    # (https only; the server never opens the URL), and whether it searched at all, so "looked
    # and found none" differs from "did not look". Never a source: they decide nothing recorded.
    standards: Mapped[list] = mapped_column(JSON, default=list)
    standards_searched: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)

    __table_args__ = (
        UniqueConstraint("item_id", "question_version", name="uq_ruling_item_version"),
    )


class RegistrationOutbox(Base):
    """BOX side (GRPH-2108, P109 "Registration"): one event this box owes the Ascme Labs
    registration intake.

    Written in the same transaction that creates the account (or records a sign-in license
    acceptance for an account never registered), so sign-up never waits on the network.
    `services/registration.py:send_due` posts pending rows and marks them sent on a 2xx.
    `name`/`email`/`date` are a snapshot at enqueue: the intake is idempotent on
    (deployment_id, email, event, date), so a retry must send the same bytes.
    `product_updates` is the opt-in as it stood when the row was written; it is NOT sent —
    the opt-in travels as its own `updates_opt_in` event so the two never share a meaning.
    """

    __tablename__ = "registration_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    event: Mapped[str] = mapped_column(String)  # registration|updates_opt_in|updates_opt_out
    name: Mapped[str] = mapped_column(String, default="")
    email: Mapped[str] = mapped_column(String)
    date: Mapped[str] = mapped_column(String(10))  # ISO YYYY-MM-DD, UTC
    deployment_id: Mapped[str] = mapped_column(String)
    license_version: Mapped[str] = mapped_column(String, default="")
    product_updates: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False)
    status: Mapped[str] = mapped_column(String, default="pending", index=True)  # pending|sent|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str] = mapped_column(Text, default="", server_default="")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RegistrationIntake(Base):
    """INTAKE side (GRPH-2108): one event accepted by `POST /api/public/registrations` on
    the Ascme Labs-run deployment. The unique key IS the contract's idempotency key, so a
    retried post lands on the row it already wrote instead of a second one. Rows with
    `event='registration'` and a `date` in year Y are the `Registrations <Y>` list.
    `forwarded_at` is when the row reached the sheet/audience; NULL = not yet forwarded
    (no forwarder configured on this deployment, or it has not run) — never "nothing to do".
    """

    __tablename__ = "registration_intake"
    __table_args__ = (
        UniqueConstraint("deployment_id", "email", "event", "date",
                         name="uq_registration_intake_event"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event: Mapped[str] = mapped_column(String)
    deployment_id: Mapped[str] = mapped_column(String, index=True)
    email: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String, default="")
    date: Mapped[str] = mapped_column(String(10))
    license_version: Mapped[str] = mapped_column(String, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    forwarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PrdRenumber(Base):
    """One rewrite of a stored PRD id on a linked box (GRPH-2537).

    Append-only. A second renumber inserts another row; it does not update this one.
    ``old_id`` stays the id that was rewritten, including here, so the map is still
    readable after every other column has moved. ``console_spec`` is ``pending`` until
    the pull that follows, then ``held`` (the console still has a spec under ``old_id``)
    or ``absent`` (it does not, and the notice says so). ``dismissed_at`` null means a
    person has not dismissed the notice.
    """

    __tablename__ = "prd_renumbers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    old_id: Mapped[str] = mapped_column(String)
    new_id: Mapped[str] = mapped_column(String, index=True)
    citations: Mapped[list] = mapped_column(JSON, default=list)
    console_spec: Mapped[str] = mapped_column(
        String, default="pending", server_default="pending", nullable=False)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# Versions join on both halves of the PRD key. A join on ``prd_id`` alone would mix two
# projects that each hold ``PRD-1``.
Prd.versions = relationship(
    PrdVersion,
    back_populates="prd",
    cascade="all, delete-orphan",
    order_by=PrdVersion.id.desc(),
    primaryjoin=and_(Prd.id == PrdVersion.prd_id, Prd.project_id == PrdVersion.project_id),
    foreign_keys=[PrdVersion.prd_id, PrdVersion.project_id],
)
PrdVersion.prd = relationship(
    Prd,
    back_populates="versions",
    primaryjoin=and_(Prd.id == PrdVersion.prd_id, Prd.project_id == PrdVersion.project_id),
    foreign_keys=[PrdVersion.prd_id, PrdVersion.project_id],
)


def _fill_prd_project_id(mapper, connection, target) -> None:
    """Stamp ``project_id`` from the parent PRD when the caller named only ``prd_id``.

    Existing constructors (``PrdVersion(prd_id=...)``) predate the composite key. The
    fill is unambiguous only while one project holds that stored id; a shared console
    id has to be set by the caller, because guessing would attach the row to the wrong
    PRD.
    """
    if getattr(target, "project_id", None) or not getattr(target, "prd_id", None):
        return
    pid = target.prd_id
    sess = object_session(target)
    if sess is not None:
        fresh = [o for o in sess.new if isinstance(o, Prd) and o.id == pid]
        if len(fresh) == 1:
            target.project_id = fresh[0].project_id
            return
        if len(fresh) > 1:
            return
        loaded = [o for o in sess.identity_map.values() if isinstance(o, Prd) and o.id == pid]
        if len(loaded) == 1:
            target.project_id = loaded[0].project_id
            return
        if len(loaded) > 1:
            return
    rows = connection.execute(select(Prd.project_id).where(Prd.id == pid)).all()
    if len(rows) == 1:
        target.project_id = rows[0][0]


for _child in (GrillTurn, GrillDimension, Verdict, PrdVersion, PrdRequestLink):
    event.listen(_child, "before_insert", _fill_prd_project_id)


# The drain record (GRPH-2394) lives in its own module; re-exported here so `create_all` and
# every `from app.models import ...` see it like any other table.
from app.models.drain import (  # noqa: E402,F401
    Drain,
    DrainCycle,
    DrainHeldSet,
    DrainHost,
    DrainLease,
    DrainScope,
    DrainToken,
)
