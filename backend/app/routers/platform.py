import base64
import os

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import ApiKey, Project, User
from app.schemas import (
    GdriveConnectIn,
    GithubIssueIn,
    PlatformConfigOut,
    PlatformUpdate,
)
from app.providers import registry as provider_registry
from app.security import authz
from app.security.deps import get_agent_key, get_current_user, get_user_or_agent_key
from app import errors
from app.services import drive_sync
from app.services import sync_storage as sync_storage_svc
from app.services import events as events_svc
from app.services import items as items_svc
from app.services import handles
from app.services import credential_retry
from app.services import reindex
from app.services import rule_pack as rule_pack_svc
from app.services import plan_grant as plan_grant_svc
from app.services import auto_update as auto_update_svc
from app.services import instance_update
from app.services import platform as platform_svc
from app.services import projects as projects_svc
from app.services import harness as harness_svc
from app.services import stack as stack_svc
from app.services import scans as scans_svc
from app.services import fleet as fleet_svc
from app.services import documents as documents_svc
from app.services.embedder import EmbedderRefused

router = APIRouter(prefix="/platform", tags=["platform"])


class ContributionIn(BaseModel):
    rows: list[dict] = []
    #: GRPH-2304: the weekly tier-routing savings rollup, `SAVINGS_CONTRIBUTION_KEYS` only.
    savings: list[dict] = []
    opted_out: bool = False
    snapshot_version_seen: str = ""


@router.post("/contributions")
def accept_contributions(body: ContributionIn, db: Session = Depends(get_db),
                         key=Depends(get_agent_key)):
    """Hosted accept of a self-hosted instance's capability rollups (PRD-41 D11).

    Authenticated by the deployment-sync credential. The payload is the D11 field set
    and nothing else; a unique model string is stored as `other` until three instances
    report it. `savings` carries the box's weekly tier-routing savings rollup (GRPH-2304):
    raw sums per group, exactly the savings field set, replaced whole on each accept.
    """
    if "sync" not in (key.scopes or []):
        raise HTTPException(403, "a sync credential is required")
    try:
        out = harness_svc.accept_contributions(
            db, instance_id=key.id, rows=list(body.rows or []),
            snapshot_version_seen=body.snapshot_version_seen,
            opted_out=body.opted_out, savings_rows=list(body.savings or []))
    except harness_svc.AttemptRefused as e:
        raise HTTPException(e.status, str(e))
    db.commit()
    return out


@router.get("/snapshot")
def platform_snapshot(db: Session = Depends(get_db), key=Depends(get_agent_key)):
    """The published capability prior. `n` as a band, no identifier (D12). `savings` is the
    cross-install tier-routing savings figure, served only when D13's floors hold (GRPH-2304)."""
    if "sync" not in (key.scopes or []) and "read" not in (key.scopes or []):
        raise HTTPException(403, "a sync or read credential is required")
    return harness_svc.served_snapshot(db)


def _sync_root(project_id: str, folder: str) -> str:
    sub = (folder or project_id).strip().strip("/").replace("..", "") or project_id
    return os.path.join(settings.sync_dir, sub)


def _caller_can_install(db: Session, user: User) -> bool:
    """Whether this caller may start an install or change auto-update (GRPH-3360).

    Hosted: nobody installs from the page. Self-host: a box admin. The check
    cache is per channel, not per caller, so this is computed after the copy.
    """
    from app.services import code_sync

    if settings.hosted_mode:
        return False
    return code_sync.is_box_admin(db, user)


@router.get("/update-check")
def update_check(refresh: bool = False, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Whether this instance is current against the published stable cut (P32).

    Three states; unknown is not current. `apply` is true when this is not
    hosted and (a compose host helper is listening, or this is a native
    `/opt/graphban` install). `notes` carries GitHub Release bodies for the
    running tag and, when a newer cut exists, the latest — empty is not
    unknown. JWT so it is a Settings fact, not a public oracle beyond
    `/health`. Bounded by a 5 s total deadline; a definite answer is cached for
    10 minutes and `?refresh=true` bypasses the cache, not GitHub's rate-limit backoff.
    `can_install` is this caller: a self-host box admin. A member who is not
    sees Install disabled with the rule, instead of a button that fails.
    """
    channel = auto_update_svc.box_channel(db)
    out = dict(instance_update.check_cached(refresh=refresh, channel=channel, cuts=True))
    latest = out.get("latest")
    compat = None
    if latest and out.get("state") == "available":
        compat = rule_pack_svc.compat(
            db, latest["tag"], instance_update.fetch_contract_api(latest["tag"]))
    out["pack_compat"] = compat  # null when no pack is installed or no newer release
    out["can_install"] = _caller_can_install(db, user)
    return out


@router.get("/release-story/{tag}")
def release_story(tag: str, db: Session = Depends(get_db),
                  _: User = Depends(get_current_user)):
    """The illustrated story for one release (GRPH-3767), or `{"state": "none"}`.

    No story, an unreadable one or one of an unknown format version is `none`: the page then
    shows the release's grouped notes. `linked` says whether this server holds the tickets, so
    cards can link to them; elsewhere the id is text."""
    from app.services import release_story as story_svc

    from app.services import release_story_draft as draft_svc

    story = story_svc.read_story(instance_update.fetch_story(tag),
                                 source_texts=draft_svc.source_texts_for_tag(db, tag))
    if story is None:
        return {"state": "none", "tag": tag}
    return {"state": "present", "tag": tag, "story": story,
            "linked": story_svc.tickets_linked(db, story)}


@router.get("/update-progress")
def update_progress(_: User = Depends(get_current_user)):
    """Where the current Install is, read from the install log (GRPH-1298).

    `state` is idle | running | succeeded | failed; `steps` are the `==>` steps the
    script printed, in order. A missing, unreadable or marker-less log is `idle` with a
    `reason`, never a 500. Secret-looking values are masked.
    """
    return instance_update.progress()


class UpdateApplyIn(BaseModel):
    tag: str


class UpdateChannelIn(BaseModel):
    """Stable or Beta. Anything else is refused, not stored as Stable."""
    model_config = ConfigDict(extra="forbid")
    channel: str


CHANNEL_HOSTED_RULE = "release.hosted_channel"
CHANNEL_ADMIN_RULE = "release.channel_needs_box_admin"


def _refuse_channel_change(db: Session, user: User) -> None:
    """The stored channel is the box's, not a member's (GRPH-2638).

    Hosted refuses every caller, platform admin included: the operator updates
    that box. Self-host refuses anyone who is not a box admin. Each raise names
    its rule, so the refusal ratchet counts it as a site rather than a bare 403.
    """
    from app.services import code_sync

    if settings.hosted_mode:
        raise errors.Refused(
            403, "hosted instances are updated by the operator",
            rule_id=CHANNEL_HOSTED_RULE,
            hint="the operator sets the release channel on a hosted box",
            target=("instance", "release_channel"))
    if not code_sync.is_box_admin(db, user):
        raise errors.Refused(
            403, "only a box admin can change the release channel",
            rule_id=CHANNEL_ADMIN_RULE,
            hint="ask the box's operator, or an owner/admin of one of their projects",
            target=("instance", "release_channel"))


INSTALL_ADMIN_RULE = "release.install_needs_box_admin"


def _refuse_install_unless_box_admin(db: Session, user: User, what: str) -> None:
    """Starting an install, or letting the box install on its own, is the box's call (GRPH-3360).

    Self-host refuses anyone who is not a box admin, before the box's own state is
    read. Hosted keeps its existing answers (operator-updated; no apply path).
    """
    from app.services import code_sync

    if settings.hosted_mode:
        return
    if not code_sync.is_box_admin(db, user):
        raise errors.Refused(
            403, f"only a box admin can {what}",
            rule_id=INSTALL_ADMIN_RULE,
            hint="ask the box's operator, or an owner/admin of one of their projects",
            target=("instance", "update_install"))


@router.patch("/update-channel")
def patch_update_channel(body: UpdateChannelIn, db: Session = Depends(get_db),
                         user: User = Depends(get_current_user)):
    """Store this box's release channel (GRPH-2624). Stable is the default.

    Check and Install, including the nightly auto-install, follow it. A box with
    no row yet reads as Stable until this is called.

    The channel is instance-wide — `/health`, `get_context` and `initialize` publish
    it and fleet and the CLI install from it — so it is the box's choice, not a
    member's (GRPH-2638). Hosted 403, like update-apply: the operator updates a
    hosted box. Self-host 403 unless the caller is a box admin. Both name their rule.
    """
    _refuse_channel_change(db, user)
    try:
        channel = auto_update_svc.set_channel(db, body.channel)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"channel": channel}


@router.post("/update-apply")
def update_apply(body: UpdateApplyIn, db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Start an apply of the advertised latest tag (P32).

    JWT operator only — not MCP. Compose: host helper starts `deploy.sh`.
    Native: fetch the GitHub tarball and start `graphban_host.py upgrade`.
    Returns 202 when that has started; this process is about to stop. Hosted
    403. No apply path 503. Feed could not be asked 503. Tag that is not the
    advertised cut 409. The tag is the one Check offered for this box's channel.
    Self-host: 403 unless the caller is a box admin (GRPH-3360).
    """
    _refuse_install_unless_box_admin(db, user, "install an update")
    got = instance_update.apply(body.tag, channel=auto_update_svc.box_channel(db))
    if not got.get("ok"):
        raise HTTPException(got.get("status") or 500, got.get("error") or "apply failed")
    return JSONResponse(got, status_code=202)


class AutoUpdatePatch(BaseModel):
    """Config only. Runtime state (`last_*`) is not a field, and extras are refused."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    timezone: str | None = None
    check_days: list[int] | None = None
    check_start: str | None = None
    check_end: str | None = None
    install_days: list[int] | None = None
    install_start: str | None = None
    install_end: str | None = None


def _auto_update_payload(db: Session, user: User) -> dict:
    out = dict(auto_update_svc.status(db))
    out["can_install"] = _caller_can_install(db, user)
    return out


@router.get("/auto-update")
def get_auto_update(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Auto-update config, windows, and what the last check / auto-install did (GRPH-1299).

    `can_install` is this caller, same fact as update-check: a member who is not
    a box admin sees the controls disabled with the rule.
    """
    return _auto_update_payload(db, user)


@router.patch("/auto-update")
def patch_auto_update(body: AutoUpdatePatch, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Opt in or change the windows. Hosted and no-apply boxes cannot enable it (400).

    Self-host: 403 unless the caller is a box admin (GRPH-3360), before the box's
    state is read.
    """
    _refuse_install_unless_box_admin(db, user, "change auto-update")
    values = body.model_dump(exclude_unset=True)
    if values.get("enabled"):
        why = auto_update_svc.unavailable_reason()
        if why:
            raise HTTPException(400, why)
    try:
        auto_update_svc.update_config(db, values)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return _auto_update_payload(db, user)


@router.get("/providers")
def list_providers(_: User = Depends(get_current_user)):
    """The AI-provider catalog the Settings UI renders (id, label, kind, embeds, defaults)."""
    return {"providers": provider_registry.PROVIDERS}


@router.get("/model-loads")
def model_loads(project_id: str = "core", db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Is this deployment paying to reload models between calls?

    The measurement behind `OLLAMA_KEEP_ALIVE`. Local providers report how long they
    spent loading before they could answer; a warm call reports a real zero. Without this
    the setting is a number nobody can choose, and the honest default (send nothing) looks
    identical to a well-tuned one.

    Scoped to a PROJECT the caller can read, like `list_credentials` below and for the
    same reason. Box-wide would be a cross-tenant read: on a hosted deployment the count
    alone tells a tenant how much traffic everyone else is putting through the box, and
    `models` names what other orgs are running. `test_cross_tenant` caught exactly that —
    the first cut took an unvetted `project_id` and answered for any org that was named.
    """
    authz.require_readable(db, user.id, project_id)
    from app.providers import llm_meter

    return llm_meter.load_summary(db, project_id=project_id)


@router.get("/credentials")
def list_credentials(project_id: str = "core", db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Every credential configured on this deployment, with state and derived `used-by`.

    Scoped through a PROJECT the caller can read rather than taking a scope directly: the
    scope is an org id under hosted multi-tenancy, and letting a caller name one would be a
    cross-tenant read with extra steps. Resolving it from a project the authz layer already
    vetted means the existing guard is the only guard, and there is no second path to keep
    in step with the first.
    """
    authz.require_readable(db, user.id, project_id)
    return {"credentials": platform_svc.list_credentials(
        db, platform_svc.scope_for(db, project_id))}


@router.get("/credentials/scope-default")
def scope_default(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The caller's own scope default chat credential, for a picker that runs before a
    project exists (GRPH-2119): `{"default": {id, kind, label, model, state} | null}`.

    The scope is never named by the caller (see `list_credentials`). Self-hosted it is the
    deployment; hosted it is the one org the caller belongs to — the org a new project of
    theirs lands in. A caller in no org, or in several (who must name one at create time),
    gets null: there is no single default to show.
    """
    if not settings.hosted_mode:
        scope = ""
    else:
        orgs = authz.org_ids_for_user(db, user.id)
        if len(orgs) != 1:
            return {"default": None}
        scope = orgs[0]
    return {"default": platform_svc.scope_default_credential(db, scope)}


class CredentialIn(BaseModel):
    kind: str
    label: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""


class CredentialPatch(BaseModel):
    kind: str | None = None
    label: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None


class ScopeDefaultsIn(BaseModel):
    """`None` clears; an omitted field is left alone. Those are different intentions, so the
    sentinel is absence-of-key rather than null."""

    default_credential_id: str | None = None
    fallback_credential_id: str | None = None
    embed_credential_id: str | None = None
    decider_credential_id: str | None = None


class ProjectCredentialIn(BaseModel):
    credential_id: str | None = None
    model_override: str | None = None
    decider_credential_id: str | None = None


class ProjectRolesIn(BaseModel):
    """Full replacement of the project's per-task map (GRPH-316). `{}` clears every override."""

    roles: dict = {}


class DeciderRolesIn(BaseModel):
    """Per-job decider pointers (GRPH-P105 S1): `{role: {credential_id, head, thresholds,
    abstain_band, gate_passed, calibrated_head, cheap_model}}` over memory.decide /
    grill.classify / delegation.tier. `level` is
    `project` (default) or `scope` — the caller's org, or the platform when self-hosted.
    Full replacement; `{}` clears."""

    roles: dict = {}
    level: str = "project"


def _scope(db: Session, user: User, project_id: str) -> str:
    """Resolve the caller's scope through a project the authz layer has already vetted.

    Never from a scope the caller names: a scope is an org id under hosted multi-tenancy, and
    accepting one directly would be a cross-tenant write with extra steps.
    """
    authz.require_writable(db, user.id, project_id)
    return platform_svc.scope_for(db, project_id)


@router.post("/credentials", status_code=201)
def create_credential(body: CredentialIn, project_id: str = "core",
                      db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    scope = _scope(db, user, project_id)
    if body.kind not in provider_registry.IDS:
        raise HTTPException(422, f"unknown provider: {body.kind}")
    try:
        cred = platform_svc.create_credential(
            db, scope, kind=body.kind, label=body.label, base_url=body.base_url,
            api_key=body.api_key, model=body.model, user=user)
    except ValueError as e:
        # 422, not 500: the provider answered and said no. GRPH-485's rule, unchanged.
        raise HTTPException(422, str(e)) from None
    return {"id": cred.id, "state": cred.state}


@router.patch("/credentials/{credential_id}")
def update_credential(credential_id: str, body: CredentialPatch, project_id: str = "core",
                      db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    scope = _scope(db, user, project_id)
    try:
        cred = platform_svc.update_credential(db, credential_id, scope,
                                              **body.model_dump(exclude_unset=True))
    except LookupError:
        raise HTTPException(404, "no such credential") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"id": cred.id, "state": cred.state}


@router.delete("/credentials/{credential_id}", status_code=204)
def delete_credential(credential_id: str, project_id: str = "core",
                      db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    scope = _scope(db, user, project_id)
    try:
        platform_svc.delete_credential(db, credential_id, scope)
    except LookupError:
        raise HTTPException(404, "no such credential") from None
    except platform_svc.CredentialInUse as e:
        # 409 naming every referencing project and role — see the service docstring for why a
        # bare "in use" is not good enough.
        raise HTTPException(409, str(e)) from None
    return None


@router.post("/credentials/{credential_id}/retry")
def retry_credential(credential_id: str, project_id: str = "core",
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """`Test connection` — re-ask a credential now, through the same claim the loop uses.

    The operator presses this exactly when a row looks stuck, which is when the background
    loop is also most likely to be picking it up. Going through `claim` means the budget
    decrements once whoever wins, rather than twice for one real attempt.

    Returns the resulting `state` rather than a bare 204: the whole point of pressing it is to
    find out what happened, and making the caller re-read the list to discover that is a round
    trip for information this response already has.
    """
    scope = _scope(db, user, project_id)
    try:
        state = credential_retry.retry_now(db, credential_id, scope)
    except LookupError:
        raise HTTPException(404, "no such credential") from None
    cred = platform_svc.credential_in_scope(db, credential_id, scope)
    return {"id": credential_id, "state": state,
            "last_error": cred.last_error if cred else "",
            "validation_attempts": cred.validation_attempts if cred else 0}


@router.post("/reindex")
def start_reindex(project_id: str = "core", db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """Begin a re-index of every embedded row in this scope (PRD-25 S4b).

    A deliberate action, never a side effect of saving a form: changing the embedder is refused
    while vectors exist precisely so that re-embedding is something a human asks for and can
    see the progress of.

    `restart=True` because this endpoint IS the operator asking. The background loop's own call
    is the resuming one, and it defaults to leaving progress alone.
    """
    scope = _scope(db, user, project_id)
    rows = reindex.plan(db, scope, restart=True)
    return {"started": [{"table": r.table_name, "total": r.total} for r in rows]}


@router.get("/reindex")
def reindex_status(project_id: str = "core", db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """How far the re-index has got, per table."""
    authz.require_readable(db, user.id, project_id)
    return reindex.status(db, platform_svc.scope_for(db, project_id))


@router.put("/credentials/defaults")
def set_defaults(body: ScopeDefaultsIn, project_id: str = "core",
                 db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    scope = _scope(db, user, project_id)
    sent = body.model_dump(exclude_unset=True)
    kwargs = {k: sent.get(k) for k in sent}
    try:
        row = platform_svc.set_scope_defaults(db, scope, **kwargs)
    except LookupError:
        raise HTTPException(404, "no such credential") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except EmbedderRefused as e:
        # 409: the chosen credential is well-formed, the deployment's current vectors
        # (or column width, or an unanswered probe) refuse it. 200 here was the bounce.
        raise HTTPException(409, str(e)) from None
    return {"scope": row.scope, "default_credential_id": row.default_credential_id,
            "fallback_credential_id": row.fallback_credential_id,
            "embed_credential_id": row.embed_credential_id,
            "decider_credential_id": row.decider_credential_id}


@router.put("/credentials/project")
def set_project_credential(body: ProjectCredentialIn, project_id: str = "core",
                           db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    _scope(db, user, project_id)
    sent = body.model_dump(exclude_unset=True)
    try:
        # Handle decider_credential_id separately if present
        if "decider_credential_id" in sent:
            decider_id = sent.pop("decider_credential_id")
            project = platform_svc.set_project_decider(
                db, project_id, decider_credential_id=decider_id)
            # Also handle chat credential if present
            if sent:
                project = platform_svc.set_project_credential(
                    db, project_id, **{k: sent.get(k) for k in sent})
        elif sent:
            project = platform_svc.set_project_credential(
                db, project_id, **{k: sent.get(k) for k in sent})
        else:
            project = db.get(Project, project_id)
            if project is None:
                raise LookupError(project_id)
    except LookupError:
        raise HTTPException(404, "no such credential or project") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"project_id": project.id, "credential_id": project.credential_id,
            "model_override": project.model_override,
            "decider_credential_id": project.decider_credential_id}


@router.put("/credentials/roles")
def set_project_roles(body: ProjectRolesIn, project_id: str = "core",
                      db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Per-task chat overrides (GRPH-316). Unset roles inherit the project's credential.

    A role that names an unusable credential is refused at resolution (ungraded), not
    silently swapped for the project model."""
    _scope(db, user, project_id)
    try:
        project = platform_svc.set_project_roles(db, project_id, body.roles)
    except LookupError:
        raise HTTPException(404, "no such credential or project") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"project_id": project.id, "chat_roles": project.chat_roles or {},
            "known_roles": list(platform_svc.CHAT_ROLES) + list(platform_svc.DECIDER_ROLES)}


@router.get("/credentials/decider-roles")
def get_decider_roles(project_id: str = "core", db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Each decider job's pointers (project / org / platform) and what it resolves to."""
    authz.require_readable(db, user.id, project_id)
    return {"project_id": project_id,
            "roles": platform_svc.decider_roles_view(db, project_id),
            "scorers": {"delegation.tier": platform_svc.tier_scorers_view(db)},
            "tier_cheap_models": platform_svc.tier_cheap_models(db, project_id)}


class TierScorerUseIn(BaseModel):
    name: str


@router.put("/credentials/decider-roles/tier-scorer")
def use_tier_scorer(body: TierScorerUseIn, project_id: str = "core",
                    db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Point the project's delegation.tier role at a stored scorer whose gate passed (GRPH-2306):
    the tier_scorer credential is created if missing, and the pointer's numbers come from the
    scorer's stored `s0`."""
    _scope(db, user, project_id)
    try:
        project = platform_svc.use_tier_scorer(db, project_id, body.name)
    except LookupError:
        raise HTTPException(404, "no such scorer or project") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"project_id": project_id, "decider_roles": project.decider_roles or {}}


@router.delete("/credentials/decider-roles/tier-scorer")
def clear_tier_scorer(project_id: str = "core", db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Turn the project's delegation.tier pointer off (GRPH-2306)."""
    _scope(db, user, project_id)
    try:
        project = platform_svc.clear_tier_scorer(db, project_id)
    except LookupError:
        raise HTTPException(404, "no such project") from None
    return {"project_id": project_id, "decider_roles": project.decider_roles or {}}


@router.put("/credentials/decider-roles")
def set_decider_roles(body: DeciderRolesIn, project_id: str = "core",
                      db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Point each decider job at its own credential, with its thresholds and abstain band."""
    scope = _scope(db, user, project_id)
    if body.level not in ("project", "scope"):
        raise HTTPException(422, "level must be 'project' or 'scope'")
    try:
        if body.level == "scope":
            row = platform_svc.set_scope_decider_roles(db, scope, body.roles)
            roles = row.decider_roles or {}
        else:
            project = platform_svc.set_project_decider_roles(db, project_id, body.roles)
            roles = project.decider_roles or {}
    except LookupError:
        raise HTTPException(404, "no such credential or project") from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return {"project_id": project_id, "level": body.level, "decider_roles": roles,
            "known_roles": list(platform_svc.DECIDER_JOBS)}


@router.get("/stack")
def stack_topology(project_id: str = "core", db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Derived architecture map of the running system (GRPH-1034 / PRD-P51 §2).

    Read-only aggregator: every node and edge comes from live sources (health,
    platform config/credentials, fleet roster, Linear status, Alembic head, MCP
    tool count). A posted app record (POST /stack/app) replaces the code-map
    deployables and is folded in here, with a `mapping` block that is
    `mapped`, `stale`, `unmapped`, or `freshness_unknown` — never omitted.
    Absences are named. Scoped through a project the caller can
    read so the AI plane stays project-scoped and cannot leak another tenant's
    wiring.
    """
    authz.require_readable(db, user.id, project_id)
    return stack_svc.topology(db, project_id)


def _require_stack_export_read(db: Session, who: User | ApiKey, project_id: str) -> None:
    """A person or a project-read key. Existence-hiding 404, same as GET /stack."""
    if isinstance(who, ApiKey):
        if project_id not in authz.key_readable_ids(db, who):
            raise HTTPException(404, "project not found")
        return
    authz.require_readable(db, who.id, project_id)


@router.get("/stack/export")
def stack_export(project_id: str = "core", format: str = "markdown",
                 db: Session = Depends(get_db),
                 who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Download the current Stack map as Markdown (Mermaid) or JSON (GRPH-3277).

    JSON carries every box and connection with provenance, the freshness, and
    the one commit the map was generated from. Markdown names the same commit
    once. An unmapped or stale map says so in the first lines. Env values and
    credentials are stripped. JWT or a project-read API key.
    """
    _require_stack_export_read(db, who, project_id)
    fmt = (format or "markdown").strip().lower()
    if fmt not in stack_svc.EXPORT_FORMATS:
        raise HTTPException(422, "format must be markdown or json")
    doc = stack_svc.export_map(db, project_id)
    sha = (doc.get("commit") or "unmapped")
    safe_sha = "".join(c for c in str(sha) if c.isalnum())[:12] or "unmapped"
    safe_project = "".join(c for c in project_id if c.isalnum() or c in "-_") or "project"
    if fmt == "json":
        name = f"stack-{safe_project}-{safe_sha}.json"
        return JSONResponse(doc, headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        })
    name = f"stack-{safe_project}-{safe_sha}.md"
    return PlainTextResponse(
        stack_svc.export_markdown(doc),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        },
    )


SNAPSHOT_WRITE_RULE = "stack.snapshot_needs_write"


def _require_stack_snapshot_write(db: Session, who: User | ApiKey, project_id: str) -> str:
    """Write access on the project. Returns the credential stamped on the snapshot."""
    if isinstance(who, ApiKey):
        if project_id not in authz.key_writable_ids(db, who):
            if project_id in authz.key_readable_ids(db, who):
                raise errors.Refused(
                    403, "write access on the project is required to save a Stack snapshot",
                    rule_id=SNAPSHOT_WRITE_RULE)
            raise HTTPException(404, "project not found")
        return fleet_svc.caller_identity(None, who)
    authz.require_writable(db, who.id, project_id)
    return who.id


@router.post("/stack/snapshot")
def stack_snapshot(project_id: str = "core", db: Session = Depends(get_db),
                   who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Save the current Stack map as the next version (GRPH-3278).

    A person or a project-write API key. An unchanged map (same boxes and
    connections, liveness left out) returns the newest snapshot and stores
    nothing. `put_document` still refuses slug `stack`.
    """
    created_by = _require_stack_snapshot_write(db, who, project_id)
    return documents_svc.snapshot_stack(db, project_id, created_by=created_by)


@router.get("/stack/health")
def stack_health(project_id: str = "core", db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Per-deployable code-health overlay for Stack (GRPH-1035 / PRD-P51 §3).

    Three-state honesty: clean_at_sha / has_findings / never_scanned (plus stale).
    Never fabricates a single health score. Head sha is the project's code-graph
    revision (not the box build sha) so stale can be told apart from clean.
    """
    from app.services import scans as scans_svc

    authz.require_readable(db, user.id, project_id)
    head = stack_svc.project_head_sha(db, project_id) or ""
    return scans_svc.component_health(db, project_id, head_sha=head)


class StackScanIn(BaseModel):
    """A code-health scan posted by a producer (GRPH-1047 / PRD-P51 §3)."""

    project_id: str = "core"
    scanner_id: str
    path: str
    scanned_sha: str
    findings: list[dict] | None = None
    scanner_version: str = ""
    category: str | None = None
    note: str = ""
    tests: dict | None = None
    result: str | None = None
    # A config record's settings/encryption/logging results (GRPH-3159).
    sub_results: dict | None = None
    # A complete secrets record's {tool, version, rules_hash, last_commit} (GRPH-3185).
    scan_state: dict | None = None
    # A complete inventory record's components (GRPH-3186): {tool, tool_version, components}.
    inventory: dict | None = None


def _require_scan_write(db: Session, key: ApiKey, project_id: str) -> None:
    """The one write gate for recording a scan, shared by every scan-producer route."""
    if project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(403, "write access on the project is required to record a scan")


@router.post("/stack/scans")
def record_stack_scan(body: StackScanIn, db: Session = Depends(get_db),
                      key: ApiKey = Depends(get_agent_key)):
    """Record a code-health scan for the Stack overlay — the producer ingest path.

    GRPH-P51 §3 named a producer "like describe_code" that runs scanners where the code
    lives and reports findings. `record_scan` shipped as an MCP tool (GRPH-1035), but it
    is reachable only on a fleet-worker connection, so an operator or CI could not populate
    the overlay. This is the same write over REST, authed by any key with WRITE on the
    project — a read-only key is refused, exactly as the MCP tool's role gate would.

    `reported_by` is the POSTING CREDENTIAL (`caller_identity`), never a caller-supplied
    field: provenance an agent can assert about itself is not provenance (GRPH-1044). The
    heavy lifting — the never-default-clean validation, the summary-less-finding refusal,
    the one-row-per-(scanner,path) upsert — stays in `scans_svc.record_scan`; this is only
    the auth + the HTTP shape. `record_scan` raises `ValueError` for a missing field or a
    summary-less finding, which is a 422 here (and nothing is stored).
    """
    _require_scan_write(db, key, body.project_id)
    try:
        return scans_svc.record_scan(
            db, project_id=body.project_id, scanner_id=body.scanner_id,
            path=body.path, scanned_sha=body.scanned_sha,
            findings=list(body.findings or []), scanner_version=body.scanner_version,
            category=body.category, note=body.note, tests=body.tests,
            result=body.result, sub_results=body.sub_results, scan_state=body.scan_state,
            inventory=body.inventory, reported_by=fleet_svc.caller_identity(None, key),
        )
    except ValueError as e:
        raise HTTPException(422, str(e))


class BranchProtectionScanIn(BaseModel):
    """Ask the box to read the remote's default-branch protection and record it (GRPH-3188)."""

    project_id: str = "core"
    scanned_sha: str


@router.post("/stack/branch-protection")
def scan_branch_protection(body: BranchProtectionScanIn, db: Session = Depends(get_db),
                           key: ApiKey = Depends(get_agent_key)):
    """Run the `branch_protection` scanner with the box's forge credential (P152 S2).

    The CLI holds no forge credential, so the box reads and writes the record itself, at the
    repository cell. Same write gate as `POST /stack/scans`. A forge that refuses, rate-limits
    or is down is an `incomplete` record with its reason (200), never an HTTP error here.
    """
    from app.services import branch_protection as bp_svc

    _require_scan_write(db, key, body.project_id)
    try:
        return bp_svc.scan(db, body.project_id, body.scanned_sha,
                           reported_by=fleet_svc.caller_identity(None, key))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/stack/inventory")
def stack_inventory(project_id: str = "core", db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """The project's kept dependency inventory: commit, time, totals, link, stale mark
    (GRPH-3186, P152 S2). Readable by anyone who can read the project's scan results."""
    from app.services import scan_inventory as inventory_svc

    authz.require_readable(db, user.id, project_id)
    head = stack_svc.project_head_sha(db, project_id) or ""
    return inventory_svc.status(db, project_id, head_sha=head)


@router.get("/stack/inventory/{scan_id}")
def download_stack_inventory(scan_id: str, project_id: str = "core",
                             db: Session = Depends(get_db),
                             user: User = Depends(get_current_user)):
    """Download the kept dependency inventory (GRPH-3186). The link names the record it came
    from: once a later complete run replaced it, the link answers 410 "inventory no longer
    kept", never another commit's file. A stale inventory still downloads, marked stale."""
    from app.services import scan_inventory as inventory_svc

    authz.require_readable(db, user.id, project_id)
    head = stack_svc.project_head_sha(db, project_id) or ""
    try:
        doc = inventory_svc.download(db, project_id, scan_id, head_sha=head)
    except inventory_svc.NoLongerKept:
        raise HTTPException(410, inventory_svc.NO_LONGER_KEPT) from None
    name = (f"inventory-{inventory_svc.safe_name_part(project_id)}-"
            f"{inventory_svc.safe_name_part(doc['scanned_sha'], 12)}.json")
    return JSONResponse(doc, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
    })


class StackAppIn(BaseModel):
    """A project app-topology post (GRPH-1098 / PRD-P55 §2).

    Loose on purpose: the service lists every bad node and edge as `{path, reason}`.
    A strict schema would 422 on the first bad type and hide the rest.
    """

    model_config = ConfigDict(extra="allow")
    project_id: str = "core"


@router.post("/stack/app")
def post_stack_app(body: StackAppIn, db: Session = Depends(get_db),
                   key: ApiKey = Depends(get_agent_key)):
    """Replace the project's app topology record — the producer ingest path.

    Same auth as `POST /api/platform/stack/scans`: a key with WRITE on the project.
    REST only. A post with any node or edge lacking provenance, a malformed shape,
    a dangling edge, or an env value is refused whole (422, a list of `{path, reason}`)
    and writes nothing. A valid post replaces the one current record.
    """
    if body.project_id not in authz.key_writable_ids(db, key):
        raise HTTPException(403, "write access on the project is required to post an app topology")
    try:
        return stack_svc.replace_app_topology(
            db, body.project_id, body.model_dump(),
            posted_by=fleet_svc.caller_identity(None, key),
        )
    except stack_svc.TopologyRefused as e:
        raise HTTPException(422, e.errors)


@router.get("", response_model=PlatformConfigOut)
def get_platform(project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    return platform_svc.get_config(db, project_id)


@router.patch("", response_model=PlatformConfigOut)
def update_platform(body: PlatformUpdate, project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    events_svc.record_user(db, user, action="update_platform_config", target_type="project",
                           target_id=project_id, project_id=project_id,
                           meta={"fields": sorted(body.model_dump(exclude_unset=True).keys())})
    if body.llm_mode is not None and body.llm_mode not in ("stub", "local", "cloud"):
        raise HTTPException(422, "llm_mode must be stub | local | cloud")
    if body.active_chat_provider and body.active_chat_provider not in provider_registry.IDS:
        raise HTTPException(422, f"unknown provider: {body.active_chat_provider}")
    try:
        return platform_svc.update_config(db, project_id, body.model_dump(exclude_unset=True))
    except platform_svc.UnknownModel as e:
        # 422, not 500: the config is wrong, not the server. The message names what the
        # provider does have, so fixing it is one edit rather than a hunt (GRPH-485).
        raise HTTPException(422, str(e))


@router.get("/installations")
def project_installations(project_id: str = "core", db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """The installations granted onto this project (GRPH-P136 "The installation").

    An installation replaced the per-project account-and-repo connection: `github` is listed
    here only when a GitHub installation has a grant onto the project. A project whose only
    GitHub data is the old `github_connected` / `github_account` / `github_repo` strings lists
    none. Reads this box's rows; it never calls the console."""
    authz.require_readable(db, user.id, project_id)
    return {"project_id": project_id,
            "installations": [projects_svc.installation_view(i)
                              for i in projects_svc.project_installations(db, project_id)]}


@router.post("/github/create-issue")
def github_create_issue(
    body: GithubIssueIn, project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)
):
    """Create a tracker item mirroring a GitHub issue.

    Local slice: records the item and the intended issue. Pushing to the real
    GitHub API requires a connected account with a token (out of scope offline).
    """
    authz.require_writable(db, user.id, project_id)
    repo = projects_svc.project_repo_slug(db, project_id, "github")
    item = items_svc.create_item(
        db, title=body.title, description=body.body, tags=["github", body.type],
        project_id=project_id, reporter={"name": user.name, "handle": handles.project_handle(db, user, project_id), "avatar": user.avatar},
    )
    return {
        "item": {"id": item.id, "title": item.title},
        "pushed_to_github": False,
        "detail": (
            f"Would open an issue in {repo}" if repo
            else "No GitHub installation is granted onto this project — item created locally only"
        ),
    }


@router.post("/gdrive/connect", response_model=PlatformConfigOut)
def gdrive_connect(body: GdriveConnectIn, project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    return platform_svc.connect_gdrive(db, project_id, account=body.account, folder=body.folder)


@router.post("/gdrive/disconnect", response_model=PlatformConfigOut)
def gdrive_disconnect(project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    return platform_svc.disconnect_gdrive(db, project_id)


@router.post("/gdrive/sync")
def gdrive_sync(project_id: str = "core", db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Two-way sync of this project's PRDs with the connected folder's PRDs/ subdirectory."""
    authz.require_writable(db, user.id, project_id)
    cfg = platform_svc.get_config(db, project_id)
    if not cfg.gdrive_connected:
        raise HTTPException(400, "Google Drive is not connected for this project")
    root = _sync_root(project_id, cfg.gdrive_folder)
    report = drive_sync.sync(db, project_id, root_dir=root)
    return {"folder": root, "prds_dir": os.path.join(root, drive_sync.PRDS_SUBDIR), **report}


class SyncStorageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_path: str | None = None
    blob_dir: str | None = None


def _require_self_hosted_box() -> None:
    """Sync storage paths are this box's disk; on a hosted deployment the disk is not the
    tenant's. A 400 with the reason, as `PATCH /auto-update` answers a box that cannot apply."""
    if settings.hosted_mode:
        raise HTTPException(400, "sync storage is a self-hosted box setting; a hosted "
                                 "deployment does not take filesystem paths")


def _with_destination(db: Session, user: User, payload: dict) -> dict:
    """Who may edit is a fact about the caller. The service stays principal-free and forces
    editable false while the box is linked, even when this passes true."""
    from app.services import code_sync

    box_admin = code_sync.is_box_admin(db, user)
    payload["destination"] = sync_storage_svc.destination_fact(db, editable=box_admin)
    # The publication panel's four facts (GRPH-1765), beside the folder facts above.
    payload["publication"] = sync_storage_svc.publication_fact(db, box_admin=box_admin)
    return payload


@router.get("/sync-storage")
def get_sync_storage(project_id: str = "core", db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Sync storage on Specs (GRPH-1320): the folder path, the blob directory, whether the
    index is available, and each PRD row's sync state, read without syncing. Includes the
    publish destination (GRPH-1761)."""
    authz.require_readable(db, user.id, project_id)
    return _with_destination(db, user, sync_storage_svc.status(db, project_id))


@router.put("/sync-storage")
def put_sync_storage(body: SyncStorageIn, project_id: str = "core", db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Save the box's sync configuration (folder path, blob directory). A box fact, so it is
    the project owner's to set and not available on a hosted deployment, whose disk is not the
    tenant's. An unreadable path is saved and shown as a failure on its fact."""
    authz.require_project_owner(db, user.id, project_id, "project")
    _require_self_hosted_box()
    try:
        sync_storage_svc.update_config(db, **body.model_dump(exclude_unset=True))
    except errors.Validation as e:
        raise HTTPException(422, str(e) + (f" — {e.hint}" if getattr(e, "hint", "") else ""))
    return _with_destination(db, user, sync_storage_svc.status(db, project_id))


class SyncRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Export-only paths a person chose to export again over a file changed in the store.
    export: list[str] = Field(default_factory=list, max_length=256)


@router.post("/sync-storage/run")
def run_sync_storage(body: SyncRunIn | None = None, project_id: str = "core",
                     db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Run sync, then return the refreshed facts and row states plus the run's report.

    `export` names export-only files to write over even though they were changed in the store;
    without it such a file is reported `changed in the store, not imported` and left alone."""
    authz.require_writable(db, user.id, project_id)
    _require_self_hosted_box()
    export = (body.export if body else [])
    return _with_destination(db, user, sync_storage_svc.run(db, project_id, export=export))


PUBLISHING_RULE = "sync.publishing_needs_box_admin"


def _refuse_unless_box_admin(db: Session, user: User, action: str) -> None:
    """Publishing is the box's to turn on (GRPH-1762). An org admin is not a box admin: the
    org never turns publishing on for a machine."""
    from app.services import code_sync

    if not code_sync.is_box_admin(db, user):
        raise errors.Refused(
            403, f"only an admin of this box can {action}", rule_id=PUBLISHING_RULE,
            hint="ask the box's operator, or an owner/admin of one of their projects",
            target=("instance", "publishing"))


class PublishingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class CredentialIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    #: A path to a file on this box, or empty for the box's own git credential. Null clears it.
    path: str | None


@router.put("/sync-storage/publishing")
def put_publishing(body: PublishingIn, db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    """Turn git publishing on or off for this deployment (GRPH-1762). Box admin only. On is a
    422 naming the empty field — the switch stays off — while the destination or the
    credential is missing; once accepted it runs one push of the current earned set and
    answers that push's outcome as `push`. Never answers the credential path or bytes."""
    _refuse_unless_box_admin(db, user, "turn publishing on or off")
    _require_self_hosted_box()
    try:
        return sync_storage_svc.set_publishing(db, enabled=body.enabled)
    except sync_storage_svc.PublishRefused as e:
        raise HTTPException(422, {"field": e.field, "message": str(e)}) from e


@router.put("/sync-storage/credential")
def put_publish_credential(body: CredentialIn, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    """Set the publish credential (GRPH-1762): a file path on this box, empty for the box's
    git credential, or null to clear. Box admin only. The answer says only whether a
    credential is set."""
    _refuse_unless_box_admin(db, user, "set the publish credential")
    _require_self_hosted_box()
    try:
        return sync_storage_svc.save_credential(db, path=body.path)
    except errors.Validation as e:
        raise HTTPException(422, str(e)) from e


class PlanGrantIn(BaseModel):
    grant_b64: str
    signature_b64: str


@router.get("/plan-grant")
def plan_grant_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The installed plan grant's verdict: `{ok, plan, issued_at, expires_at, reason}`."""
    return plan_grant_svc.current(db)


@router.post("/plan-grant")
def install_plan_grant(body: PlanGrantIn, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Install a signed plan grant on a self-hosted box and return the verdict. A person's
    request only (an API key gets 401). Hosted reads `org.plan`, so a grant has no use there."""
    if settings.hosted_mode:
        raise HTTPException(422, "a hosted server reads org.plan; plan grants are for self-host")
    try:
        doc = base64.b64decode(body.grant_b64, validate=True)
        sig = base64.b64decode(body.signature_b64, validate=True)
    except ValueError:
        raise HTTPException(422, "grant_b64 and signature_b64 must be base64") from None
    return plan_grant_svc.install(db, user, doc, sig)
