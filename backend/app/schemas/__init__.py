from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Literal

from pydantic import (
    AliasChoices, BaseModel, ConfigDict, EmailStr, Field, computed_field, field_validator,
    model_serializer,
)

# Imports nothing from `app`, so this cannot cycle back through schemas.
from app.services import tool_tiers as tool_tiers_svc

# The preference document's vocabularies have one owner and it is the service, so they are
# referenced here rather than restated — AGENTS.md's rule for `items.STATUSES`. Neither module
# imports schemas (nor does anything they import), so neither can cycle back here.
from app.services import items as items_svc
from app.services import preferences as prefs_svc
from app.services import projects as projects_svc
from app.security.emails import check_new_account_email


class ORMModel(BaseModel):
    # populate_by_name so the `id` fields aliased to a rendered `key` (PRD-13) can still
    # be constructed by field name in tests and hand-built payloads.
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


# A user-visible key is RENDERED from the project's current tag + the entity's number;
# the stored id is frozen and internal. These aliases are what keep a stored id out of
# every response — including reference fields like `prd_id`, which would otherwise leak
# an old tag through the back door after a retag.
def _key(alias: str, **kw):
    return Field(validation_alias=alias, **kw)


# ---- Auth ----
class LoginIn(BaseModel):
    email: EmailStr
    password: str
    # The machine `gban` keeps in its home directory (GRPH-P137 Sessions). Present = a CLI
    # sign-in, and the session names that machine; absent = a browser sign-in (the web
    # login form sends neither, and an older gban's password login reads as one until it
    # upgrades — the row still exists, only the kind is the quieter guess).
    machine_id: str = ""
    label: str = ""


class PasswordChangeIn(BaseModel):
    current_password: str
    # Same floor as RegisterIn, spelled the same way rather than read from
    # `settings.min_password_length` — that setting is currently unused, and having one
    # path honour it while the other hardcodes 8 is how the two quietly diverge.
    new_password: str = Field(min_length=8, max_length=200)


class PasswordResetRequestIn(BaseModel):
    email: str


class PasswordResetConfirmIn(BaseModel):
    token: str
    # Same floor as RegisterIn and PasswordChangeIn, spelled the same way for the reason
    # given there: one path honouring `settings.min_password_length` while the others
    # hardcode 8 is how the three quietly diverge.
    new_password: str = Field(min_length=8, max_length=200)


class RegisterIn(BaseModel):
    name: str
    email: EmailStr
    handle: str
    password: str = Field(min_length=8, max_length=200)
    # Hosted onboarding (AL-74b): a valid org-invite token lets a user sign up even
    # when open self-serve registration is closed, and auto-joins them to the org.
    invite_token: str | None = None
    # "I agree to the license terms" (GRPH-2107). Defaults to False so an omitted box is
    # refused by the router with a field-level 422, never a silent account.
    accept_license: bool = False
    # Ascme Labs product-update emails (GRPH-2109): an unchecked box on sign-up and invite
    # sign-up. True queues `updates_opt_in` after the registration; False queues nothing.
    product_updates: bool = False

    # A new account email must be able to receive mail (GRPH-2102). Input schemas only:
    # LoginIn and every *Out keep plain EmailStr so an existing account still signs in.
    # `before` so it runs ahead of EmailStr: email-validator refuses .test/.invalid/
    # .localhost with a message that does not name the domain, and this one does.
    _email_receivable = field_validator("email", mode="before")(check_new_account_email)

    @field_validator("password")
    @classmethod
    def _password_not_trivial(cls, v: str) -> str:
        # Cheap floor against the worst passwords; length is the main lever (AL-72).
        if v.strip() != v or len(set(v)) < 4:
            raise ValueError("password is too weak")
        return v


class RefreshIn(BaseModel):
    refresh_token: str
    # The web app says so; a browser refresh token that names no session is refused
    # (GRPH-P167: a sign-in from before sessions existed has no start date).
    client: str | None = None


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class UserOut(ORMModel):
    id: str
    name: str
    handle: str
    email: EmailStr
    avatar: str
    avatar2: str | None = None
    avatar_pattern: str = "none"
    initials: str


class MeOut(UserOut):
    """`GET /auth/me`: the profile plus a summary of the caller's API keys (GRPH-1788)."""
    api_keys: dict = {"count": 0, "projects": []}
    # License acceptance (GRPH-2107): what this account agreed to, when, and what ships now.
    # `license_current: false` sends the web app to the accept screen.
    license_version_accepted: str | None = None
    license_accepted_at: datetime | None = None
    license_version_current: str = ""
    license_current: bool = False
    # Product-update emails opt-in as it stands now (GRPH-2109); changed via PATCH /auth/me.
    product_updates: bool = False


class ProfileIn(BaseModel):
    """`PATCH /auth/me` (GRPH-1788). Every field optional; unknown fields are refused.
    Value rules live in the router so refusals are field-level, not a bare 422."""
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    handle: str | None = None
    initials: str | None = None
    avatar: str | None = None
    avatar2: str | None = None
    avatar_pattern: str | None = None
    # Opt in/out of Ascme Labs product-update emails (GRPH-2109). A change queues
    # `updates_opt_in` / `updates_opt_out` through the registration outbox.
    product_updates: bool | None = None


# ---- Per-user UI preferences (PRD-60 D1 / GRPH-1133) ----
class _Prefs(BaseModel):
    """Base for every level of the preference document.

    `extra="forbid"` is the whole contract, and it has to be inherited at EVERY level rather
    than declared once on the root: a nested model that quietly allowed extras would accept
    `{"nav": {"collapsedd": true}}`, store nothing, and answer 200 — a save that reports
    success and changes nothing. Pydantic reports the offending key in `loc`, so the 422 names
    the field instead of the caller having to diff what they sent against what came back.
    """

    model_config = ConfigDict(extra="forbid")


def _one_of(value: str, allowed: tuple[str, ...], field: str) -> str:
    """Membership against a service-owned vocabulary, naming both the field and the choices.

    A validator rather than a `Literal`, because two of these vocabularies are `items.STATUSES`
    and `prds.STATUSES` — lists that live in the services and grow there. A `Literal` would be
    a hand-copied snapshot of them that stops agreeing the day a status is added.
    """
    if value not in allowed:
        raise ValueError(f"{field} must be one of: {', '.join(allowed)}")
    return value


class NavPrefs(_Prefs):
    collapsed: bool = False


class PlanPrefs(_Prefs):
    condensed: bool = False


class BoardPrefs(_Prefs):
    """`{status: shown|collapsed|hidden}` — the KEYS are validated as well as the values.

    A column named after a status that does not exist is an unknown key wearing a dict's
    clothes: `extra="forbid"` cannot see inside a `dict[str, str]`, so without this a typo'd
    status would be stored, silently match no column on the board, and read back as a
    preference the UI honours by doing nothing.
    """

    columns: dict[str, str] = Field(default_factory=dict)

    @field_validator("columns")
    @classmethod
    def _known_columns(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = sorted(set(value) - set(items_svc.STATUSES))
        if unknown:
            raise ValueError(
                f"columns: not an item status: {', '.join(unknown)} "
                f"(expected one of: {', '.join(items_svc.STATUSES)})"
            )
        for status in sorted(value):
            _one_of(value[status], prefs_svc.COLUMN_STATES, f"columns.{status}")
        return value


class TrackerPrefs(_Prefs):
    layout: str = "board"
    board: BoardPrefs = Field(default_factory=BoardPrefs)

    @field_validator("layout")
    @classmethod
    def _known_layout(cls, v: str) -> str:
        return _one_of(v, prefs_svc.LAYOUTS, "layout")


class SavedView(_Prefs):
    """One saved view. `status` is the page's own vocabulary, so it lives on the subclasses."""

    # Bounded, not enumerated: a view id is minted by the client ("My view N"), so a fixed set
    # here would reject every view the moment the frontend picks a scheme this file lacked.
    id: str = Field(min_length=1, max_length=prefs_svc.MAX_ID_LENGTH)
    label: str = Field(min_length=1, max_length=prefs_svc.MAX_LABEL_LENGTH)
    window: str = "all"
    hide: str = "never"

    @field_validator("window")
    @classmethod
    def _known_window(cls, v: str) -> str:
        return _one_of(v, prefs_svc.WINDOWS, "window")

    @field_validator("hide")
    @classmethod
    def _known_hide(cls, v: str) -> str:
        return _one_of(v, prefs_svc.AUTO_HIDE, "hide")


class TrackerSavedView(SavedView):
    status: str = "all"

    @field_validator("status")
    @classmethod
    def _known_status(cls, v: str) -> str:
        return _one_of(v, prefs_svc.TRACKER_STATUSES, "status")


class PrdSavedView(SavedView):
    status: str = "all"

    @field_validator("status")
    @classmethod
    def _known_status(cls, v: str) -> str:
        return _one_of(v, prefs_svc.PRD_STATUSES, "status")


class _PageViews(_Prefs):
    """`views.{page}.default` — the id of the view the page opens on.

    `None` rather than `""` for "no default chosen": an empty string is a value that names no
    view, and a client that stored one would open on nothing and report it as a preference.
    """

    default: str | None = Field(default=None, min_length=1,
                                max_length=prefs_svc.MAX_ID_LENGTH)


class TrackerViews(_PageViews):
    saved: list[TrackerSavedView] = Field(default_factory=list)


class PrdViews(_PageViews):
    saved: list[PrdSavedView] = Field(default_factory=list)


class ViewsPrefs(_Prefs):
    tracker: TrackerViews = Field(default_factory=TrackerViews)
    prds: PrdViews = Field(default_factory=PrdViews)


class PreferencesIn(_Prefs):
    """The whole document, as sent.

    Every key optional and nothing defaulted on the way out: the router stores
    `model_dump(exclude_unset=True)`, so a key the client did not send stays ABSENT rather than
    arriving as a server-side guess. Defaults belong to the UI, which is the only place that
    knows what they should be next release.
    """

    nav: NavPrefs = Field(default_factory=NavPrefs)
    plan: PlanPrefs = Field(default_factory=PlanPrefs)
    tracker: TrackerPrefs = Field(default_factory=TrackerPrefs)
    views: ViewsPrefs = Field(default_factory=ViewsPrefs)


class PreferencesOut(BaseModel):
    """`{saved, preferences}`.

    `saved` is the flag the localStorage migration reads, and it is the reason the response is
    not just the document: `saved: false` means the server has never held one for this user,
    which is the ONLY case where a client uploads its local values. `saved: true` with `{}`
    means the user saved an empty document on purpose. Rendered the same way by any UI, the two
    would let a second device flatten the first one's layout.
    """

    saved: bool
    preferences: dict


# ---- Organizations (hosted-only, AL-74b) ----
class OrgCreate(BaseModel):
    name: str


class OrgOut(BaseModel):
    id: str
    name: str
    plan: str
    role: str  # the requesting user's role in this org
    handle: str | None = None  # the caller's org-only handle, only where it differs from the account handle
    # GRPH-2726: the org default for opting approved PRDs in to the standing watcher.
    watcher_opt_in_on_approval: bool = True


class OrgProjectAccessOut(BaseModel):
    """One project this member can reach, and at what level."""

    project_id: str
    tag: str = ""
    name: str = ""
    level: str  # write | read


class OrgMemberOut(BaseModel):
    user: UserOut
    role: str
    # Which projects they can reach. Empty means no project access at all — a real and
    # distinct state from "we did not look", which is why it is a list and never null.
    access: list[OrgProjectAccessOut] = []
    # Newest recorded write. NULL is "no write on record", NOT inactivity: reads leave no
    # ledger row, so a member who only browses is indistinguishable from one who left.
    last_write_at: datetime | None = None


# ---- Teams (hosted-only, PRD-21 D5) ----
class TeamCreate(BaseModel):
    name: str
    description: str = ""


class TeamGrantIn(BaseModel):
    access: str  # write | read


class TeamGrantOut(BaseModel):
    project_id: str
    tag: str = ""
    name: str = ""
    access: str
    # Who this grant currently reaches, split by whether it is what provides the access.
    # A `direct` member keeps theirs when the grant is revoked, and saying so is the
    # difference between a revoke that does what an admin expects and one that does less.
    derived_user_ids: list[str] = []
    direct_user_ids: list[str] = []


class TeamOut(BaseModel):
    id: str
    org_id: str
    name: str
    description: str = ""
    members: list[UserOut] = []
    grants: list[TeamGrantOut] = []


class GrantRevokedOut(BaseModel):
    """What survived a revoke. "Revoked" and "everyone lost access" are different facts."""

    affected: int
    kept_access: list[str] = []


class MemberRoleIn(BaseModel):
    role: str  # admin | member — owner is never grantable


class ProjectAccessIn(BaseModel):
    access: str  # write | read | none


class MemberRemovedOut(BaseModel):
    """What a removal actually took away, so the caller can say it rather than report a
    bare success."""

    removed_role: str
    projects_revoked: list[str] = []


class InviteCreate(BaseModel):
    email: EmailStr
    role: str = "member"  # admin | member (owner is never invitable)

    # The invitee will register with this address, so it is a new account email too.
    _email_receivable = field_validator("email", mode="before")(check_new_account_email)


class InviteOut(ORMModel):
    id: str
    kind: str = "org"  # org | platform (AL-91)
    org_id: str | None = None  # NULL for a platform invite — the org doesn't exist yet
    email: EmailStr
    role: str
    plan: str | None = None  # platform invites only: plan preset for the org they found
    status: str
    created_at: datetime
    expires_at: datetime | None = None
    accept_url: str = ""  # convenience: the link emailed to the invitee (copy-able by admins)


class MyInviteOut(BaseModel):
    """A pending invitation addressed to the caller. Accept goes through
    /invites/accept with `token`; decline through /me/invites/{id}/decline."""

    id: str
    token: str
    org_id: str
    org_name: str
    role: str
    invited_by: str
    created_at: datetime
    expires_at: datetime | None = None


class PlatformInviteCreate(BaseModel):
    email: EmailStr
    plan: str | None = None  # optional preset, e.g. seed a design partner onto `team`

    _email_receivable = field_validator("email", mode="before")(check_new_account_email)


# ---- Additional-org requests (hosted-only, AL-92) ----
class OrgRequestCreate(BaseModel):
    reason: str = ""
    company: str = ""


class OrgRequestOut(ORMModel):
    id: str
    user_id: str
    reason: str = ""
    company: str = ""
    status: str  # pending | approved | denied
    consumed: bool = False
    created_at: datetime
    decided_at: datetime | None = None
    decision_note: str = ""


class OrgRequestDecision(BaseModel):
    approve: bool
    note: str = ""


# ---- Operator console (hosted-only, AL-94) ----
# Deliberately METADATA ONLY: no tenant content (items, memory, PRDs, requests, code)
# ever appears here — that boundary is what keeps the Phase 6 isolation guarantee true.
class AdminWhoamiOut(BaseModel):
    is_platform_admin: bool = True
    email: EmailStr
    # Deployment policy the console states rather than guesses. Both are env config —
    # read-only from here, which is why the Licensing screen reports them instead of
    # offering a control that would silently do nothing.
    signup_mode: str = "open"
    invite_expiry_days: int = 14


class AdminOrgMemberOut(BaseModel):
    """Who is seated in a tenant. Identity + role only; an operator can see that a
    membership exists and never act on it — role changes belong to the org's admins."""

    handle: str
    name: str = ""
    role: str
    joined_at: datetime | None = None


class AdminOrgOut(BaseModel):
    id: str
    name: str
    plan: str
    created_at: datetime | None = None
    owner_email: EmailStr | None = None
    owner_name: str = ""
    owner_handle: str = ""
    usage: UsageOut
    limits: PlanLimitsOut
    members: list[AdminOrgMemberOut] = []


class AdminUserOrgOut(BaseModel):
    id: str
    name: str
    role: str


class AdminUserOut(BaseModel):
    id: str
    name: str
    handle: str
    email: EmailStr
    created_at: datetime | None = None
    org_count: int = 0
    orgs: list[AdminUserOrgOut] = []
    # Last *write* — the newest event this account is the actor of. Deliberately not
    # called "last active": reads leave no ledger row, so a user who only browsed is
    # indistinguishable from one who never signed in. NULL means "no write on record",
    # which is a different fact from "inactive" and is rendered as its own state.
    last_write_at: datetime | None = None


class AdminInviteOut(InviteOut):
    """A platform invite as the operator plane sees it — the invite plus its provenance.

    ``redeemed_org_*`` is populated only once the invite has been accepted AND the
    account it seeded owns an org; an accepted invite whose owner has not founded
    anything yet reports empty rather than guessing, so "redeemed" and "redeemed into
    something" stay separable."""

    invited_by_handle: str = ""
    redeemed_org_id: str = ""
    redeemed_org_name: str = ""
    expired: bool = False


class AdminActivityOut(BaseModel):
    """One row of the operator ledger — an action taken FROM this plane.

    Not a tenant activity feed: events inside an org are project-scoped and stay there.
    The console says so on the panel, because an operator reading six rows and inferring
    "the platform was quiet" would be reading an absence as a result."""

    ts: datetime
    action: str
    actor_label: str = ""
    target_type: str = ""
    target_id: str = ""
    meta: dict | None = None


class InvitePreviewOut(BaseModel):
    """Unauthenticated peek at an invite (by token) so the accept page can show who/
    what before the invitee logs in. Reveals only the org name + invited email/role.
    For a platform invite (AL-91) there is no org yet, so ``org_name`` is empty and
    ``kind`` tells the page to render the found-your-own-org flow instead."""
    kind: str = "org"  # org | platform
    org_name: str = ""
    email: EmailStr
    role: str
    invited_by: str


class InviteAcceptIn(BaseModel):
    token: str
    handle: str | None = None  # org-only handle, on a retry after `handle_taken`


class OrgHandleIn(BaseModel):
    handle: str


# ---- Plans & quotas (hosted-only, AL-75) ----
class PlanLimitsOut(BaseModel):
    max_projects: int
    max_seats: int
    max_shards: int
    max_calls_per_month: int


class UsageOut(BaseModel):
    projects: int
    seats: int
    shards: int
    calls_this_month: int


# ---- Projects ----
def _optional_hex(v: str | None, field: str) -> str | None:
    if v is None:
        return None
    return projects_svc.normalize_hex(v, field=field)


def _optional_pattern(v: str | None) -> str | None:
    # None is "omit" on PATCH. An explicit null is still None here; the service
    # refuses it, because `pattern` is not nullable.
    if v is None:
        return None
    return projects_svc.normalize_pattern(v)


class ProjectOut(ORMModel):
    id: str
    name: str
    tag: str  # short key prefix; item/request/PRD keys render from it (PRD-13)
    # The one solid colour for chips, graph nodes, borders and text.
    accent: str
    # Ombre's second colour. Null = solid. Only shapes the tile fill.
    accent2: str | None = None
    # Tile pattern. Only shapes the tile fill. `none` is unpatterned.
    pattern: str = "none"
    visibility: str
    description: str
    # GRPH-3504: `advise` or `enforce`; shown when a project is created.
    review_key_rule: str = "advise"
    # A benchmark run created this project (GRPH-3513).
    is_benchmark: bool = False
    share_global_memory: bool
    auto_extract: bool
    mcp_enabled: bool
    embed_model: str
    # The project's credential override and its model (PRD-25). Exposed because the settings
    # UI lists override RULES — project, provider AND model — and a rule that named only the
    # provider would hide the thing most often overridden: two projects share a key and want
    # different models, which is precisely what `model_override` exists for.
    credential_id: str | None = None
    model_override: str = ""
    # Per-task overrides (GRPH-316). Missing key = inherit the project credential.
    chat_roles: dict = {}
    # Decider credential pointer (PRD-45 S2). Null = no decider for this project.
    decider_credential_id: str | None = None
    # Memory auto-triage (AL-227); write mode replaced `memory_auto_accept` (AL-280).
    memory_write_mode: str = "review"
    memory_auto_reject: bool = True
    memory_llm_judge: bool = False
    memory_candidate_expiry_days: int = 45
    memory_flag_on_code_change: bool = True
    memory_human_review_classes: list[str] = ["principle"]
    # May an agent operate this project's quality gates (AL-282)? Never authority gates.
    agent_adjudication: bool = False
    # Danger mode (GRPH-380): may an agent sign off its own work when nobody else can?
    allow_self_review: bool = False
    # The release branch, set on this box (PRD-P57 S2). Null is unmeasured, never `main`.
    release_ref: str | None = None
    repo_url: str | None = None
    # GRPH-2689: every repository the project owns, `repo_url` first. [] = never set.
    repos: list[str] = []
    publish_to_org: dict = {"specs": True, "item_digests": True, "stack_health": True}
    # GRPH-2406, GRPH-2726: PRDs approved from now on start opted in to the standing watcher.
    # `watcher_opt_in_on_approval` is this project's own override: null inherits the org
    # default (on unless the org turned it off; a project with no org inherits on).
    # `watcher_opt_in_resolved` is what applies and `watcher_opt_in_on_approval_source` where
    # it comes from: `project` (the override) or `org`.
    watcher_opt_in_on_approval: bool | None = None
    watcher_opt_in_resolved: bool = True
    watcher_opt_in_on_approval_source: str = "org"
    # GRPH-1955: null is live. Set, the project is archived and refuses work writes.
    archived_at: datetime | None = None
    archived_reason: str = ""


class ProjectArchiveIn(BaseModel):
    """Archive a project (GRPH-1955). The reason is required: it is what a later reader of
    the project picker's archived list has to go on."""
    reason: str = Field(min_length=1, max_length=500)


class ProjectSummaryOut(BaseModel):
    """One project switcher row (GRPH-1131): what the row draws, counted in SQL.

    `default_branch` is gitops `base_branch` — null is unset, never `main`.
    `last_activity_at` is null when nothing has ever happened, so the switcher can say so
    instead of rendering an epoch as "idle 20000d".
    """
    id: str
    name: str
    tag: str
    accent: str
    item_count: int
    agent_count: int
    live_agents: int
    default_branch: str | None = None
    last_activity_at: datetime | None = None
    archived_at: datetime | None = None
    # A benchmark run created this project (GRPH-3513).
    is_benchmark: bool = False


class ProjectCreate(BaseModel):
    name: str
    # Optional: derived from `name` when omitted. NOT on ProjectUpdate — changing a tag
    # has to go through the retag path so it records tag history (AL-258).
    tag: str | None = None
    # The one solid colour (#rrggbb). Not the tile's second colour.
    accent: str = "#c6f24e"
    # Ombre's second colour. Null = solid. Equal to `accent` is stored as null.
    # Only shapes the tile fill.
    accent2: str | None = None
    # Pattern over the tile fill. Only shapes the tile fill.
    pattern: str = "none"
    description: str = ""
    # Hosted-only (AL-74b): the org to create the project under. Optional when the
    # caller belongs to exactly one org (defaulted server-side); required otherwise.
    # Ignored on self-host, where projects have no org.
    org_id: str | None = None

    @field_validator("accent")
    @classmethod
    def _accent(cls, v: str) -> str:
        return projects_svc.normalize_hex(v, field="accent")

    @field_validator("accent2")
    @classmethod
    def _accent2(cls, v: str | None) -> str | None:
        return _optional_hex(v, "accent2")

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        return projects_svc.normalize_pattern(v)


# ---- Items ----
class ItemCreate(BaseModel):
    title: str
    description: str = ""
    tags: list[str] = []
    touchpoints: list[str] = []
    effort: int = 0
    status: str = "backlog"
    project_id: str = "core"
    prd_id: str | None = None
    prd_section: str = ""
    question: str | None = None
    options: list[str] | None = None
    #: GRPH-3108: what kind of decision the question asks for, and a short name for what it is about.
    question_kind: str | None = None
    subject: str | None = None
    #: `feature` / `fix` / `performance` / `chore` (GRPH-1358). Unset takes the service default — `fix` for a
    #: `bug`-tagged item, otherwise "" (not recorded).
    kind: str | None = None
    #: GRPH-1683. A fix's scope, severity and the PRD item it blocks.
    line_id: str | None = None
    severity: str = ""
    blocks: str | None = None


class WaitAnswerIn(BaseModel):
    option: str | None = None
    text: str | None = None
    # GRPH-3111. `accept_ruling` is the recommendation's id: it answers with that
    # recommendation's own words. `question_version` is the version the page showed, checked on
    # the server on every answer that sends it (GRPH-3660). `says_same` answers "do you say the same?" for a
    # question chosen to be answered first.
    accept_ruling: int | None = None
    question_version: str | None = None
    says_same: bool | None = None


class SnoozeIn(BaseModel):
    until: datetime


class ReservationDiff(BaseModel):
    """The files a pushed three-dot diff changed, and the new-side hunks in each (GRPH-2611).

    The supervisor sends this on a `committed` build outcome. Absent means the diff was
    not read, and the reservation stays whole. `files` empty means the diff was read and
    changed nothing. A hunk is `[start, end]`, inclusive; an end below its start is a
    deletion and counts as a line the code map could not place.
    """

    files: list[str] = []
    hunks: dict[str, list[list[int]]] = {}


class ItemUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: str | None = None
    tags: list[str] | None = None
    effort: int | None = None
    blocker: str | None = None
    github_url: str | None = None
    assignee: str | None = None
    touchpoints: list[str] | None = None
    #: Paths to take OFF the item's touchpoints (GRPH-1388); `touchpoints` only unions.
    touchpoints_remove: list[str] | None = None
    #: The task's area (GRPH-3486): a name from the project's list; "" clears it.
    area: str | None = None
    prd_id: str | None = None
    prd_section: str | None = None
    evidence: list[dict] | None = None  # proof-on-done receipts (AL-53)
    # Human-confirmed fidelity flip after a prototype settles the question (GRPH-235).
    # The service whitelist already accepted `fidelity` — MCP could write it while the
    # web PATCH silently could not, so the loop this item closes had no confirm button.
    fidelity: str | None = None
    kind: str | None = None  # GRPH-1358; validated against items.KINDS in the service
    line_id: str | None = None  # GRPH-1683
    severity: str | None = None
    #: Where this item's work lands (GRPH-832). Accepted HERE and on no agent-facing route:
    #: this patch takes a bearer JWT, so declaring an item `deploy` — or clearing it back to
    #: `repo` — is a signed-in person's act and cannot be done by a credential a child holds.
    reach: str | None = None
    #: Where this item's work landed (GRPH-1031). Empty is not a write: a PATCH that
    #: sends `branch=""` must not clear a pointer a reviewer is holding.
    branch: str | None = None


class OwnerCloseIn(BaseModel):
    """Body for POST /api/items/{id}/owner-close (GRPH-1030)."""
    commit: str
    pr_url: str | None = None
    #: `merged` (default) or `verified`; checked in the service so a bad value is a 422.
    kind: str | None = None
    #: Required for `verified`: one line, at most 200 characters, naming where it was checked.
    note: str | None = None
    #: `verified` only: a link to the walk log or artifact. Never a PR url.
    url: str | None = None


class ResolveIn(BaseModel):
    """Body for POST /api/items/{id}/resolve (GRPH-1671)."""
    kind: str
    of: str
    reason: str = ""


class ReorderIn(BaseModel):
    ordered_ids: list[str]


class ItemOut(ORMModel):
    id: str = _key("key")
    project_id: str
    title: str
    description: str
    status: str
    tags: list[str]
    touchpoints: list[str] = []
    #: Suggested from the touchpoints, or chosen (GRPH-3486); null = none.
    area: str | None = None
    effort: int
    sort_order: int
    blocker: str
    date: str
    reporter: dict
    pr: dict | None
    github_url: str = ""
    evidence: list[dict] = []
    assignee: str = ""
    claimed_by: str | None = None
    #: Who signed it off (GRPH-2312); null until an independent `sign_off`, and cleared again
    #: by a bounce. The board routes `done` on an item without one through owner-close, since
    #: a PATCH would 409 on `review.sign_off_before_done` — a CI attestation is not a review.
    reviewed_by: str | None = None
    # Why a reviewer sent it back (GRPH-378). A human opening a bounced item asks the same
    # question its author does, and the board had no answer either.
    bounce_reason: str = ""
    prd_id: str | None = _key("prd_key", default=None)
    prd_section: str = ""
    #: `repo` or `deploy` (GRPH-832). Always present on the web read, unlike the agent-facing
    #: renderer that omits the default — a board is where a person sets this, so the control
    #: needs a value to bind to whether or not it has been touched.
    reach: str = "repo"
    fidelity: str = "low"
    #: `feature` / `fix` / `performance` / `chore`, or "" = not recorded (GRPH-1358). Read per item by the
    #: release script; an empty value means nobody said, not "not a feature".
    kind: str = ""
    created_at: datetime
    updated_at: datetime
    #: When it last reached `done` (GRPH-1134); null while it is not done. The board's
    #: done-window and auto-hide read this, not `updated_at`, which any edit bumps.
    done_at: datetime | None = None
    #: A decision wait's public read (GRPH-1137, GRPH-3347, GRPH-3351): question, asker, this
    #: version's ruling and arbiter identity, and live arbiter status. Null on every other item.
    #: Reads `Item.decision_public` so GET /api/items carries the same facts as Triage.
    decision: dict | None = Field(
        default=None, validation_alias=AliasChoices("decision_public", "decision"))
    #: Hidden from triage until this time (GRPH-1137).
    snoozed_until: datetime | None = None
    #: `checking` | `response_needed` | null (GRPH-P75 D1), from `waits.question_state` via the
    #: `Item.question_state` property, so the web never computes it a second time.
    question_state: str | None = None
    #: Closed as a duplicate or superseded (GRPH-1671): `{kind, of, reason, by, at}`; null on
    #: every item that was not. A resolved item is done but delivered nothing.
    resolution: dict | None = None
    #: Set only when the item was filed through a project link (GRPH-2577): the linking
    #: project, the filing agent (null when the call had none), the key, and the waiting
    #: item (null when none was named). Omitted when null so a list row stays the pinned set.
    filed_from: dict | None = None
    #: Cherry-pick onto `stable` (GRPH-2622), from `Item.backport_public`. Omitted
    #: when null so a list row that is not a backport stays the pinned set, and a
    #: missing field cannot be read as on stable.
    backport: dict | None = _key("backport_public", default=None)
    #: Who holds it, `{agent, vendor, model}` (GRPH-2942, from `Item.holder`), so a row can
    #: draw the holder's Agent Face. Omitted when nobody holds it, so an unclaimed list row
    #: stays the pinned set; a vendor or model never declared reads `undeclared`.
    holder: dict | None = None

    #: The fields a reply leaves out when they are null. One list for every serializer of
    #: an item (GRPH-3026): `ItemWritten` replaces `_omit_absent_filing` with its own, and a
    #: copy of the omissions there missed `holder`, so a write answered `"holder": null`
    #: where every read omitted the key.
    _OMITTED_WHEN_NULL: ClassVar[tuple[str, ...]] = ("filed_from", "holder", "backport")

    @classmethod
    def _omit_null(cls, data: dict) -> dict:
        for name in cls._OMITTED_WHEN_NULL:
            if data.get(name) is None:
                data.pop(name, None)
        return data

    @model_serializer(mode="wrap")
    def _omit_absent_filing(self, handler):
        return self._omit_null(handler(self))

    @field_validator("decision", mode="before")
    @classmethod
    def _decision_public(cls, v):
        # Strips the server-side `notify` bookkeeping from what the web reads. The kind and
        # subject read as `waits.decision_dict` gives them: no kind is `other` (GRPH-3108).
        if not v:
            return None
        from app.services import waits as waits_svc

        out = {k: v[k] for k in ("question", "options", "subject", "answer") if v.get(k) is not None}
        out["question_kind"] = v.get("question_kind") or "other"
        # GRPH-3345: the issue and the asking agent's recommendation, only when present.
        if v.get("issue"):
            out["issue"] = v["issue"]
        if isinstance(v.get("asker_recommendation"), dict):
            out["asker_recommendation"] = dict(v["asker_recommendation"])
        # GRPH-3347: the asker's identity and what it ran on, the same read the agent surface
        # gives, so a person and an agent never see two different answers about who asked.
        out.update(waits_svc.asker_read(v))
        # GRPH-3347 bounce: a visible recommendation's model and harness ride the item read,
        # the same `current_for_person` payload Triage already shows. Hidden answer-first
        # rows stay stubs because that function already hides them.
        # GRPH-3351: live arbiter status is present only while a child is working.
        for key in ("question_version", "rulings", "arbiter_tries", "arbiter_left_to_person"):
            if key in v:
                out[key] = v[key]
        if v.get("arbiter_working"):
            out["arbiter_working"] = v["arbiter_working"]
        return out

    @field_validator("touchpoints", "evidence", mode="before")
    @classmethod
    def _tp_default(cls, v):
        return v or []


class ItemWritten(ItemOut):
    """What create/update return: the item, plus `touchpoint_warnings` (GRPH-1393) — touchpoints
    matching nothing in the code graph, each with the closest existing path. A subclass so the
    read and list shapes stay exactly as they were."""

    touchpoint_warnings: list[dict] = []
    #: GRPH-1798. True only on the create that stored the project's maintenance line because
    #: the caller sent neither `prd_id` nor `line_id`. Omitted when false, so an update and
    #: a create that named its scope keep the previous shape.
    line_defaulted: bool = False

    @model_serializer(mode="wrap")
    def _omit_line_defaulted_when_false(self, handler):
        data = handler(self)
        if not data.get("line_defaulted"):
            data.pop("line_defaulted", None)
        # The parent serializer does not run for this subclass. Same omissions, from the
        # same list, so a write reply and a read of one item differ in no null field.
        return self._omit_null(data)


#: What the project list leaves out by default (GRPH-1228): the per-item fields that are large
#: and that no list view draws. A pinned set — `test_items_list.py` fails if one comes back.
ITEM_HEAVY_FIELDS = frozenset({"description", "evidence", "bounce_reason"})


def item_list_row(item) -> dict:
    """A lean list row: every `ItemOut` field but the heavy ones, plus `has_attestation` so the
    board can still tell whether `done` would 409 without reading the evidence array."""
    row = ItemOut.model_validate(item).model_dump(
        mode="json", by_alias=True, exclude=ITEM_HEAVY_FIELDS
    )
    row["has_attestation"] = any(
        isinstance(e, dict) and e.get("kind") == "attestation" and e.get("adapter") and e.get("commit")
        for e in (item.evidence or [])
    )
    return row


# ---- Memory ----
class ShardCreate(BaseModel):
    text: str
    scope: str = "global"
    item_id: str | None = None
    project_id: str | None = "core"


class ShardOut(ORMModel):
    id: str
    text: str
    scope: str
    source: str
    status: str
    origin: str
    item_id: str | None = _key("item_key", default=None)
    project_id: str | None
    fresh: bool
    # Auto-triage provenance (AL-227): "" = human-only; else the signal that acted
    # ("similarity" | "llm") plus the confidence it acted on.
    scoring_source: str = ""
    auto_confidence: float | None = None
    # pitfall | convention | principle; "" = unclassified.
    shard_class: str = ""
    created_at: datetime


class MemorySearchIn(BaseModel):
    query: str
    top_k: int = 5
    project_id: str | None = None


class ShardHit(BaseModel):
    shard: ShardOut
    score: float


class ScoredCandidate(BaseModel):
    """Advisory review suggestion for a candidate shard (AL-151).

    `judged` / `grounded` / `ready` are the GRPH-79 LLM layer. Similarity still
    always runs. When the judge was not asked or could not decide, `judged` is
    false and `ungraded_reason` names why — never a fabricated 0.
    """
    shard: ShardOut
    suggestion: str  # accept | reject | review
    confidence: float
    reasons: list[str]
    duplicate_of: str | None = None
    judged: bool = False
    grounded: bool | None = None
    ready: bool | None = None
    conflicts: list[str] = []
    judge_reason: str = ""
    ungraded_reason: str = ""
    judge_source: str = ""


class JudgeVerdictOut(BaseModel):
    keep: bool
    quality: float
    reason: str = ""


class CandidateJudgeOut(BaseModel):
    """On-demand LLM judge for a review-queue candidate (GRPH-650).

    `verdict` XOR `cause`: a missing quality number is not 0. `cause_detail` is
    the sentence for the cause; empty when a verdict is present.
    """
    shard_id: str
    verdict: JudgeVerdictOut | None = None
    cause: str | None = None
    cause_detail: str = ""


class EffectivenessListOut(BaseModel):
    score: float | None
    trend: str
    drop_reasons: list[str]


class EligibilityOut(BaseModel):
    state: str
    independence: int | None
    distinct_projects: int | None
    distinct_users: int | None
    cluster_scan: str
    reason: str


class LessonListRow(BaseModel):
    id: str
    text: str
    scope: str
    source: str
    status: str
    origin: str
    item_id: str | None = None
    project_id: str | None
    fresh: bool
    scoring_source: str = ""
    auto_confidence: float | None = None
    created_at: datetime
    reach: str
    lesson_class: str
    suggested_class: str | None = None
    age_state: str
    caught_state: str
    effectiveness: EffectivenessListOut
    eligibility: EligibilityOut
    transferability: str


class LessonListOut(BaseModel):
    enums: dict
    results: list[LessonListRow]
    total: int
    limit: int
    offset: int
    has_more: bool


class EffectivenessDetailOut(EffectivenessListOut):
    history: list[dict]


class OutcomeOut(BaseModel):
    id: int
    shard_id: str
    kind: str
    source: str
    related_item_id: str | None = None
    related_shard_id: str | None = None
    detail: str = ""
    created_at: datetime


class LessonDetail(LessonListRow):
    effectiveness: EffectivenessDetailOut  # type: ignore[assignment]
    origin_path: str
    cluster: list[ShardOut]
    unread_cluster_tags: list[str]
    outcomes: list[OutcomeOut]
    events: list[dict]
    originating_item: dict | None = None


class LessonOutcomeIn(BaseModel):
    kind: str
    detail: str = Field(min_length=1)


class PromoteOrgIn(BaseModel):
    override_reason: str | None = None


# ---- Requests ----
class RequestCreate(BaseModel):
    type: str
    title: str
    # The model and the service have always carried a detail; only this schema did not,
    # so an authenticated caller submitting one had it silently dropped.
    detail: str = ""
    by: str = ""
    project_id: str = "core"


class RequestLinkIn(BaseModel):
    item_id: str | None = None


class RequestAcceptIn(BaseModel):
    status: str = "backlog"  # backlog | next
    prd_id: str | None = None


class RequestMergeIn(BaseModel):
    target_id: str


class RequestDeclineIn(BaseModel):
    reason: str = ""


class RequestSnoozeIn(BaseModel):
    until: datetime


class RequestUndoIn(BaseModel):
    action_id: str


class RequestVoteIn(BaseModel):
    delta: int = 1


class DuplicateHintOut(BaseModel):
    """A request or item that looks like this one. Advisory — never auto-merged."""

    kind: str  # request | item
    id: str
    title: str
    score: float


class TriageRequestOut(BaseModel):
    """A queued request plus the one thing a triager needs that the row itself cannot
    say: whether it has already been reported."""

    request: RequestOut
    # Best duplicate above threshold, or null. Null means "compared, nothing matched" —
    # the comparison always runs, so it is never "we did not look".
    duplicate: DuplicateHintOut | None = None


class RequestAcceptOut(BaseModel):
    """Both halves of a triage decision, so the client never has to guess whether the
    link landed."""

    request: RequestOut
    item: ItemOut
    action_id: str | None = None  # pass to /undo


class RequestOut(ORMModel):
    id: str = _key("key")
    project_id: str
    type: str
    title: str
    detail: str = ""
    by: str
    votes: int
    status: str
    linked_to: str | None = _key("linked_to_key", default=None)
    ago: str
    source_url: str = ""
    meta: dict = {}
    attachment_ids: list[str] = []
    created_at: datetime
    published_at: datetime | None = None
    snoozed_until: datetime | None = None
    merged_into: str | None = None  # rendered key of the merge target (filled by the router)
    action_id: str | None = None  # the triage action just taken, for undo
    notified: bool | None = None  # decline only: True when a message was sent to the submitter

    # Rows created before these columns existed can hold NULL; coerce to the default.
    @field_validator("meta", mode="before")
    @classmethod
    def _meta_default(cls, v):
        return v or {}

    @field_validator("attachment_ids", mode="before")
    @classmethod
    def _atts_default(cls, v):
        return v or []


# ---- API keys ----
# The full scope vocabulary. `write` gates mutating MCP tools (mcp_server), `sync` gates
# code-graph ingest (authz.key_sync_ids); `read` is implicit but accepted so a key can be
# minted read-only. Validated rather than free-text because an unrecognised scope silently
# produces a DEAD key — "Sync" or "syncs" would never match the `"sync" in key.scopes` check
# and the failure only surfaces later as a 403 at push time.
#
# `gate` (GRPH-541) may write an `attestation` receipt — the proof the completion gate reads
# (authz.key_gate_ids). Deliberately NOT implied by `write`: an agent that could mint its own
# attestation could certify its own work, which is the entire thing the scope exists to stop.
# This validator earned its keep here — the first draft of the feature minted keys with a
# scope this tuple did not list, and the 422 is what said so.
API_KEY_SCOPES = ("read", "write", "sync", "gate")


class ApiKeyCreate(BaseModel):
    name: str = "agent key"
    scopes: list[str] = ["read", "write"]
    # Project the key's agent writes to by default. None = global key.
    project_id: str | None = None
    # Optional lifetime; None = non-expiring (AL-72).
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # Optional tool tiers (GRPH-571). Empty = the core manifest, which is the default and
    # not a degraded state. Never widens what the key may CALL — only what it is told about.
    tool_tiers: list[str] = []
    # Which surface is minting (GRPH-1310). Optional; NULL = unknown.
    origin: Literal["web", "gban_setup", "gban_swamp_setup", "fleet", "quickstart"] | None = None
    # Limit the key to one PRD (GRPH-1973): its id or key, in the caller's project. The key
    # is pinned to that PRD's project and may claim only that PRD's items. None = unlimited.
    prd_id: str | None = None
    # Who owns a web-minted key (GRPH-2720). `person` = the caller; `org` = the project's
    # org, and only an org admin may mint one. Session-owned mints ignore this: origin
    # decides (`gban_setup`, `gban_swamp_setup`, `fleet`).
    owner: Literal["person", "org"] = "person"

    @field_validator("tool_tiers")
    @classmethod
    def _known_tiers(cls, v: list[str]) -> list[str]:
        # Validated for the same reason `scopes` is, one field up: an unrecognised tier
        # would mint fine and never widen anything, and the failure surfaces much later as
        # a tool the agent cannot see and cannot explain.
        bad = tool_tiers_svc.unknown(v)
        if bad:
            raise ValueError(
                f"unknown tier(s) {bad}; allowed: {list(tool_tiers_svc.TIERS)}"
            )
        return v

    @field_validator("scopes")
    @classmethod
    def _known_scopes(cls, v: list[str]) -> list[str]:
        unknown = [s for s in v if s not in API_KEY_SCOPES]
        if unknown:
            raise ValueError(
                f"unknown scope(s) {unknown}; allowed: {list(API_KEY_SCOPES)}"
            )
        return v


class ApiKeyOut(ORMModel):
    id: str
    name: str
    prefix: str
    scopes: list[str]
    # Surfaced so the UI can show what a key was minted with. `None` means core-only.
    tool_tiers: list[str] | None = None
    # How many tools this key's `tools/list` advertises. Filled by the router from the same
    # manifest the MCP endpoint ships (`mcp_server.manifest_tool_count`), so the registry and
    # `get_context` cannot disagree. `None` is "does not call MCP tools" (a sync credential),
    # never zero — zero would read as a broken key.
    tool_count: int | None = None
    project_id: str | None = None
    last_used: datetime | None
    created_at: datetime
    expires_at: datetime | None = None
    revoked: bool = False
    # Set when Fleet minted this for a wave. Null is a hand-minted key, never swept.
    # Without this on the list, a wave key and an ordinary API key look the same, and
    # End wave sweeping one of them is invisible until it happens.
    fleet_wave: str | None = None
    origin: str | None = None
    # Set on a key bound to one review seat and one item (GRPH-3087). The key list
    # groups these together so they do not hide a person's own keys (GRPH-3503).
    review_seat_id: str | None = None
    # The PRD this key is limited to (GRPH-1973). Null = unlimited.
    prd_id: str | None = None
    session_id: str | None = None
    owner_kind: str | None = None
    owner_id: str | None = None
    revoked_act: str | None = None
    revoked_at: datetime | None = None
    revoked_by_user_id: str | None = None
    successor_id: str | None = None
    # Adoption (GRPH-2722). `unowned` = minted before owners: listed under "No owner" and
    # adopted in place by the next gban/gbfleet run on the machine holding it.
    # `adoption_error` set on a live unowned key = "adoption failing", with the last error.
    unowned: bool = False
    adopts_key_id: str | None = None
    adoption_error: str | None = None
    adoption_failed_at: datetime | None = None


class ApiKeyAdoptIn(BaseModel):
    """The unowned key to adopt, in plaintext: possession is the proof (GRPH-2722)."""
    key: str = Field(min_length=1, max_length=200)


class ApiKeyAdoptOut(BaseModel):
    #: `owned` — the key already has an owner; nothing was minted. `minted` — a successor
    #: owned by the caller's session; `plaintext` is returned once.
    state: Literal["owned", "minted"]
    id: str
    adopts_key_id: str | None = None
    plaintext: str | None = None


class ApiKeyAdoptFailedIn(BaseModel):
    key: str = Field(min_length=1, max_length=200)
    error: str = Field(min_length=1, max_length=2000)


class ApiKeyAdoptConfirmOut(BaseModel):
    #: The successor (the caller's key) and the key it adopted, now superseded. `adopted` is
    #: null when the caller's key adopts nothing.
    id: str
    adopted: str | None = None


class ApiKeyRotate(BaseModel):
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyCreated(ApiKeyOut):
    plaintext: str


# ---- Platform + integrations (Phase 5) ----
class PlatformConfigOut(ORMModel):
    project_id: str
    llm_mode: str
    local_base_url: str
    local_model: str
    cloud_provider: str
    cloud_model: str
    github_connected: bool
    github_account: str
    github_repo: str
    github_scope: str
    gdrive_connected: bool
    gdrive_account: str
    gdrive_folder: str
    rate_limit_per_min: int = 20
    turnstile_sitekey: str = ""
    turnstile_secret_set: bool = False  # never expose the secret itself
    active_chat_provider: str = ""
    provider_config: dict = {}  # redacted per-provider config (api keys → key_set bool)
    public_share_enabled: bool = False
    # PRD-43 D4: per-surface flags replacing the single public_share_enabled switch.
    intake_enabled: bool = False
    public_form_enabled: bool = False
    public_roadmap_enabled: bool = False
    public_issues_enabled: bool = False
    public_requests_enabled: bool = False
    capture_identity: bool = False
    share_token: str | None = None  # the share-link token (shown to authed members only)
    ingest_token_prefix: str = ""  # PRD-43 D1: prefixed gbfb_… shown to members; the full token is mint-only
    sync_graph: bool = True  # AL-137 D8: whether this project's code graph pushes to the cloud

    @computed_field
    @property
    def effective_chat_provider(self) -> str:
        """Provider that will actually serve chat for THIS project, resolved from its own
        config (the legacy `active_chat_provider` / `llm_mode` fields). 'stub' means no real AI is in effect, which
        the UI surfaces as a no-model banner. Per-project — one project's provider is never
        conflated with another's."""
        if self.active_chat_provider:
            return self.active_chat_provider
        if self.llm_mode == "local":
            return "ollama"
        if self.llm_mode == "cloud":
            return "anthropic"
        return "stub"


class PlatformUpdate(BaseModel):
    llm_mode: str | None = None
    local_base_url: str | None = None
    local_model: str | None = None
    cloud_provider: str | None = None
    cloud_model: str | None = None
    rate_limit_per_min: int | None = None
    turnstile_sitekey: str | None = None
    turnstile_secret: str | None = None
    active_chat_provider: str | None = None
    providers: dict | None = None
    public_share_enabled: bool | None = None
    sync_graph: bool | None = None  # AL-137 D8: opt out of pushing this project's code graph


class SyncLinkIn(BaseModel):
    """Link this instance to a cloud tenant (AL-141). `api_key` is the `sync`-scoped org key;
    blank on a re-link keeps the stored one (write-only round-trip, like BYOK provider keys)."""
    cloud_url: str
    api_key: str = ""
    org: str = ""


class SyncProjectState(BaseModel):
    project_id: str
    name: str
    writable: bool
    sync_graph: bool
    total_nodes: int
    synced_nodes: int
    pending: int
    last_synced_at: datetime | None = None
    status: str  # live | stale | paused | unsynced | empty
    # GRPH-1517: the project's mapping to a cloud project. Unmapped is local only.
    mapped: bool = False
    cloud_project_id: str | None = None
    cloud_project_tag: str | None = None  # GRPH-1562: "" = not read yet (☁ ?)
    last_push_at: datetime | None = None
    last_push_result: str | None = None  # ok | refused | unknown; None = never pushed
    last_push_reason: str | None = None
    # GRPH-2803: set when the console's rate limit has refused pushes 5 times in a row.
    held_by: str | None = None  # rate_limit
    rate_limit: dict | None = None  # {count, retry_after}
    #: GRPH-3438: may this box share host names and recommendations for this project.
    #: Read-only here; only a box admin changes it (``PUT /api/sync/projects/{id}``).
    share_details: bool = False
    #: GRPH-3448: what is sent (`full` only when this server and the console both chose
    #: full sync). Null when the project has no mapping. The Settings row a non-admin
    #: reads from this payload, because GET /api/sync/projects is admin-only.
    effective_sync: str | None = None
    #: Sharing is off here but the console last stored `on`: it has not confirmed deleting.
    share_details_unconfirmed: bool = False


class ProjectSyncIn(BaseModel):
    """PUT /api/sync/projects/{id} (GRPH-1739). Omitted fields are left alone.
    ``create_in_org`` registers the local tag when the project has no cloud id."""
    sync_level: str | None = None  # sync | digests | local
    cloud_permission: str | None = None  # read_only | comments | proposals
    create_in_org: bool = False
    purge: bool = True
    #: Point this one project at an existing cloud project (sync or digests). It touches
    #: no other project's mapping, unlike ``PUT /api/sync/projects``.
    cloud_project_id: str | None = None
    cloud_project_tag: str = ""
    #: Share host names, recommendations and arbiter status with the console (GRPH-3438).
    share_details: bool | None = None


class SyncBudgetIn(BaseModel):
    """PUT /api/sync/budget. Both limits, in the same units the flusher counts."""
    bytes_per_min: int
    requests_per_min: int


class SyncPendingSignIn(BaseModel):
    """A device-code sign-in in flight, as the link wizard resumes it (GRPH-1575)."""
    console_url: str
    user_code: str = ""
    verification_url: str = ""
    expires_at: str | None = None
    interval: int | None = None


class SyncStatusOut(BaseModel):
    """Everything the Sync/Link settings page renders — link state (never the key itself) plus
    per-project sync state derived from local truth."""
    linked: bool
    source: str  # "web" (DB link) | "env" (baked-in) | "" (unlinked)
    cloud_url: str
    org: str
    credential_set: bool
    linked_at: datetime | None = None
    telemetry_share: bool = False
    last_contribution_at: datetime | None = None
    last_contribution_rows: int | None = None
    last_floors: dict | None = None
    last_redacted_models: int | None = None
    last_snapshot_at: str | None = None
    #: GRPH-2304: the savings rollup rows the last contribution carried, as sent.
    last_savings_rows: list[dict] | None = None
    # GRPH-1517: the deployment link. Never the token, never the legacy key.
    linked_email: str = ""
    signed_in: bool = False
    sign_in_pending: bool = False
    legacy: bool = False  # a migrated key link not yet signed in (L6)
    state: str | None = None  # ok | refused | unknown; None when no credential is held
    projects: list[SyncProjectState] = []
    # GRPH-1537: is the viewer a box admin (same check as link/start), and the console URL
    # baked in by SYNC_CLOUD_URL ("" when unset). Never a key or token.
    can_link: bool = False
    console_url_env: str = ""
    # GRPH-1575: the sign-in in flight, shown only to a box admin — the code a person types,
    # never the device code. None when nothing is in flight (or the viewer cannot link).
    pending_sign_in: "SyncPendingSignIn | None" = None
    # GRPH-2537: undismissed PRD renames for the projects this person can read.
    # Empty is "none open", which is a different fact from a client that predates the field.
    renumbers: list[dict] = []


class SyncOrgIdentity(BaseModel):
    name: str
    host: str | None = None  # `<slug>.graphban.dev` label; None when the org has not claimed one
    plan: str | None = None


class SyncOrgCounts(BaseModel):
    members: int
    teams: int
    policy_rules: int  # org-level gitops fields the org has set (what Rules shows as org-sourced)
    deployments: int


class SyncOrgDeployment(BaseModel):
    name: str
    projects: int | None = None  # None while the cloud is unreachable — not zero
    here: bool = False
    last_sync_at: datetime | None = None


class SyncOrgOverviewOut(BaseModel):
    """The Organization window (GRPH-1223). Unlinked is `linked: false` and nothing else.

    Unreachable keeps the last known identity and role but `counts` is null and every other
    deployment's numbers are null — never the last numbers presented as current. The one
    exception is THIS deployment's `last_sync_at`, which is local truth."""
    linked: bool
    reachable: bool | None = None
    unreachable_since: datetime | None = None
    fetched_at: datetime | None = None
    org: SyncOrgIdentity | None = None
    role: str | None = None  # the linking credential's owner's org role (owner | admin | member)
    counts: SyncOrgCounts | None = None
    deployments: list[SyncOrgDeployment] | None = None
    can_unlink: bool | None = None  # the VIEWER is a box admin (GRPH-1225) — `role` is not theirs


class GitopsField(BaseModel):
    value: str | bool | None = None
    source: str


class GitopsFields(BaseModel):
    base_branch: GitopsField
    no_push_to_base: GitopsField
    branch_name_pattern: GitopsField
    pr_title_pattern: GitopsField
    reviewer_bar: GitopsField


class GitopsControl(BaseModel):
    state: str
    writable: bool = False
    message: str = ""


class GitopsWas(BaseModel):
    base_branch: str | None = None
    no_push_to_base: bool | None = None
    branch_name_pattern: str | None = None
    pr_title_pattern: str | None = None
    reviewer_bar: str | None = None


class GitopsProjectRef(BaseModel):
    id: str
    name: str
    tag: str


class GitopsPlanRef(BaseModel):
    """The tracker parent filed when a named model was saved. Not on get_context."""
    id: str
    title: str


class GitopsView(BaseModel):
    project_id: str | None = None
    org_id: str | None = None
    fields: GitopsFields
    control: GitopsControl
    was: GitopsWas | None = None
    version_from: GitopsField
    release_defined_in: GitopsField = Field(
        default_factory=lambda: GitopsField(value=None, source="unmeasured")
    )
    merge_method: GitopsField = Field(
        default_factory=lambda: GitopsField(value=None, source="unmeasured")
    )
    model: GitopsField
    plan: GitopsPlanRef | None = None
    projects: list[GitopsProjectRef] = Field(default_factory=list)


class GitopsPatch(BaseModel):
    """Omit a key = no change. JSON null = clear to unmeasured/inherit."""
    base_branch: str | None = None
    no_push_to_base: bool | None = None
    branch_name_pattern: str | None = None
    pr_title_pattern: str | None = None
    reviewer_bar: str | None = None
    version_from: str | None = None
    release_defined_in: str | None = None
    merge_method: str | None = None
    model: str | None = None


class GdriveConnectIn(BaseModel):
    account: str
    folder: str


class GithubIssueIn(BaseModel):
    title: str
    body: str = ""
    type: str = "feature"  # feature | bug | enhancement | feedback


class ProjectRetagIn(BaseModel):
    """Changing a tag is its own operation, not a PATCH field — it has to record tag
    history so keys rendered under the old tag keep resolving (PRD-13)."""

    tag: str


class ProjectUpdate(BaseModel):
    name: str | None = None
    # The one solid colour (#rrggbb). Not the tile's second colour.
    accent: str | None = None
    # Null clears the ombre. Equal to the stored accent is stored as null.
    # Only shapes the tile fill.
    accent2: str | None = None
    # Only shapes the tile fill. Null is refused: the column is not nullable.
    pattern: str | None = None
    visibility: str | None = None
    description: str | None = None
    share_global_memory: bool | None = None
    auto_extract: bool | None = None
    mcp_enabled: bool | None = None
    embed_model: str | None = None
    memory_write_mode: str | None = None
    #: Optional here; recorded in the `memory.write_mode` rule history (GRPH-1497).
    memory_write_mode_reason: str | None = None
    memory_auto_reject: bool | None = None
    memory_llm_judge: bool | None = None
    memory_candidate_expiry_days: int | None = None
    memory_flag_on_code_change: bool | None = None
    memory_human_review_classes: list[str] | None = None
    agent_adjudication: bool | None = None
    allow_self_review: bool | None = None
    # Unlike the fields above, an explicit null here CLEARS (back to unmeasured); omit the
    # key for no change. Validated in services/projects.normalize_release_ref.
    release_ref: str | None = None
    # Null or blank clears; stored normalized (services/projects.normalize_repo_url).
    repo_url: str | None = None
    # GRPH-2689: the whole list, replacing the old one; each entry normalized, duplicates
    # dropped, order kept (the first becomes `repo_url`). [] clears. Omit for no change.
    repos: list[str] | None = None

    @field_validator("accent")
    @classmethod
    def _accent(cls, v: str | None) -> str | None:
        return _optional_hex(v, "accent")

    @field_validator("accent2")
    @classmethod
    def _accent2(cls, v: str | None) -> str | None:
        return _optional_hex(v, "accent2")

    @field_validator("pattern")
    @classmethod
    def _pattern(cls, v: str | None) -> str | None:
        return _optional_pattern(v)

    @field_validator("memory_write_mode")
    @classmethod
    def _valid_write_mode(cls, v: str | None) -> str | None:
        # Rejected at the boundary rather than coerced, so a typo is a 422 naming the
        # allowed values instead of a project silently reverting to `review`.
        if v is not None and v not in ("review", "auto", "trusted"):
            raise ValueError("memory_write_mode must be one of: review, auto, trusted")
        return v

    @field_validator("memory_human_review_classes")
    @classmethod
    def _valid_review_classes(cls, v: list[str] | None) -> list[str] | None:
        # Refused, not dropped: a typo'd class would silently leave that class auto-publishing.
        if v is None:
            return v
        allowed = ("pitfall", "convention", "principle")  # services.memory.SHARD_CLASSES
        bad = [c for c in v if c not in allowed]
        if bad:
            raise ValueError(f"memory_human_review_classes must be from: {', '.join(allowed)}")
        return list(dict.fromkeys(v))

    @field_validator("memory_candidate_expiry_days")
    @classmethod
    def _valid_expiry_days(cls, v: int | None) -> int | None:
        # Refused, not clamped: 0 would expire every candidate the moment it is written.
        if v is not None and v < 1:
            raise ValueError("memory_candidate_expiry_days must be at least 1")
        return v


class MemberOut(BaseModel):
    user: UserOut
    role: str
    access: str


# ---- PRDs (Phase 3) ----
class PrdVersionOut(ORMModel):
    id: int
    version: str
    date: str
    note: str
    body: str
    # AL-239: which of these is the agreed spec, and what was deferred when it was agreed.
    is_baseline: bool = False
    grill_outcomes: dict | None = None
    supersedes_id: int | None = None
    rebaseline_reason_type: str = ""
    rebaseline_reason: str = ""
    requested_by: str = ""
    created_at: datetime


class PrdOut(ORMModel):
    id: str = _key("key")
    project_id: str
    title: str
    status: str
    version: str
    body: str
    linked: list[str] = _key("linked_keys", default_factory=list)
    updated: str
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None = None
    watcher_opt_in: bool = False
    watcher_merge: bool = False
    # GRPH-2406, GRPH-2726: who set the opt-in last — null, `person`, `project_setting` or
    # `org_setting`.
    watcher_opt_in_source: str | None = None
    #: Set only when the PRD was filed through a project link (GRPH-2914): the filing
    #: project, agent (null when the call had none) and key. Omitted when null, as on an item.
    filed_from: dict | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_filing(self, handler):
        data = handler(self)
        if data.get("filed_from") is None:
            data.pop("filed_from", None)
        return data


class CitedByEntry(BaseModel):
    source_kind: str
    source_id: str
    title: str = ""
    token: str


class BrokenCitation(BaseModel):
    source_kind: str
    source_id: str
    token: str


class PrdDetailOut(PrdOut):
    """`GET` and `PATCH /prds/{id}` (GRPH-3008). `cited_by` is null with `cited_by_state:
    "not_built"` while the citation table is not built; `[]` means nothing cites it.
    `broken_citations` is on a save's reply only: citations of other sources into a heading
    the save removed or renamed (null while the table is not built). Omitted on a read."""

    cited_by: list[CitedByEntry] | None = None
    cited_by_state: str | None = None
    broken_citations: list[BrokenCitation] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_filing(self, handler):
        data = handler(self)
        if data.get("filed_from") is None:
            data.pop("filed_from", None)
        if "broken_citations" not in self.model_fields_set:
            data.pop("broken_citations", None)
        if self.cited_by_state is None:
            data.pop("cited_by", None)
            data.pop("cited_by_state", None)
        return data


class WatcherOptInIn(BaseModel):
    opt_in: bool
    merge: bool | None = None


class PrdSummary(ORMModel):
    id: str = _key("key")
    title: str
    status: str
    version: str
    linked: list[str] = _key("linked_keys", default_factory=list)
    updated_at: datetime
    closed_at: datetime | None = None
    request_count: int = 0
    request_votes: int = 0
    request_types: dict[str, int] = {}


class PrdRequestLinkIn(BaseModel):
    request_id: str


class PrdCreate(BaseModel):
    title: str
    template: str = "standard"
    project_id: str = "core"
    body: str | None = None  # raw markdown when importing a .md file


class PrdUpdate(BaseModel):
    title: str | None = None
    status: str | None = None
    body: str | None = None


class PrdVersionIn(BaseModel):
    note: str = ""


class PrdLinkIn(BaseModel):
    item_id: str
    add: bool = True


class PrdAiIn(BaseModel):
    command: str  # expand | risks | summarize


class PrdAiOut(BaseModel):
    text: str


# ---- Public feedback (Phase 2) ----
class AccountIn(BaseModel):
    """PRD-43 D2: submitter identity from the calling app. Stored in meta.account,
    not in `by`. `by` is the triage display handle derived from account.name/email."""
    id: str = ""
    name: str = ""
    email: str = ""


class PublicRequestIn(BaseModel):
    type: str
    title: str
    detail: str = ""
    email: str = ""
    project_id: str = "core"
    token: str | None = None  # public share token (preferred over raw project_id; AL-73)
    source_url: str = ""
    meta: dict = {}
    attachment_ids: list[str] = []
    hp: str = ""  # honeypot — must stay empty
    turnstile_token: str = ""
    account: AccountIn | None = None  # PRD-43 D2: app-side identity


class DuplicateHit(BaseModel):
    kind: str  # item | request
    id: str
    title: str
    score: float
    type: str | None = None
    status: str | None = None


class PublicRequestOut(BaseModel):
    request: RequestOut
    duplicates: list[DuplicateHit]
    track_url: str = ""  # PRD-43 D3: unguessable tracking URL


# ---- PRD-43: tracking, public boards, comments ----
class TrackingOut(BaseModel):
    """PRD-43 D3: what the tracking page shows. Allow-list — no secrets."""
    title: str
    type: str
    status: str  # new / triaging / linked
    linked_status: str | None = None  # item status when linked
    merged_into: str | None = None  # key of the request/item this was merged into
    votes: int
    comments: list["PublicCommentOut"] = []


class SubmitterCommentIn(BaseModel):
    """PRD-60 D9: a submitter's reply on the tracking page. Capped: anyone holding the token can post."""
    body: str = Field(min_length=1, max_length=5000)


class PublicCommentOut(BaseModel):
    """PRD-43 D7: public operator comment. Only visibility=public appear here."""
    id: str
    body: str
    created_at: datetime


class PublicBoardRow(BaseModel):
    """PRD-43 D5: one row on the public issues/requests board. Allow-list."""
    id: str
    type: str
    title: str
    votes: int
    created_at: datetime
    linked_status: str | None = None  # absent when unlinked
    merged_into: str | None = None  # key of the merge target; the row points there
    comments: list[PublicCommentOut] = []


class IngestTokenOut(BaseModel):
    """PRD-43 D1: mint/rotate response. Plaintext shown ONCE."""
    token: str
    prefix: str


class SurfaceFlagsOut(BaseModel):
    """PRD-43 D4: surface flags for the UI."""
    intake_enabled: bool = False
    public_form_enabled: bool = False
    public_roadmap_enabled: bool = False
    public_issues_enabled: bool = False
    public_requests_enabled: bool = False
    capture_identity: bool = False
    public_share_enabled: bool = False  # derived compatibility read
    ingest_token_prefix: str = ""
    public_path_id: str | None = None


# ---- Agent chat ----
class ChatIn(BaseModel):
    message: str
    project_id: str | None = None


# ---- Grill mode (AL-67): interactive PRD interrogation ----
class GrillMessage(BaseModel):
    role: str  # "user" | "agent"
    text: str


class GrillIn(BaseModel):
    message: str = ""  # empty on the opening turn
    history: list[GrillMessage] = []


class GrillApplyIn(BaseModel):
    history: list[GrillMessage] = []


class GrillDeferIn(BaseModel):
    dimension: str  # one of prds.DIMENSIONS
    reason: str = ""  # why it's being left open — rides onto the AL-302 baseline


class GrillPrototypeIn(BaseModel):
    # GRPH-235: hand ONE high-fidelity question to the prototype tooling.
    item_id: str  # key or id; must live in the PRD's project
    dimension: str = "open_decisions"  # the grill question the prototype settles
    note: str = ""  # optional focus for the screen prompt


class PrototypeVerdictIn(BaseModel):
    item_id: str
    attachment_id: str  # screenshot already uploaded to /api/public/attachments
    verdict: str  # the human's conclusion — what re-enters the grill is this, not pixels
    dimension: str = "open_decisions"


class RebaselineIn(BaseModel):
    # Typed so a chain reads at a glance: a run of `correction` is a spec that was wrong,
    # a run of `scope-change` is a project that moved.
    reason_type: str
    reason: str  # the requester's own words, never a paraphrase


class SpecLiveIn(BaseModel):
    """A person's answer, after a PRD closed with deferred work, to whether each version it
    produced is live (GRPH-3268): `slug@major.minor` -> bool."""

    answers: dict[str, bool]


class CloseIn(BaseModel):
    """Closing a PRD (GRPH-244). One entry per baselined section with nothing delivered:
    `{section, disposition: promoted|deferred, promote_to: item|prd, reason, title}`.
    Close gates on disposition, never on delivery — the set must match exactly."""

    dispositions: list[dict] = []
    verdict: str = ""
    # Per version the PRD produced, `slug@major.minor` -> whether it is live (GRPH-3268).
    # Asked of the person closing with deferred work; unanswered, the version stays approved.
    spec_live: dict[str, bool] = {}
    # GRPH-3475: the person's decision per rule that differs or was not verified:
    # `{rule, decision}`. The server loads the stored final check; `decided_by` is the closer.
    rule_decisions: list[dict] = []
    # A judge that WAS configured and did not answer blocks the close (GRPH-311); one that
    # was never configured does not. Liveness is an input, not something probed here.
    judge_reachable: bool = True


class FinalCheckIn(BaseModel):
    """Record the final check of a PRD against the reviewed specs it changes (GRPH-3475)."""

    commit: str
    slug: str | None = None
    verdicts: list[dict] = []
    tests_passed: dict[str, bool] = {}


class PromoteIn(BaseModel):
    """Promote dropped intent out of a PRD (GRPH-246)."""

    sections: list[str]
    # `item` keeps the intent inside this PRD and gives it work; `prd` moves it to a
    # successor, which is the path that lets a terminal state stay terminal.
    target: str = "item"
    title: str = ""


class GrillApplyOut(BaseModel):
    body: str
    decisions_captured: int = 0  # candidate memory shards created from the transcript (AL-69)


class ChatOut(BaseModel):
    reply: str
    shards: list[ShardHit]


class CodeNodeOut(ORMModel):
    id: str
    path: str
    kind: str
    name: str
    lang: str
    summary: str
    fresh: bool
    #: Commit this node was described at; "" when unknown (GRPH-54).
    revision: str = ""


class CodeHit(BaseModel):
    node: CodeNodeOut
    score: float


class CodeAnswerOut(BaseModel):
    reply: str
    nodes: list[CodeHit]


class CodeEdgeOut(BaseModel):
    src: str
    dst: str
    type: str


class ProjectStubOut(BaseModel):
    """A dependency that leaves this repo (PRD-21 D4).

    Anchored on the real node for the file that declares it, so every arrow out is
    explainable by opening one file."""

    edge_id: str
    project_id: str
    tag: str
    name: str
    accent: str
    kind: str
    resolved_name: str = ""
    fresh: bool = True
    evidence: list[dict] = []
    # Paths in THIS project's described graph that carry the declaration.
    anchor_paths: list[str] = []
    # True when the declaring file is named by the manifest but not described here — the
    # arrow is real and its anchor is missing, which is a state, not a reason to hide it.
    unanchored: bool = False


class CodeRevisionsOut(BaseModel):
    """Why `CodeMapOut.revision` is null, when it is (GRPH-54)."""

    distinct: int = 0
    unknown_nodes: int = 0
    known: list[str] = []
    truncated: int = 0


class CodeMapOut(BaseModel):
    nodes: list[CodeNodeOut]
    edges: list[CodeEdgeOut]
    node_count: int
    edge_count: int
    #: The commit this map is pinned to — null unless EVERY node agrees on one, because a
    #: map at two revisions has no revision and reporting the newest would read as current.
    revision: str | None = None
    revisions: CodeRevisionsOut = CodeRevisionsOut()
    # Empty on self-host and on any project outside an org — there are no siblings to
    # depend on, which is different from having none.
    outbound: list[ProjectStubOut] = []


class CodeOutEdge(BaseModel):
    dst: str
    type: str


class CodeInEdge(BaseModel):
    src: str
    type: str


class CodeItemRef(BaseModel):
    id: str
    title: str
    status: str


class CodeLinkedItem(BaseModel):
    id: str
    title: str
    status: str
    relation: str


class CodeLinkedRequest(BaseModel):
    id: str
    title: str
    type: str
    status: str
    relation: str


class CodeNeighborsOut(BaseModel):
    path: str
    node: CodeNodeOut | None
    outgoing: list[CodeOutEdge]
    incoming: list[CodeInEdge]
    items_touching: list[CodeItemRef]
    linked_items: list[CodeLinkedItem]
    linked_requests: list[CodeLinkedRequest]


class CodeRefIn(BaseModel):
    ref_id: str
    path: str
    relation: str = "affects"
    ref_type: str | None = None


class CodeRefOut(BaseModel):
    id: int
    ref_type: str
    ref_id: str
    path: str
    relation: str


class CodeUnlinkIn(BaseModel):
    ref_id: str
    path: str
    relation: str | None = None


class CodeForRefRow(BaseModel):
    path: str
    relation: str
    node: CodeNodeOut | None


class UpstreamReportIn(BaseModel):
    # Required, but checked by the service rather than here, so a missing one is refused
    # with the three values named instead of a bare 422 "field required".
    component: str | None = None
    type: str = "feedback"
    title: str
    detail: str = ""


# ---- Tracker links (PRD-10 / GRPH-186) ----
class TrackerLinkCreate(BaseModel):
    project_id: str
    tracker_kind: str = "linear"
    tracker_team_id: str
    tracker_team_name: str = ""
    authority: bool = True
    field_mapping: dict = {}
    write_back_comment: bool = True


class TrackerLinkUpdate(BaseModel):
    authority: bool | None = None
    field_mapping: dict | None = None
    write_back_comment: bool | None = None
    tracker_team_name: str | None = None


class TrackerLinkOut(ORMModel):
    id: str
    org_id: str
    project_id: str
    tracker_kind: str
    tracker_team_id: str
    tracker_team_name: str
    authority: bool
    field_mapping: dict
    write_back_comment: bool
    created_at: datetime
    updated_at: datetime


class RuleEnforcerOut(BaseModel):
    kind: str
    ref: str
    url: str = ""


class RuleOut(BaseModel):
    id: str
    stage: str
    title: str
    summary: str
    enforcement: str
    channel: str | None = None
    enforcer: RuleEnforcerOut
    truth: str
    scope: str
    models: list[str]
    value: str | bool | None = None
    source: str | None = None
    #: `toggle` on a library rule (PRD-P63 D3); None on every other rule.
    control: str | None = None
    #: Library rules only: the resolved params with their source, and the org lock.
    params: "RuleToggleValueOut | None" = None
    locked: bool | None = None
    #: A library rule whose template the pack loader refused (PRD-P63 D12): why it is drawn
    #: UNMEASURED. None on every other rule.
    unmeasured_reason: str | None = None
    #: Why a registered rule is not used by THIS project (GRPH-1497).
    not_used_reason: str | None = None


class RuleToggleValueOut(BaseModel):
    value: bool | dict | None = None
    #: `project` | `org` | `platform default` (PRD-P63 D4).
    source: str


class RuleToggleOut(BaseModel):
    rule_id: str
    stage: str
    title: str
    on: RuleToggleValueOut
    params: RuleToggleValueOut
    #: GRPH-1631: per field (`on`, `params`), what a Reset (null) lands on: `org` when the org
    #: has a row setting that field, else `platform default`.
    inherits: dict[str, str] | None = None
    #: GRPH-1727: per field (`on`, `params`), the value a Reset (null) lands on — the org row's
    #: value when it sets that field, else the library default. A client draws it after Reset.
    inherited: dict | None = None
    locked: bool
    locked_by: str | None = None
    #: `merge.done_predicates` only (GRPH-1426): each predicate `done` needs, with its source.
    effective_predicates: list[dict] | None = None
    #: Custom rules only (GRPH-1774): the rule's state, and why it is drawn UNMEASURED.
    state: str | None = None
    unmeasured_reason: str | None = None
    #: GRPH-1777: while `state` is `observing`, what the rule would have held or refused, and
    #: `decision_due` (14 days or 10 would-have outcomes). Never promotes itself.
    observation: dict | None = None


class RulePromote(BaseModel):
    reason: str


class RuleObservationOut(BaseModel):
    id: int
    rule_id: str
    outcome: str
    item_id: str | None = None
    commit: str | None = None
    detail: dict
    at: datetime


class RuleTogglesOut(BaseModel):
    #: False until a rule pack is loaded: an empty `toggles` then means "no library", not
    #: "nothing adopted".
    library_loaded: bool
    #: Why the installed pack is not in force (refused at startup), else None.
    library_reason: str | None = None
    toggles: list[RuleToggleOut]


class CustomRuleWrite(BaseModel):
    """A person authoring a custom rule directly; saved `active` (GRPH-1774)."""
    model_config = {"extra": "forbid"}
    slug: str
    primitive: str
    title: str
    why: str
    reason: str = ""
    params: dict = {}
    claims: str | None = None
    #: GRPH-2368: `high` or `standard`; omitted is `standard`.
    risk: str | None = None


class RuleProposalWrite(BaseModel):
    """A rule proposal from a person or the import CLI (GRPH-1775). `import_run` marks an import."""
    model_config = {"extra": "forbid"}
    kind: str
    citations: list[dict] = []
    rule_id: str | None = None
    slug: str | None = None
    primitive: str | None = None
    title: str | None = None
    why: str | None = None
    params: dict | None = None
    import_run: str | None = None
    # kind == "guidance" (GRPH-1780): advisory text under a stage, in place of a rule change.
    stage: str | None = None
    label: str | None = None
    text: str | None = None


class RuleProposalOut(BaseModel):
    id: int
    project_id: str
    kind: str
    rule_id: str
    primitive: str
    draft: dict
    params: dict
    citations: list
    proposer: str
    proposer_kind: str
    direction: str
    loosens: bool
    status: str
    folded: bool = False
    # GRPH-2083: what a card reads. Set on the project and org reads; null elsewhere.
    stage: str | None = None
    label: str | None = None
    current: dict | None = None
    proposed: dict | None = None
    change: str | None = None
    effect: str | None = None
    why: str | None = None
    created_at: datetime
    decided_by: str | None = None
    decided_reason: str | None = None
    decided_at: datetime | None = None
    org_dismissed_by: str | None = None
    org_dismissed_reason: str | None = None
    org_dismissed_at: datetime | None = None


class RuleProposalAdopt(BaseModel):
    """Adopt one or several proposals under one reason (GRPH-1776)."""
    model_config = {"extra": "forbid"}
    proposal_ids: list[int]
    reason: str


class RuleProposalDismiss(BaseModel):
    model_config = {"extra": "forbid"}
    reason: str


class RuleProposalDecisionOut(RuleProposalOut):
    pass


class OrgRuleProposalAdopt(BaseModel):
    """Adopt proposals at org scope, for every project in the org (GRPH-1808)."""
    model_config = {"extra": "forbid"}
    ids: list[int]
    reason: str
    dry_run: bool = False


class OrgRuleProposalOut(RuleProposalDecisionOut):
    project_name: str | None = None
    overrides: list[dict] = []
    state: str | None = None
    projects_changed: list[str] | None = None


class RuleGuidanceOut(BaseModel):
    id: int
    project_id: str
    kind: str
    stage: str
    label: str
    text: str
    citations: list
    proposer: str
    proposer_kind: str
    status: str
    created_at: datetime


class CustomRuleOut(BaseModel):
    rule_id: str
    primitive: str
    stage: str
    title: str
    why: str
    claims: str
    params: dict
    state: str
    author: str | None = None
    reason: str = ""
    created_at: datetime
    on: bool
    source: str
    #: GRPH-1779: `project` or `org`; `override` is a project row the org's rule also exists
    #: behind; `locked` is the org's lock holding it.
    scope: str = "project"
    locked: bool = False
    override: bool = False
    unmeasured_reason: str | None = None
    #: GRPH-2368: the rule's risk mark, `high` or `standard`.
    risk: str = "standard"


class WatcherOptInOnApprovalWrite(BaseModel):
    """GRPH-2406, GRPH-2726: the project override that opts PRDs in to the standing watcher at
    approval. True on, false off, null back to inheriting the org default. Required, so an
    empty body is refused rather than read as "inherit"."""
    model_config = {"extra": "forbid"}
    on: bool | None


class OrgWatcherOptInWrite(BaseModel):
    """GRPH-2726: the org default every inheriting project resolves to."""
    model_config = {"extra": "forbid"}
    on: bool


class ReviewKeyRuleWrite(BaseModel):
    model_config = {"extra": "forbid"}
    level: Literal["advise", "enforce"]


class PublishToOrgWrite(BaseModel):
    """Either or both flags; an absent flag is left as it is."""
    model_config = {"extra": "forbid"}
    specs: bool | None = None
    item_digests: bool | None = None
    stack_health: bool | None = None


class MemoryWriteModeWrite(BaseModel):
    model_config = {"extra": "forbid"}
    mode: str
    reason: str = ""


class RuleToggleWrite(BaseModel):
    """`on` / `params` null clears this scope's value so it inherits. `locked` is org-only.
    `reason` is required: it is the audit record."""
    model_config = {"extra": "forbid"}
    on: bool | None = None
    params: dict | None = None
    locked: bool | None = None
    reason: str = ""


class RuleToggleBatchEntry(BaseModel):
    """One rule in a batch write: `on` / `params` null clears the project's value."""
    model_config = {"extra": "forbid"}
    rule_id: str
    on: bool | None = None
    params: dict | None = None


class RuleToggleBatchWrite(BaseModel):
    """Several project toggle writes under one `reason`, applied all-or-nothing (GRPH-1594)."""
    model_config = {"extra": "forbid"}
    toggles: list[RuleToggleBatchEntry]
    reason: str = ""
    # The stage editor's gitops patch rides in the same call and transaction (GRPH-1632): a
    # refusal on either side writes neither.
    gitops: GitopsPatch | None = None


class RuleToggleBatchOut(BaseModel):
    toggles: list[RuleToggleOut]


class OrgProjectToggleOut(BaseModel):
    project_id: str
    on: RuleToggleValueOut
    params: RuleToggleValueOut


class OrgRuleStateOut(BaseModel):
    rule_id: str
    stage: str
    title: str
    on: RuleToggleValueOut
    params: RuleToggleValueOut
    locked: bool
    projects: list[OrgProjectToggleOut]


class OrgRuleTogglesOut(BaseModel):
    org_id: str
    library_loaded: bool
    rules: list[OrgRuleStateOut]


class OrgRuleToggleOut(BaseModel):
    rule_id: str
    org_id: str
    on: bool | None = None
    params: dict | None = None
    locked: bool
    projects_changed: list[str]


class SuggestionEvidenceOut(BaseModel):
    text: str
    source: str
    link: str = ""


class RuleSuggestionOut(BaseModel):
    id: str
    stage: str
    level: str
    title: str
    why: str
    kind: str
    rule_id: str | None = None
    value: str | None = None
    evidence: list[SuggestionEvidenceOut]
    fingerprint: str
    score: float | None = None
    replay: dict | None = None
    effect: str | None = None
    report: dict | None = None


class SuggestionSourceOut(BaseModel):
    source: str
    state: str  # read | not_available
    read_at: str | None = None
    reason: str | None = None


class ObservationOut(BaseModel):
    id: int
    project_id: str
    item_id: str | None = None
    kind: str
    stage: str
    rule_id: str | None = None
    commit: str | None = None
    origin: str  # live | backfill
    ref: dict  # ids, predicate names and counts only — never copied text
    occurred_at: str


class ObservationsOut(BaseModel):
    total: int
    counts: dict[str, int]
    observations: list[ObservationOut]


class ObservationBackfillOut(BaseModel):
    project_id: str
    added: dict[str, int]
    total_added: int


class RecommendedRulesOut(BaseModel):
    suggestions: list[RuleSuggestionOut]
    sources: list[SuggestionSourceOut]


class RulesOut(BaseModel):
    version: str
    rules: list[RuleOut]


class UnmappedGroupOut(BaseModel):
    where: str
    status: int | None = None
    #: True for a refusal that named no project at all (the platform bucket, owners only).
    platform: bool = False
    count: int
    last_at: datetime | None = None
    #: `days` counts, oldest day first.
    daily: list[int]


class UnmappedRefusalsOut(BaseModel):
    days: int
    #: Earliest refusal event recorded; None = none ever, which is not "zero since".
    recording_since: datetime | None = None
    groups: list[UnmappedGroupOut]


class ShippedSkillOut(BaseModel):
    name: str
    #: SKILL.md at `cli-v<version>` (GRPH-1194).
    url: str


class RuleResultOut(BaseModel):
    outcome: str  # pass | fail
    at: str
    item: str
    commit: str = ""


class RuleFlowRuleOut(RuleOut):
    #: Only on a `checked` rule; None means no result is recorded.
    last_result: RuleResultOut | None = None
    used: bool
    label: str | None = None
    #: Only the collapsed skills node; None means the shipped skill list was not readable here.
    skills: list[ShippedSkillOut] | None = None
    #: The gban version those skills ship at; None with `skills`.
    skills_version: str | None = None


class RuleStageOut(BaseModel):
    id: str
    title: str
    summary: str
    state: str
    rules: list[RuleFlowRuleOut]


class RefusalCoverageOut(BaseModel):
    """`published: false` carries null numbers — never a zero (GRPH-1192)."""
    published: bool
    n: int | None = None
    m: int | None = None
    commit: str | None = None
    published_at: str | None = None


class RuleFlowControlOut(BaseModel):
    """Which plane holds the gitops contract; the Rules view reads it from the flow."""
    state: str
    writable: bool = False
    message: str = ""
    org_name: str = ""


class RulesFlowOut(BaseModel):
    version: str
    model: str | None = None
    stages: list[RuleStageOut]
    edges: list[list[str]]
    control: RuleFlowControlOut


class ReleaseRecord(BaseModel):
    """`POST /api/projects/{id}/releases` (GRPH-3489). `commits` are the commit ids in the
    release, so the server needs no access to the repository."""

    version: str = Field(min_length=1)
    tag: str = Field(min_length=1)
    commit: str = Field(min_length=1)
    published_at: datetime
    commits: list[str] = Field(default_factory=list)


class ReleaseDraftStart(BaseModel):
    """`POST /api/projects/{id}/releases/{version}/draft` (GRPH-3779). `commits` are the commit
    ids the release will hold, so a story can be drafted before the release is recorded.
    `ticket` drafts one card again; `replace_edited` is the explicit yes to replace a card a
    person edited."""

    commits: list[str] = Field(default_factory=list)
    ticket: str | None = None
    replace_edited: bool = False


class ReleaseDraftCard(BaseModel):
    """`PUT /api/projects/{id}/releases/{version}/draft/card`: a person's version of one card."""

    card: dict


class AreaIn(BaseModel):
    """One area in a project's list (GRPH-3486)."""
    name: str
    kind: Literal["code", "subject"] = "code"
    paths: list[str] = []


class AreasWrite(BaseModel):
    areas: list[AreaIn]

