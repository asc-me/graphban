"""Platform + integration config (Phase 5).

The AI-provider settings genuinely drive F1: updating llm_mode switches the live
chat/extraction provider (Ollama/Anthropic/stub). The embed provider stays a
deploy-time setting because changing it changes the pgvector column dimension.

GitHub/Drive here manage connection *state and config* — live OAuth/token exchange
and API sync are intentionally out of scope for the local slice (no third-party
credentials); the inbound GitHub webhook (routers/public.py) is fully implemented.
"""
# area: accounts
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from secrets import token_urlsafe

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings as app_settings
from app import providers
from app.services import failover, setup as setup_svc, single_row
from app.services.credential_retry import DECIDE_FAIL_PREFIX as _DECIDE_FAIL_PREFIX
from app.providers import probe
from app.providers import registry as provider_registry
from app.providers.base import ChatModel, Extractor
from app.models import (Credential, DeciderAnswer, DeploymentConfig, Organization, PlatformConfig,
                        Project, TierScorer)
from app.security import secrets


logger = logging.getLogger("graphban.platform")


def get_config(db: Session, project_id: str = "core") -> PlatformConfig:
    cfg, created = single_row.get_or_insert(db, PlatformConfig, {"project_id": project_id})
    if created:
        db.commit()
        db.refresh(cfg)
    return cfg


def apply_llm(cfg: PlatformConfig) -> None:
    """Point the live provider layer at the configured chat provider, and bridge Ollama's
    endpoint/model into the (deploy-time) embedder."""
    if cfg.active_chat_provider:
        # New provider-registry path.
        pconf = (cfg.providers or {}).get(cfg.active_chat_provider, {})
        app_settings.chat_provider = cfg.active_chat_provider  # keep the legacy mirror in sync
        providers.set_active_chat(
            provider=cfg.active_chat_provider,
            base_url=pconf.get("base_url", ""),
            api_key=secrets.decrypt(pconf.get("api_key", "")),
            model=pconf.get("chat_model", ""),
        )
    elif cfg.llm_mode == "local":
        # Legacy llm_mode path (kept for back-compat; sets app_settings.chat_provider too).
        app_settings.chat_provider = "ollama"
        app_settings.ollama_base_url = cfg.local_base_url
        app_settings.ollama_chat_model = cfg.local_model
        providers.set_active_chat("ollama", base_url=cfg.local_base_url, model=cfg.local_model)
    elif cfg.llm_mode == "cloud":
        app_settings.chat_provider = "anthropic"
        app_settings.anthropic_model = cfg.cloud_model
        providers.set_active_chat("anthropic", model=cfg.cloud_model)
    else:
        app_settings.chat_provider = "stub"
        providers.set_active_chat("stub")

    # A UI-configured Ollama serves embeddings too when EMBED_PROVIDER=ollama (deploy-time):
    # push its endpoint/model/auth into the env-selected embedder.
    ollama_conf = (cfg.providers or {}).get("ollama", {})
    if ollama_conf.get("base_url"):
        app_settings.ollama_base_url = ollama_conf["base_url"]
    if ollama_conf.get("embed_model"):
        app_settings.ollama_embed_model = ollama_conf["embed_model"]
    if ollama_conf.get("api_key"):
        app_settings.ollama_auth_key = secrets.decrypt(ollama_conf["api_key"])
    providers.reset()


@dataclass(frozen=True)
class Resolved:
    """What a project's chat resolution actually landed on, and by which route (PRD-25 D-g).

    Returning a bare `(provider_id, model)` pair could not answer the one question §4 needs
    asked: a provider id of `"stub"` means both *this deployment has no provider configured*
    and *this project points at a credential that no longer exists*, and those want opposite
    responses from an operator. `source` separates them.
    """

    provider_id: str
    chat: ChatModel
    model: str = ""
    credential_id: str = ""
    #: `offline` the project chose Offline and it is in effect (GRPH-3320) · `project` the
    #: project's credential pointer · `deployment` the scope default · `fallback` the marked
    #: fallback selected as primary · `stub` nothing is
    #: configured · `dangling` a pointer was set and did not resolve, and nothing
    #: downstream caught it.
    #:
    #: `legacy` is GONE (S6). It marked a resolution from the per-project blob, and existed so
    #: "how much is still unmigrated" was answerable by the running system. Once the migration
    #: has run there is nothing left for it to describe.
    source: str = "stub"
    #: The credential this project ASKED for and did not get, when resolution fell past it
    #: (GRPH-525). Empty on every ordinary resolution.
    #:
    #: **This is the warning, and it is a field rather than only a log line for a reason.**
    #: §4 settled that a failing project credential falls back rather than stopping — and that
    #: the objection to falling back was never the fallback, it was the SILENCE. A caller that
    #: cannot tell it was substituted has no way to say so, and `source` does not carry it:
    #: `source="deployment"` looks identical whether the project asked for that credential or
    #: was quietly moved onto it.
    fell_back_from: str = ""
    #: Built only by `resolve_decider`. Chat resolution leaves this None. Typed as object
    #: to avoid importing the Decider protocol into this module; callers treat it as
    #: `providers.Decider | None`.
    decider: object | None = None
    #: The role pointer's calibration (GRPH-P105 D4): `{thresholds, abstain_band}` as stored,
    #: empty when the pointer carries none (callers then use their own defaults).
    role_config: dict | None = None

    @property
    def substituted(self) -> bool:
        """Whether this project got something other than what it pointed at."""
        return bool(self.fell_back_from)


def scope_for(db: Session, project_id: str) -> str:
    """The `deployment_config.scope` a project reads its default from.

    `""` is the deployment itself — the self-hosted posture, where `projects.org_id` is NULL
    for everything. Under hosted multi-tenancy it is the project's org, so one org's default
    can never be handed to another org's project.
    """
    project = db.get(Project, project_id)
    return (project.org_id or "") if project is not None else ""


def credential_in_scope(db: Session, credential_id: str | None, scope: str) -> Credential | None:
    """A credential, but only if it belongs to the scope asking for it.

    The scope check is not decoration. Without it a stale or hand-edited pointer would reach
    across tenants, and the pointer is exactly the thing that outlives the row it names.
    """
    if not credential_id:
        return None
    cred = db.get(Credential, credential_id)
    if cred is None or (cred.org_id or "") != scope:
        return None
    return cred


def usable(cred: "Credential | None") -> bool:
    """Whether a PROJECT pointer at this credential can be honoured (GRPH-525).

    Shared by `resolve_chat` and `list_credentials` deliberately. The console has to show the
    same set of projects that resolution actually falls past, and two implementations of "is
    this usable" is how the view and the behaviour drift into disagreeing — the console saying
    a project is fine while its calls go somewhere else.

    `unreachable` is not usable: it was asked and did not answer. `pending_validation` IS —
    nobody has asked yet, and treating unproven as broken would drop a project onto the
    default the moment it was configured, before a single probe ran.

    This is about a PROJECT pointer. An unreachable deployment default is still returned when
    no usable fallback is set — nothing would sit below it but the stub, and routing around
    it would hide a broken default. A usable fallback does sit below it, so `resolve_chat`
    skips that default without a call (GRPH-3326).
    """
    return cred is not None and cred.state != UNREACHABLE


def note_decide_failure(db: Session, credential_id: str, detail: str = "") -> bool:
    """Record that a decider credential was ASKED and did not answer (GRPH-995).

    The probe cannot see this. `_probe_state` asks the provider's health/models endpoint,
    so an empty-model row comes back `valid` — and a `valid` row is indistinguishable from
    a working judge right up to the moment a shard comes back ungraded. `unreachable`
    already means exactly "it WAS asked and did not answer", so a runtime `decide()`
    failure is the same fact from better evidence, and writing it there means every reader
    of `state` — `usable`, `resolve_decider`, `list_credentials`'s `falling_back`, the
    console chip — agrees without a second vocabulary.

    Never raises: this is called from inside an exception handler on the memory write path,
    where the original failure is the one that matters. An empty id is normal, not an error
    — a decider built by a test or by a caller that did not come from a credential row has
    nothing to record against.

    A runtime-fail mark is due immediately so `credential_retry.due` can restore a
    project pointer; probe-unreachable is not.
    """
    if not credential_id:
        return False
    try:
        cred = db.get(Credential, credential_id)
        if cred is None:
            return False
        message = f"{_DECIDE_FAIL_PREFIX}: {detail}".rstrip(": ")[:500]
        already_runtime = (cred.last_error or "").startswith(_DECIDE_FAIL_PREFIX)
        if cred.state == UNREACHABLE and cred.last_error == message:
            return True
        cred.state = UNREACHABLE
        cred.last_error = message
        # Fresh budget + due immediately, so the sweep can restore a project
        # pointer without waiting out a backoff the live call never earned.
        # Leave an in-flight runtime-fail schedule alone — another miss with
        # the same prefix must not reset MAX_ATTEMPTS.
        if not already_runtime:
            cred.validation_attempts = 0
            cred.next_attempt_at = None
        # Commit, not flush. This runs after decide() raised and before triage
        # writes scoring_source (that happens only on a verdict). The review
        # queue is a GET that does not commit on an error, so a flush is rolled
        # back on close and the mark never lands — which is how a mute judge
        # stayed `valid`. The success path flushes because it runs mid-write
        # with a verdict still being assembled; a commit there persisted
        # scoring_source empty.
        db.commit()
        logger.warning("decider credential %s could not answer a live request: %s",
                       credential_id, detail[:200])
        return True
    except Exception:  # noqa: BLE001 — recording a failure must not become one
        db.rollback()
        logger.exception("decider failure: could not record state on %s", credential_id)
        return False


def note_decide_success(db: Session, credential_id: str) -> bool:
    """Restore a row this path marked after a later `decide()` answers (GRPH-995).

    `note_decide_failure` is one-way without this: a single timeout becomes a permanent
    `unreachable`. The deployment default is still called (S2) so a later answer can
    restore it here. A project pointer is routed off (`usable` is False), so this
    path never runs for that case — `credential_retry.due` revisits the runtime-fail
    mark instead. Only a `last_error` this path wrote (prefix `_DECIDE_FAIL_PREFIX`)
    is ours to clear — a probe-unreachable row is a different fact, and restoring it
    because one call succeeded would hide a host that still cannot be listed.

    Never raises: called on the success path of a memory write, where the verdict is
    the fact that matters. An empty id is a no-op, same as `note_decide_failure`.

    Flush, do not commit: the caller still holds the shard in this session. A commit
    here would persist a half-written verdict (scoring_source empty).
    """
    if not credential_id:
        return False
    try:
        cred = db.get(Credential, credential_id)
        if cred is None:
            return False
        if not (cred.last_error or "").startswith(_DECIDE_FAIL_PREFIX):
            return False
        cred.state = "valid"
        cred.last_error = ""
        db.flush()
        return True
    except Exception:  # noqa: BLE001 — restoring must not become a write-path failure
        logger.exception("decider success: could not restore state on %s", credential_id)
        return False


def decider_health(db: Session, project_id: str) -> dict:
    """Can this project's decider answer? (GRPH-995)

    `configured` and `usable` are separate facts and collapsing them is the defect this
    exists to prevent: the deployment default is returned even when unreachable (the S2
    asymmetry), so a resolution that succeeded says nothing about whether adjudication is
    happening. `configured and not usable` is the falling-back case.

    Reads only. Safe on a request path — resolution builds an adapter but makes no call.

    Resolution is guarded for the same reason `_resolved_decider` guards it: this feeds the
    page that reports a broken judge, and a 500 there renders as NO banner, which is the
    absence reading as a clean result one level up. An unresolvable decider reports
    `configured: False` and lets the caller fall through to the next rung, which says so.
    """
    try:
        resolved = resolve_decider(db, project_id)
    except Exception:  # noqa: BLE001 — a broken pointer must not break the page reporting it
        logger.exception("decider health: resolution failed for project %s", project_id)
        return {
            "configured": False, "usable": False, "credential_id": "", "label": "",
            "state": "", "last_error": "", "source": "unresolved", "fell_back_from": "",
        }
    cred = db.get(Credential, resolved.credential_id) if resolved.credential_id else None
    return {
        "configured": cred is not None,
        "usable": usable(cred),
        "credential_id": resolved.credential_id,
        "label": (cred.label or cred.id) if cred is not None else "",
        "state": cred.state if cred is not None else "",
        "last_error": cred.last_error if cred is not None else "",
        "source": resolved.source,
        "fell_back_from": resolved.fell_back_from,
    }


def _fallback_for(db: Session, scope: str, primary_id: str):
    """The scope's fallback credential, if it is usable and is not the one that just resolved.

    Three refusals, each with its own reason:

    - **not set** — failover is opt-in; absent means errors surface unchanged (S3).
    - **the same credential** — falling over to the credential that just failed spends a
      second call to be told the same thing.
    - **not usable** — an `unreachable` fallback is SKIPPED rather than probed on the request
      path. A synchronous probe there would put an unbounded network call inside a
      user-facing request to rescue a configuration the operator already broke.
    """
    row = db.get(DeploymentConfig, scope or "")
    fallback_id = row.fallback_credential_id if row else None
    if not fallback_id or fallback_id == primary_id:
        return None
    cred = credential_in_scope(db, fallback_id, scope)
    return cred if usable(cred) else None


def _default_for(db: Session, scope: str, primary_id: str):
    """The scope's default credential as a failover rung, if usable and not the primary.

    The owner's rule (GRPH-3326): a model that stops answering falls to the designated
    default BEFORE the marked fallback. An unusable default is skipped without a call,
    same as the fallback. `resolve_chat` does the same when the default is the credential
    it would have returned: a usable fallback is used instead, and the no-fallback case
    still returns the unreachable default so a broken one stays visible.
    """
    row = db.get(DeploymentConfig, scope or "")
    default_id = row.default_credential_id if row else None
    if not default_id or default_id == primary_id:
        return None
    cred = credential_in_scope(db, default_id, scope)
    return cred if usable(cred) else None


def _from_credential(cred: Credential, source: str, model_override: str = "",
                     *, fell_back_from: str = "", db: Session | None = None,
                     scope: str = "", project_id: str = "") -> Resolved:
    """Build the adapter from a credential row, honouring a project's model override.

    The override reaches `build_chat` and not just the returned `model` field. Reporting an
    override that the adapter did not receive would be worse than not having the feature: the
    UI would show the cheap model, the bill would show the expensive one, and nothing in
    between would disagree.
    """
    model = model_override or cred.model
    # project_id binds span attribution (GRPH-225) at construction — the resolution
    # that answered "which provider for THIS project" is the authority on that field.
    chat = providers.build_chat(
        cred.kind, base_url=cred.base_url,
        api_key=secrets.decrypt(cred.api_key), model=model, project_id=project_id,
    )

    # Wrapped when a usable default or fallback exists (GRPH-3326): the chain is the chosen
    # model, then the scope default, then the marked fallback. A deployment with neither gets
    # exactly the object it got before — its provider errors surface unchanged.
    middle = _default_for(db, scope, cred.id) if db is not None else None
    second = _fallback_for(db, scope, cred.id) if db is not None else None
    if middle is not None or second is not None:
        chat = failover.FailoverChat(
            primary=chat, primary_id=cred.id,
            default=providers.build_chat(
                middle.kind, base_url=middle.base_url,
                api_key=secrets.decrypt(middle.api_key), model=middle.model,
                project_id=project_id,
            ) if middle is not None else None,
            default_id=middle.id if middle is not None else "",
            fallback=providers.build_chat(
                second.kind, base_url=second.base_url,
                api_key=secrets.decrypt(second.api_key), model=second.model,
                project_id=project_id,
            ) if second is not None else None,
            fallback_id=second.id if second is not None else "",
            primary_provider=cred.kind,
            default_provider=middle.kind if middle is not None else "",
            fallback_provider=second.kind if second is not None else "",
        )

    return Resolved(
        provider_id=cred.kind,
        chat=chat,
        model=model,
        credential_id=cred.id,
        source=source,
        fell_back_from=fell_back_from,
    )


def _scorer_loader(db: Session | None):
    """Read a stored tier scorer by name as a plain dict (GRPH-P107 D2)."""
    def load(name: str) -> dict | None:
        row = db.get(TierScorer, name) if db is not None else None
        if row is None:
            return None
        return {"feature_names": row.feature_names, "means": row.means, "scales": row.scales,
                "coefficients": row.coefficients, "intercept": row.intercept}
    return load


def check_decider_credential(cred: Credential, role: str) -> None:
    """Refuse a credential that cannot serve this decider role: it must serve `decide`, and a
    `tier_scorer` serves `delegation.tier` only (GRPH-P107 D1)."""
    if not provider_registry.serves_decide(cred.kind):
        raise ValueError(
            f"{cred.id} is a {cred.kind} credential, which does not serve the decider role")
    if cred.kind == "tier_scorer" and role != "delegation.tier":
        raise ValueError(
            f"{cred.id} is a tier_scorer credential, which serves only the delegation.tier "
            f"role, not {role}")


def _from_decider_credential(cred: Credential, source: str, *,
                             fell_back_from: str = "",
                             project_id: str = "",
                             role_config: dict | None = None,
                             head: str = "", db: Session | None = None) -> Resolved:
    """Build a Decider adapter from a credential. `chat` is None — a systemone
    credential is not a chat model, and routing it through `build_chat` would
    silently construct a StubChat (PRD-45 D4). `head` is a role pointer's named head
    (GRPH-P105 D1); unset, the credential's own model is the head."""
    model = head or cred.model
    decider = providers.build_decider(
        cred.kind, base_url=cred.base_url,
        api_key=secrets.decrypt(cred.api_key), model=model, project_id=project_id,
        loader=_scorer_loader(db) if cred.kind == "tier_scorer" else None,
    )
    return Resolved(
        provider_id=cred.kind,
        chat=None,
        model=model,
        credential_id=cred.id,
        source=source,
        fell_back_from=fell_back_from,
        decider=decider,
        role_config=role_config or None,
    )


# Named tasks that may point at their own credential (GRPH-316). Unset = inherit
# the project's chat pointer. A dedicated judge model is this set, not a new env
# var — evals.py already deferred here.
CHAT_ROLES = (
    "grill.converse",
    "grill.classify",
    "memory.judge",
    "assistant",
    "spec.critique",
)

# Named tasks that may point at a decider credential (PRD-45 S2 / D4). Unset = inherit
# the project's decider pointer. `none` as the credential_id means this project does
# not use a decider (grill on D5) — it falls to the chat judge, then similarity.
DECIDER_ROLES = (
    "memory.decide",
)
#: Chat roles never offered a `local_harness` credential (GRPH-P106 D7): a cold harness call
#: takes seconds, which makes streaming chat feel broken. The non-streaming roles (grading,
#: classification, digests, extraction, memory adjudication) may point at one.
HARNESS_EXCLUDED_ROLES = ("assistant",)
#: The three jobs a decider can be asked (GRPH-P105 D1). Each has its own pointer, stored in
#: `Project.decider_roles` / `DeploymentConfig.decider_roles` — not in `chat_roles`, because
#: `grill.classify` is also a chat role name. `memory.decide` additionally reads the legacy
#: `chat_roles["memory.decide"]` and the project/scope decider pointers, unchanged.
DECIDER_JOBS = ("memory.decide", "grill.classify", "delegation.tier")
MEMORY_DECIDE = "memory.decide"
#: Stored on `chat_roles["memory.decide"].credential_id` to disable the decider for
#: one project without clearing the deployment default.
DECIDER_ROLE_NONE = "none"


@dataclass(frozen=True)
class _ChatTarget:
    source: str
    credential: Credential | None = None
    model: str = ""
    fell_back_from: str = ""
    #: Why the project's own pointer was passed over, for the warning `resolve_chat` logs.
    #: Empty when the project set no pointer, or its pointer answered.
    pointer_problem: str = ""


def _chat_target(db: Session, project_id: str) -> _ChatTarget:
    """Select the primary model without decrypting keys or constructing adapters on reads.

    Offline outranks every pointer (GRPH-3320). Otherwise the first usable project, default
    or fallback credential in scope (GRPH-3326). With no usable credential, keep an
    unreachable default visible or use the stub.
    """
    # STEP 0 IS GONE (PRD-25 S6). The project's legacy `providers` blob used to be consulted
    # first, so that S1-S5 could ship without moving anyone's configuration. GRPH-512 migrated
    # every entry into a credential row, and the step died with the data it read: a resolution
    # branch that outlives its data is a branch nothing exercises.
    #
    # The blob itself is still on disk, deliberately. The grill amended "delete it in the same
    # transaction" to "leave it as a read-only vestige", because deleting the only copy of the
    # old configuration in the same breath as writing the new one is what makes a bad migration
    # unrecoverable. Resolution never reads it; the boot migration still does — guarded by
    # `credential_migrated` so a pointer an operator cleared is not re-pointed from here.
    project = db.get(Project, project_id)
    if setup_svc.offline_in_effect(project.setup_decisions if project is not None else None):
        # Before any pointer, the default and the fallback: an Offline project never enters
        # the failover chain (GRPH-3320, GRPH-3326).
        return _ChatTarget("offline")

    scope = scope_for(db, project_id)
    pointer = getattr(project, "credential_id", None) if project is not None else None
    cred = credential_in_scope(db, pointer, scope)
    if usable(cred):
        return _ChatTarget("project", cred,
                           getattr(project, "model_override", "") or cred.model)

    # The project asked for something it is not getting. `fell_back_from` carries that the
    # whole way down, so every outcome below reports the substitution rather than looking
    # like an ordinary resolution (GRPH-525).
    wanted = pointer or ""
    problem = ""
    if wanted:
        problem = ("is unreachable" if cred is not None
                   else "does not resolve in this scope")

    row = db.get(DeploymentConfig, scope)
    default = credential_in_scope(db, row.default_credential_id if row else None, scope)
    # Reached with no project pointer and with an unreachable one — both have already
    # fallen out of the project credential above. A usable default is the next credential.
    # An unreachable default is still returned when no usable fallback is set: nothing
    # would sit below it but the stub, and skipping it would hide a broken default
    # (`test_the_default_is_NOT_fallen_past_when_unreachable`). A usable fallback does
    # sit below it, so the default is not promoted to primary and is not called (GRPH-3326).
    if usable(default):
        return _ChatTarget("deployment", default, default.model, wanted, problem)
    default_id = default.id if default is not None else ""
    fallback = _fallback_for(db, scope, default_id)
    if fallback is not None:
        return _ChatTarget("fallback", fallback, fallback.model,
                           wanted or default_id, problem)
    if default is not None:
        return _ChatTarget("deployment", default, default.model, wanted, problem)

    # Nothing resolved. `dangling` when a pointer was SET and did not survive — the operator
    # has something to fix, and it is not the same situation as never having configured one.
    return _ChatTarget("dangling" if pointer else "stub", fell_back_from=wanted,
                       pointer_problem=problem)


def chat_reading(db: Session, project_id: str) -> dict | None:
    """The primary chat model for Settings and Quick start, with no credential secrets."""
    target = _chat_target(db, project_id)
    cred = target.credential
    if cred is None:
        return None
    return {"source": target.source, "id": cred.id, "label": cred.label or "",
            "kind": cred.kind, "model": target.model}


def resolve_chat(db: Session, project_id: str) -> Resolved:
    """Offline outranks every pointer (GRPH-3320). Otherwise choose the first usable project,
    default or fallback credential in scope (GRPH-3326).

    With no usable credential, keep an unreachable default visible or use the stub.
    """
    target = _chat_target(db, project_id)
    if target.pointer_problem:
        logger.warning(
            "project %s asked for credential %s, which %s; falling back",
            project_id, target.fell_back_from, target.pointer_problem,
        )
    if target.credential is None:
        # Return before building a FailoverChat, even when the scope has a default or a
        # fallback: an Offline project makes no model call at all.
        return Resolved(provider_id="stub", source=target.source,
                        chat=providers.build_chat("stub", project_id=project_id),
                        fell_back_from=target.fell_back_from)
    return _from_credential(target.credential, target.source, target.model,
                            fell_back_from=target.fell_back_from, db=db,
                            scope=scope_for(db, project_id), project_id=project_id)


def resolve_role(db: Session, project_id: str, role: str) -> Resolved:
    """Chat resolution for one named task (GRPH-316).

    Unset inherits `resolve_chat` exactly — anyone who does not care keeps one
    setting. A role that names an UNREACHABLE credential follows the owner's rule
    (GRPH-3326): the scope default, then the marked fallback, reporting
    `fell_back_from`. A role that names a credential which does not exist in scope
    is a configuration mistake, not an unresponsive model, and stays
    `role_unusable` (stub) — the GRPH-316 choice.
    """
    if role not in CHAT_ROLES:
        raise ValueError(f"unknown chat role {role!r}; known: {', '.join(CHAT_ROLES)}")
    project = db.get(Project, project_id)
    if setup_svc.offline_in_effect(project.setup_decisions if project is not None else None):
        # Before the role's own pointer is read: a per-task model set before Offline was
        # chosen is not called either (GRPH-3320).
        return resolve_chat(db, project_id)
    spec = ((project.chat_roles or {}).get(role) if project is not None else None) or {}
    if not isinstance(spec, dict):
        spec = {}
    cred_id = (spec.get("credential_id") or "") or None
    model_over = spec.get("model_override") or ""
    if not cred_id and not model_over:
        return resolve_chat(db, project_id)

    scope = scope_for(db, project_id)
    if cred_id:
        cred = credential_in_scope(db, cred_id, scope)
        harness_refused = (cred is not None and role in HARNESS_EXCLUDED_ROLES
                           and provider_registry.is_local_harness(cred.kind))
        if usable(cred) and not harness_refused:
            model = model_over or (project.model_override if project is not None else "")
            return _from_credential(cred, "role", model,
                                    db=db, scope=scope, project_id=project_id)
        if cred is not None and not harness_refused:
            # An unreachable model falls to the default, then the fallback (GRPH-3326).
            # A credential absent from scope — or a harness pointer D7 refuses — is a
            # configuration mistake and stays role_unusable below.
            row = db.get(DeploymentConfig, scope)
            default = credential_in_scope(db, row.default_credential_id if row else None, scope)
            if usable(default):
                return _from_credential(default, "deployment", fell_back_from=cred_id,
                                        db=db, scope=scope, project_id=project_id)
            fallback = _fallback_for(db, scope, cred_id)
            if fallback is not None:
                return _from_credential(fallback, "deployment", fell_back_from=cred_id,
                                        db=db, scope=scope, project_id=project_id)
        return Resolved(
            provider_id="stub",
            chat=providers.build_chat("stub", project_id=project_id),
            source="role_unusable",
            fell_back_from=cred_id,
        )

    # Model-only override on the inherited credential.
    inherited = resolve_chat(db, project_id)
    if inherited.credential_id:
        cred = credential_in_scope(db, inherited.credential_id, scope)
        if usable(cred):
            return _from_credential(cred, inherited.source, model_over,
                                    fell_back_from=inherited.fell_back_from,
                                    db=db, scope=scope, project_id=project_id)
    return inherited


def set_project_roles(db: Session, project_id: str, roles: dict) -> Project:
    """Replace the project's per-task map. Unknown roles and foreign credentials refuse.

    Sending `{}` clears every override (inherit). Sending `{role: {}}` or `{role: null}`
    clears that one role. A credential_id must be in the project's scope.

    While Offline is in effect a NEW per-task model is refused with a message naming
    Offline (GRPH-3336) — it would be stored and silently never called. Clearing a role,
    `none`, and an unchanged pointer carried in the map are all still allowed.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    if not isinstance(roles, dict):
        raise ValueError("chat_roles must be an object")
    cleaned: dict = {}
    scope = scope_for(db, project_id)
    offline = setup_svc.offline_in_effect(project.setup_decisions)
    stored = project.chat_roles or {}
    known = set(CHAT_ROLES) | set(DECIDER_ROLES)
    for name, spec in roles.items():
        if name not in known:
            raise ValueError(f"unknown chat role {name!r}; known: {', '.join(sorted(known))}")
        if spec is None or spec == {}:
            continue
        if not isinstance(spec, dict):
            raise ValueError(f"chat role {name!r} must be an object")
        cred_id = spec.get("credential_id") or None
        model_over = spec.get("model_override") or ""
        if cred_id == DECIDER_ROLE_NONE:
            if name not in DECIDER_ROLES:
                raise ValueError(f"{DECIDER_ROLE_NONE!r} is only valid on a decider role")
            cleaned[name] = {"credential_id": DECIDER_ROLE_NONE}
            continue
        if cred_id:
            cred = credential_in_scope(db, cred_id, scope)
            if cred is None:
                raise LookupError(cred_id)
            if name in DECIDER_ROLES or cred.kind == "tier_scorer":
                check_decider_credential(cred, name)
            if name in HARNESS_EXCLUDED_ROLES and provider_registry.is_local_harness(cred.kind):
                raise ValueError(
                    f"{cred_id} is a local harness credential, which the {name} role is "
                    "never offered (a cold harness call is too slow for streaming chat)"
                )
        if not cred_id and not model_over:
            continue
        entry: dict = {}
        if cred_id:
            entry["credential_id"] = cred_id
        if model_over:
            entry["model_override"] = str(model_over)
        if offline:
            # A NEW model pointer would be stored and silently never called (GRPH-3336).
            # An unchanged pointer carried in the full map is not a new choice, so it passes.
            prior = stored.get(name) or {}
            if (entry.get("credential_id") != prior.get("credential_id")
                    or entry.get("model_override", "") != (prior.get("model_override") or "")):
                raise ValueError(
                    f"Offline is in effect for this project; the {name} model would not be "
                    "called. Choose a model in Setup to turn Offline off first."
                )
        cleaned[name] = entry
    project.chat_roles = cleaned
    db.commit()
    db.refresh(project)
    return project


#: Calibration fields a role pointer may carry (GRPH-P105 D4), copied onto
#: `Resolved.role_config` and onto every stored answer read under them.
_CALIBRATION_KEYS = ("thresholds", "abstain_band", "gate_passed", "calibrated_head",
                     "cheap_model")


def _role_config(spec: dict) -> dict:
    """The calibration a role pointer carries: thresholds, abstain band, gate, if any."""
    return {k: spec[k] for k in _CALIBRATION_KEYS if spec.get(k) is not None}


def decider_gate_passed(resolved: Resolved | None) -> bool:
    """Has this job's head passed its gate (GRPH-P105 D4)?

    True only when a decider resolved, its pointer records `gate_passed`, AND the head it was
    calibrated on is the head it now names — a head change re-opens the gate. A pointer with
    no calibration has not passed: the job runs as it does without a decider (G5).
    """
    if resolved is None or resolved.decider is None:
        return False
    cfg = resolved.role_config or {}
    return bool(cfg.get("gate_passed")) and (cfg.get("calibrated_head") or "") == (
        resolved.model or "")


def _decider_role_spec(project: Project | None, role: str = MEMORY_DECIDE) -> dict:
    """The decider override for `role` on a project, or {}.

    `memory.decide` is read from `decider_roles` first, then from the legacy
    `chat_roles["memory.decide"]` — a project with only the old pointer behaves as before.
    """
    if project is None:
        return {}
    spec = (getattr(project, "decider_roles", None) or {}).get(role) or {}
    if isinstance(spec, dict) and spec:
        return spec
    if role == MEMORY_DECIDE:
        legacy = (project.chat_roles or {}).get(MEMORY_DECIDE) or {}
        return legacy if isinstance(legacy, dict) else {}
    return {}


def _no_decider(source: str = "none", fell_back_from: str = "") -> Resolved:
    return Resolved(provider_id="", chat=None, source=source, fell_back_from=fell_back_from)


def _resolve_role_spec(db: Session, spec: dict, scope: str, source: str,
                       project_id: str, *, offline: bool = False) -> Resolved | None:
    """One role pointer. None when the spec names nothing (keep looking); otherwise the
    answer: `none` disables, a usable decider credential wins, an unusable one is named.

    Under Offline a model credential is not called (GRPH-3336); a `tier_scorer` is
    arithmetic inside the server, sends no text anywhere, and still resolves."""
    cred_id = (spec.get("credential_id") or "") or None
    if not cred_id:
        return None
    if cred_id == DECIDER_ROLE_NONE:
        return _no_decider()
    cred = credential_in_scope(db, cred_id, scope)
    if usable(cred) and provider_registry.serves_decide(cred.kind):
        if offline and cred.kind != "tier_scorer":
            return _no_decider("offline")
        return _from_decider_credential(cred, source, project_id=project_id,
                                        role_config=_role_config(spec),
                                        head=str(spec.get("head") or ""), db=db)
    return _no_decider("role_unusable", cred_id)


def resolve_decider(db: Session, project_id: str, role: str = MEMORY_DECIDE) -> Resolved:
    """Which decider provider a project gets for one job (PRD-45 S2 / D4, GRPH-P105 S1).

    ```
    0. the project's `role` pointer: `none` disables; a named credential wins
    1. memory.decide only: the project's `decider_credential_id`
    2. the org's `role` pointer (the scope's `decider_roles`)
    3. memory.decide only: the scope's default decider credential
    4. the platform's `role` pointer
    5. None (no decider; caller degrades to similarity, the chat judge or today's rule)
    ```

    Each role resolves independently; a role with no pointer has no decider. Unlike chat,
    there is no stub fallback. The caller checks `resolved.decider`.

    Offline outranks every pointer for `memory.decide` and `grill.classify` (GRPH-3336):
    they take the no-decider path. `delegation.tier` still resolves a `tier_scorer` — that
    is arithmetic inside the server — but not a model credential.
    """
    if role not in DECIDER_JOBS:
        raise ValueError(f"unknown decider role {role!r}; known: {', '.join(DECIDER_JOBS)}")
    scope = scope_for(db, project_id)
    project = db.get(Project, project_id)
    offline = setup_svc.offline_in_effect(project.setup_decisions if project is not None else None)
    if offline and role != TIER_JOB:
        return _no_decider("offline")

    hit = _resolve_role_spec(db, _decider_role_spec(project, role), scope, "role", project_id,
                             offline=offline)
    if hit is not None:
        return hit

    wanted = ""
    if role == MEMORY_DECIDE:
        pointer = getattr(project, "decider_credential_id", None) if project is not None else None
        cred = credential_in_scope(db, pointer, scope)
        if usable(cred) and provider_registry.serves_decide(cred.kind):
            return _from_decider_credential(cred, "project", project_id=project_id, db=db)
        # The project asked for something it is not getting.
        wanted = pointer or ""
        if wanted:
            why = ("is unreachable" if cred is not None
                   else "does not resolve in this scope")
            logger.warning(
                "project %s asked for decider credential %s, which %s; no decider available",
                project_id, wanted, why,
            )

    # Org, then platform. Self-hosted has one scope (""), so there is one pass.
    row = db.get(DeploymentConfig, scope)
    hit = _resolve_role_spec(
        db, ((getattr(row, "decider_roles", None) or {}).get(role) or {}) if row else {},
        scope, "org" if scope else "platform", project_id, offline=offline)
    if hit is not None:
        return hit

    if role == MEMORY_DECIDE:
        default = credential_in_scope(db, row.decider_credential_id if row else None, scope)
        # **An unreachable DEFAULT is still returned** — deliberately asymmetric with the
        # project credential above. There is nothing below the default but None, so
        # routing around it would hide a broken default forever; a project credential has
        # somewhere to fall to, so it falls.
        if default is not None:
            return _from_decider_credential(default, "deployment", fell_back_from=wanted,
                                            project_id=project_id, db=db)

    if scope:
        plat = db.get(DeploymentConfig, "")
        hit = _resolve_role_spec(
            db, ((getattr(plat, "decider_roles", None) or {}).get(role) or {}) if plat else {},
            "", "platform", project_id, offline=offline)
        if hit is not None:
            return hit

    # No decider resolved. Return None-like Resolved so the caller can check.
    pointer = getattr(project, "decider_credential_id", None) if (
        project is not None and role == MEMORY_DECIDE) else None
    return _no_decider("dangling" if pointer else "none", wanted)


def _clean_role_spec(role: str, spec: dict) -> dict:
    """Validate one role pointer: credential, thresholds in [0, 1], an abstain band."""
    if not isinstance(spec, dict):
        raise ValueError(f"decider role {role!r} must be an object")
    out: dict = {}
    cred_id = spec.get("credential_id") or None
    if cred_id:
        out["credential_id"] = str(cred_id)
    thresholds = spec.get("thresholds")
    if thresholds:
        if not isinstance(thresholds, dict):
            raise ValueError(f"{role} thresholds must be an object of numbers")
        for k, v in thresholds.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
                raise ValueError(f"{role} threshold {k!r} must be a number between 0 and 1")
        out["thresholds"] = {str(k): float(v) for k, v in thresholds.items()}
    band = spec.get("abstain_band")
    if band is not None:
        ok = (isinstance(band, (list, tuple)) and len(band) == 2
              and all(isinstance(b, (int, float)) and not isinstance(b, bool) for b in band)
              and 0 <= band[0] <= band[1] <= 1)
        if not ok:
            raise ValueError(f"{role} abstain_band must be [low, high] with 0 <= low <= high <= 1")
        out["abstain_band"] = [float(band[0]), float(band[1])]
    for key in ("head", "calibrated_head", "cheap_model"):
        val = spec.get(key)
        if val is None or val == "":
            continue
        if not isinstance(val, str):
            raise ValueError(f"{role} {key} must be a string")
        out[key] = val
    if "cheap_model" in out and role != "delegation.tier":
        raise ValueError("cheap_model is only recorded on the delegation.tier role")
    gate = spec.get("gate_passed")
    if gate is not None:
        if not isinstance(gate, bool):
            raise ValueError(f"{role} gate_passed must be true or false")
        out["gate_passed"] = gate
    unknown = set(spec) - {"credential_id", "head", *_CALIBRATION_KEYS}
    if unknown:
        raise ValueError(f"{role} has unknown fields: {', '.join(sorted(unknown))}")
    return out


def _clean_decider_roles(db: Session, scope: str, roles: dict) -> dict:
    if not isinstance(roles, dict):
        raise ValueError("decider roles must be an object")
    cleaned: dict = {}
    for role, spec in roles.items():
        if role not in DECIDER_JOBS:
            raise ValueError(f"unknown decider role {role!r}; known: {', '.join(DECIDER_JOBS)}")
        if spec is None or spec == {}:
            continue
        entry = _clean_role_spec(role, spec)
        cred_id = entry.get("credential_id")
        if cred_id and cred_id != DECIDER_ROLE_NONE:
            cred = credential_in_scope(db, cred_id, scope)
            if cred is None:
                raise LookupError(cred_id)
            check_decider_credential(cred, role)
        if entry:
            cleaned[role] = entry
    return cleaned


def set_project_decider_roles(db: Session, project_id: str, roles: dict) -> Project:
    """Replace the project's per-job decider pointers. `{}` clears them (inherit).

    While Offline is in effect a NEW model pointer is refused with a message naming
    Offline (GRPH-3336) — it would be stored and silently never called. The model is
    `head or cred.model` (`_from_decider_credential`), so a changed head on the same
    credential is a new choice too. A `tier_scorer` pointer is arithmetic inside the
    server and stays allowed, and a pointer already stored is carried, not re-chosen
    (so pointing a scorer keeps the other roles)."""
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    scope = scope_for(db, project_id)
    cleaned = _clean_decider_roles(db, scope, roles)
    if setup_svc.offline_in_effect(project.setup_decisions):
        stored = getattr(project, "decider_roles", None) or {}
        for role, entry in cleaned.items():
            cred_id = entry.get("credential_id") or ""
            if not cred_id or cred_id == DECIDER_ROLE_NONE:
                continue
            cred = credential_in_scope(db, cred_id, scope)
            if cred is not None and cred.kind == "tier_scorer":
                continue
            prior = stored.get(role) or {}
            cred_model = cred.model if cred is not None else ""
            # Same credential and same effective model is the stored pointer, not a new choice.
            if ((prior.get("credential_id") or "") == cred_id
                    and ((prior.get("head") or "") or cred_model)
                    == ((entry.get("head") or "") or cred_model)):
                continue
            raise ValueError(
                f"Offline is in effect for this project; the {role} decider model would "
                "not be called. Choose a model in Setup to turn Offline off first."
            )
    project.decider_roles = cleaned
    db.commit()
    db.refresh(project)
    return project


def set_scope_decider_roles(db: Session, scope: str, roles: dict) -> DeploymentConfig:
    """Replace a scope's (org or platform) per-job decider pointers."""
    cleaned = _clean_decider_roles(db, scope or "", roles)
    row, _ = single_row.get_or_insert(db, DeploymentConfig, {"scope": scope or ""})
    row.decider_roles = cleaned
    db.commit()
    db.refresh(row)
    return row


def decider_roles_view(db: Session, project_id: str) -> list[dict]:
    """Every decider job's pointer and what it resolves to, for one project (GRPH-P105 S1).

    Per role: the pointer stored at project, org and platform level (`None` where unset),
    and the resolution — source, credential, head and whether its gate has passed. A role
    with no pointer reads `source: "none"` and `head: ""`: it has no decider.
    """
    scope = scope_for(db, project_id)
    project = db.get(Project, project_id)
    org_row = db.get(DeploymentConfig, scope) if scope else None
    plat_row = db.get(DeploymentConfig, "")
    out = []
    for role in DECIDER_JOBS:
        resolved = resolve_decider(db, project_id, role)
        out.append({
            "role": role,
            "project": (getattr(project, "decider_roles", None) or {}).get(role),
            "org": (getattr(org_row, "decider_roles", None) or {}).get(role) if scope else None,
            "platform": (getattr(plat_row, "decider_roles", None) or {}).get(role),
            "source": resolved.source,
            "credential_id": resolved.credential_id,
            "head": resolved.model if resolved.decider is not None else "",
            "gate_passed": decider_gate_passed(resolved),
            "calibration": dict(resolved.role_config or {}),
        })
    return out


def tier_scorers_view(db: Session) -> list[dict]:
    """Stored tier scorers a `delegation.tier` pointer can name (GRPH-P107 S3): name, the
    held-out-month AUC and whether its gate passed (`s0.pass`), newest first."""
    rows = db.scalars(select(TierScorer).order_by(TierScorer.created_at.desc())).all()
    out = []
    for r in rows:
        s0 = r.s0 or {}
        auc = (s0.get("metrics") or {}).get("auc")
        out.append({"name": r.name, "job": r.job, "auc": auc,
                    "gate_passed": bool(s0.get("pass")),
                    "cheap_model": r.cheap_model or "",
                    "created_at": r.created_at.isoformat() if r.created_at else None})
    return out


TIER_JOB = "delegation.tier"


def tier_cheap_models(db: Session, project_id: str) -> list[str]:
    """The project's tier-map cheap cells as `harness:model` — the set `_decider_tier` checks a
    scorer's `cheap_model` against. A scorer pinned outside it is inert (GRPH-2306)."""
    from app.services import delegation as delegation_svc

    try:
        return sorted(delegation_svc._cheap_models(db, project_id))
    except Exception:  # noqa: BLE001 — a view must not fail on an unreadable tier map
        logger.exception("tier map unreadable for %s", project_id)
        return []


def tier_scorer_pointer(row: TierScorer) -> dict:
    """The `delegation.tier` pointer calibration a stored scorer carries in its `s0` (GRPH-2306):
    head, thresholds, abstain band, gate and cheap model — nothing typed by a person.

    Refuses a scorer whose gate did not pass, or whose `s0` lacks the numbers."""
    s0 = row.s0 or {}
    if not s0.get("pass"):
        raise ValueError(f"{row.name} did not pass its gate; it cannot be pointed at")
    accept, reject = s0.get("accept_threshold"), s0.get("reject_threshold")
    band = s0.get("abstain_band")
    if accept is None or reject is None or not band or None in band:
        raise ValueError(f"{row.name} has no stored thresholds or abstain band in s0")
    return {"head": row.name, "calibrated_head": row.name,
            "thresholds": {"accept": accept, "reject": reject},
            "abstain_band": [band[0], band[1]], "gate_passed": True,
            "cheap_model": row.cheap_model or s0.get("cheap_adapter_model") or ""}


def use_tier_scorer(db: Session, project_id: str, name: str) -> Project:
    """Point the project's `delegation.tier` role at stored scorer `name` (GRPH-2306).

    Reuses the scope's `tier_scorer` credential, creating one if there is none, and writes the
    pointer from the scorer's `s0`. Other roles' pointers are left as they are."""
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    row = db.get(TierScorer, name)
    if row is None:
        raise LookupError(name)
    spec = tier_scorer_pointer(row)
    scope = scope_for(db, project_id)
    found = db.scalars(select(Credential).where(Credential.kind == "tier_scorer").order_by(
        Credential.created_at)).all()
    cred = next((c for c in found if (c.org_id or "") == scope and usable(c)), None)
    if cred is None:
        cred = create_credential(db, scope, kind="tier_scorer", label="Tier scorer", model=name)
    roles = dict(getattr(project, "decider_roles", None) or {})
    roles[TIER_JOB] = {"credential_id": cred.id, **spec}
    return set_project_decider_roles(db, project_id, roles)


def clear_tier_scorer(db: Session, project_id: str) -> Project:
    """Turn the project's `delegation.tier` pointer off (GRPH-2306): its other roles stay."""
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    roles = {k: v for k, v in (getattr(project, "decider_roles", None) or {}).items()
             if k != TIER_JOB}
    return set_project_decider_roles(db, project_id, roles)


# ---- The shared answer store (GRPH-P105 D5) ----------------------------------------------


def decider_state_hash(state) -> str:
    """A stable hash of the exact state a decider was asked about (GRPH-P105 D5)."""
    blob = state if isinstance(state, str) else json.dumps(state, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _answers_to_json(decision) -> dict:
    return {
        key: {"value": a.value, "probabilities": a.probabilities, "confidence": a.confidence}
        for key, a in decision.answers.items()
    }


def stored_decider_answer(db: Session, job: str, head: str, state) -> DeciderAnswer | None:
    return db.scalars(select(DeciderAnswer).where(
        DeciderAnswer.job == job, DeciderAnswer.head == (head or ""),
        DeciderAnswer.state_hash == decider_state_hash(state))).first()


def decide_stored(db: Session, resolved: Resolved, job: str, state, questions, *,
                  abstains=None) -> tuple[DeciderAnswer, bool]:
    """Ask the resolved decider once per (job, head, state). Returns `(row, reused)`.

    An identical state and head returns the stored row with no decider call; a changed state
    or head asks again. `abstains(answers_json) -> bool` marks an abstention, which is stored
    like any answer so it is not re-asked. A decider failure raises and stores nothing.
    Flushed, not committed: the caller owns the transaction. Two callers racing on the same
    key both asked; the loser's insert hits the unique key and it reads the winner's row.
    """
    if resolved is None or resolved.decider is None:
        raise ValueError("no decider resolved")
    head = resolved.model or ""
    row = stored_decider_answer(db, job, head, state)
    if row is not None:
        return row, True
    decision = resolved.decider.decide(state=state, questions=questions)
    answers = _answers_to_json(decision)
    row = DeciderAnswer(
        job=job, head=head, state_hash=decider_state_hash(state), answer=answers,
        abstained=bool(abstains(answers)) if abstains else False,
        calibration=dict(resolved.role_config or {}),
    )
    try:
        with db.begin_nested():
            db.add(row)
    except IntegrityError:
        winner = stored_decider_answer(db, job, head, state)
        if winner is None:
            raise
        return winner, True
    return row, False


def set_project_decider(db: Session, project_id: str, *,
                        decider_credential_id: str | None) -> Project:
    """Point one project at a decider credential.

    The credential must belong to the project's own scope AND must serve the decider role.
    An UNPROVEN credential is refused (same gate as set_scope_defaults). While Offline is
    in effect a NEW decider model is refused naming Offline (GRPH-3336); clearing is allowed.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    if decider_credential_id is None:
        project.decider_credential_id = None
    else:
        cred = credential_in_scope(db, decider_credential_id, (project.org_id or ""))
        if cred is None:
            raise LookupError(decider_credential_id)
        if not provider_registry.serves_decide(cred.kind):
            raise ValueError(
                f"{decider_credential_id} is a {cred.kind} credential, which does not serve "
                "the decider role. A decider credential must have serves containing 'decide'."
            )
        check_decider_credential(cred, MEMORY_DECIDE)
        if cred.state == UNPROVEN:
            raise ValueError(
                f"{decider_credential_id} has never been validated, so it cannot be the "
                "decider. Use Test connection, or correct and resave it, first."
            )
        if (setup_svc.offline_in_effect(project.setup_decisions)
                and project.decider_credential_id != decider_credential_id):
            raise ValueError(
                "Offline is in effect for this project; the memory.decide decider model "
                "would not be called. Choose a model in Setup to turn Offline off first."
            )
        project.decider_credential_id = decider_credential_id
    db.commit()
    db.refresh(project)
    return project


def chat_model_for(db: Session, project_id: str) -> ChatModel:
    return resolve_chat(db, project_id).chat


def extractor_for(db: Session, project_id: str) -> Extractor:
    """Lesson extraction resolves exactly like chat (GRPH-3309), and fails over like it too
    (GRPH-3337).

    This used to build from the legacy per-project blob through `_chat_params`, so a
    project whose model lives on a credential had its lessons written by whatever that
    blob held — the deployment default — while every other call ran on the credential.
    Two large models resident at once on a host that could only hold one. Use the
    credential and model selected by `resolve_chat`. A stub result ends resolution
    even when a default exists. Offline resolves to the stub before any pointer (GRPH-3320).

    The resolved extractor is wrapped in the same credential chain chat gets (GRPH-3326):
    a retryable failure of the chosen model is answered by the scope default, then by the
    marked fallback. A deployment with neither gets the bare extractor it had before, and a
    terminal failure on the first rung surfaces unchanged. Only the rung that answers is ever
    called, so two large local models are not loaded for one extraction unless the first one
    failed.
    """
    resolved = resolve_chat(db, project_id)
    scope = scope_for(db, project_id)
    cred = (credential_in_scope(db, resolved.credential_id, scope)
            if resolved.credential_id else None)
    if cred is None:
        return providers.build_extractor("stub", project_id=project_id)
    extractor = providers.build_extractor(
        cred.kind, base_url=cred.base_url, api_key=secrets.decrypt(cred.api_key),
        model=resolved.model, project_id=project_id)

    middle = _default_for(db, scope, cred.id)
    second = _fallback_for(db, scope, cred.id)
    if middle is not None or second is not None:
        extractor = failover.FailoverExtractor(
            primary=extractor, primary_id=cred.id,
            default=providers.build_extractor(
                middle.kind, base_url=middle.base_url,
                api_key=secrets.decrypt(middle.api_key), model=middle.model,
                project_id=project_id,
            ) if middle is not None else None,
            default_id=middle.id if middle is not None else "",
            fallback=providers.build_extractor(
                second.kind, base_url=second.base_url,
                api_key=secrets.decrypt(second.api_key), model=second.model,
                project_id=project_id,
            ) if second is not None else None,
            fallback_id=second.id if second is not None else "",
            primary_provider=cred.kind,
            default_provider=middle.kind if middle is not None else "",
            fallback_provider=second.kind if second is not None else "",
        )
    return extractor


# ---- Per-conversation model picker (AL-176) --------------------------------------------
# The assistant lets each thread pick its OWN provider (chat with Claude on one, Grok on
# another) independent of the project's single active chat provider — extends the
# per-project resolution above to an arbitrary configured provider.
def _provider_params_for(cfg: PlatformConfig, provider_id: str) -> tuple[str, str, str, str]:
    pconf = (cfg.providers or {}).get(provider_id, {})
    return (provider_id, pconf.get("base_url", ""), secrets.decrypt(pconf.get("api_key", "")),
            pconf.get("chat_model", ""))


def resolve_chat_for(db: Session, project_id: str, provider_id: str) -> tuple[str, ChatModel]:
    """(provider_id, chat model) for a SPECIFIC provider a thread chose — not the project's
    active one. An unconfigured / stub pick resolves to the offline stub. Offline in effect
    on the project outranks even a thread's stored pick (GRPH-3320): a thread created before
    the choice must not keep calling its model after it."""
    project = db.get(Project, project_id)
    if setup_svc.offline_in_effect(project.setup_decisions if project is not None else None):
        return "stub", providers.build_chat("stub", project_id=project_id)
    if provider_registry.is_local_harness(provider_id):
        # D7: the assistant is never offered the harness. A thread defaulted from a project
        # whose chat pointer is a harness runs on the offline stub, which its picker shows.
        return "stub", providers.build_chat("stub", project_id=project_id)
    provider, base_url, api_key, model = _provider_params_for(get_config(db, project_id), provider_id)
    return provider, providers.build_chat(provider, base_url=base_url, api_key=api_key,
                                          model=model, project_id=project_id)


def _is_configured(cfg: PlatformConfig, prov: dict) -> bool:
    """A provider is selectable for the assistant only if it's actually usable: the offline
    stub can't drive tool-calling; Ollama needs an endpoint; the rest need a key."""
    pconf = (cfg.providers or {}).get(prov["id"], {})
    if prov["kind"] == "stub":
        return False
    if prov["kind"] == "ollama":
        return bool(pconf.get("base_url") or prov.get("base_url"))
    return bool(pconf.get("api_key"))


def selectable_providers(db: Session, project_id: str) -> list[dict]:
    """The provider catalog for the assistant's model picker: each real provider with
    whether it's `configured` (selectable) and whether it's the project's `active` one.
    The UI disables unconfigured picks with a pointer to Settings."""
    cfg = get_config(db, project_id)
    out = []
    for prov in provider_registry.PROVIDERS:
        if prov["kind"] == "stub":
            continue  # the offline stub is never an assistant model
        chat_model = (cfg.providers or {}).get(prov["id"], {}).get("chat_model") or prov["chat_model"]
        # the models the picker offers: the registry's list, else just the default; a
        # user-configured custom model always stays selectable (prepended if not listed)
        models = list(prov.get("models") or ([prov["chat_model"]] if prov["chat_model"] else []))
        if chat_model and chat_model not in models:
            models = [chat_model, *models]
        out.append({
            "id": prov["id"], "label": prov["label"], "kind": prov["kind"],
            "chat_model": chat_model, "models": models,
            "configured": _is_configured(cfg, prov),
            "active": prov["id"] == cfg.active_chat_provider,
        })
    return out


_LLM_FIELDS = {
    "llm_mode", "local_base_url", "local_model", "cloud_provider", "cloud_model",
    "active_chat_provider", "providers",
}


class UnknownModel(ValueError):
    """A model name the provider says it does not have (GRPH-485)."""


def _check_models(provider_id: str, conf: dict, incoming: dict) -> None:
    """Refuse a model name the provider can be asked about and does not have.

    Checked HERE rather than at the call site, because a bad name saves cleanly and then
    fails at every consumer — and the consumers report it badly. The incident: a chat_model
    of `qwen3.6:35b-a3b-coding-mtp` (a tag the host did not have) broke every chat call for
    an hour while the PRD grill it took down reported "your answers are still outstanding".
    One edit from correct, and nothing said so.

    **Only a provider that answered can refuse anything.** `known_models` returns None for a
    provider with no listing endpoint and for one that could not be reached, and both mean
    unchecked. A network blip must not block a correct edit.
    """
    fields = {k: v for k, v in (("chat_model", incoming.get("chat_model")),
                                ("embed_model", incoming.get("embed_model"))) if v}
    if not fields:
        return
    known = probe.known_models(provider_id, conf.get("base_url") or "",
                               secrets.decrypt(conf.get("api_key") or "") or "")
    if not known:  # None (unchecked) or empty (nothing to check against)
        return
    for field, name in fields.items():
        if name not in known:
            close = sorted(k for k in known if name.split(":")[0] in k)[:3]
            hint = f" Did you mean: {', '.join(close)}?" if close else ""
            raise UnknownModel(
                f"{provider_id} has no model named {name!r}.{hint} "
                f"It offers {len(known)} models; refusing to save a name that would fail "
                "at every call rather than once, here."
            )


def update_config(db: Session, project_id: str, fields: dict) -> PlatformConfig:
    cfg = get_config(db, project_id)
    touched = set(fields.keys())

    # Providers dict: merge (don't clobber), with write-only key semantics — a blank api_key
    # keeps the stored one, so the redacted round-trip from the UI never wipes a key.
    if fields.get("providers") is not None:
        merged = dict(cfg.providers or {})
        for pid, incoming in (fields["providers"] or {}).items():
            cur = dict(merged.get(pid, {}))
            for k, v in (incoming or {}).items():
                if k == "api_key":
                    # Write-only + encrypted at rest: a blank value keeps the stored
                    # (encrypted) key; a new value is Fernet-encrypted before storage (AL-73).
                    if v:
                        cur["api_key"] = secrets.encrypt(v)
                elif v is not None:
                    cur[k] = v
            _check_models(pid, cur, incoming or {})
            merged[pid] = cur
        cfg.providers = merged  # reassign so SQLAlchemy tracks the JSON change

    for k, v in fields.items():
        if k == "providers":
            continue
        if hasattr(cfg, k) and v is not None:
            setattr(cfg, k, v)

    # Mint a share token the first time public sharing is enabled; keep it stable
    # thereafter so the link survives a disable/re-enable (AL-73).
    if cfg.public_share_enabled and not cfg.share_token:
        cfg.share_token = token_urlsafe(24)

    db.commit()
    db.refresh(cfg)
    if _LLM_FIELDS & touched:
        apply_llm(cfg)
    return cfg


def connect_gdrive(db: Session, project_id: str, *, account: str, folder: str) -> PlatformConfig:
    cfg = get_config(db, project_id)
    cfg.gdrive_connected = True
    cfg.gdrive_account = account
    cfg.gdrive_folder = folder
    db.commit()
    db.refresh(cfg)
    return cfg


def disconnect_gdrive(db: Session, project_id: str) -> PlatformConfig:
    cfg = get_config(db, project_id)
    cfg.gdrive_connected = False
    cfg.gdrive_account = ""
    cfg.gdrive_folder = ""
    db.commit()
    db.refresh(cfg)
    return cfg


# ---- The deployment credential registry (PRD-25 S1) --------------------------------------


def list_credentials(db: Session, scope: str = "") -> list[dict]:
    """Every credential in one scope, with its state and which projects point at it.

    **`used-by` is derived, never stored.** A stored count is a second copy of a fact the
    pointers already hold, and the two disagree the first time a project is deleted by any path
    that forgets to decrement it — which is how a credential becomes undeletable for a project
    that no longer exists.

    One grouped query regardless of how many projects exist, rather than a lookup per
    credential. At this deployment's size either would be imperceptible; the shape matters
    because S2 refuses to delete a referenced credential and names every referencing project in
    the 409, so this is the query behind an operator-facing error message.

    The api_key is never returned in any form — only `key_set`, exactly as the legacy blob's
    `provider_config` does it.
    """
    creds = (
        db.query(Credential)
        .filter(Credential.org_id == (scope or None))
        .order_by(Credential.created_at, Credential.id)
        .all()
    )
    if not creds:
        return []

    # Chat credential usage
    used: dict[str, list[str]] = {}
    rows = (
        db.query(Project.credential_id, Project.id)
        .filter(Project.credential_id.isnot(None))
        .all()
    )
    for credential_id, pid in rows:
        used.setdefault(credential_id, []).append(pid)

    # Decider credential usage (PRD-45 S2)
    decider_used: dict[str, list[str]] = {}
    rows = (
        db.query(Project.decider_credential_id, Project.id)
        .filter(Project.decider_credential_id.isnot(None))
        .all()
    )
    for credential_id, pid in rows:
        decider_used.setdefault(credential_id, []).append(pid)

    # Which of those pointers are being fallen past, computed from rows ALREADY LOADED.
    #
    # The first version called `resolve_chat` once per pointing project, which was correct and
    # quietly made this function's own docstring false — "one grouped query regardless of how
    # many projects exist" is not true of a function with an N+1 inside it. Sharing `usable`
    # keeps one definition of the rule without paying that.
    in_scope = {c.id: c for c in creds}
    fallen: dict[str, list[str]] = {}
    for credential_id, pids in used.items():
        if not usable(in_scope.get(credential_id)):
            fallen[credential_id] = sorted(pids)

    # Decider falling_back (PRD-45 S2)
    decider_fallen: dict[str, list[str]] = {}
    for credential_id, pids in decider_used.items():
        if not usable(in_scope.get(credential_id)):
            decider_fallen[credential_id] = sorted(pids)

    row = db.get(DeploymentConfig, scope or "")
    default_id = row.default_credential_id if row else None
    fallback_id = row.fallback_credential_id if row else None
    embed_id = row.embed_credential_id if row else None
    decider_id = row.decider_credential_id if row else None

    # Projects that INHERIT the scope's default decider (GRPH-995). `decider_used` above
    # only ever sees an explicit `decider_credential_id`, so a default that cannot answer
    # reported an empty `falling_back` — the console showed a green row while every project
    # on the deployment scored memory on similarity alone. Same derivation as resolution
    # (`resolve_decider`): a role override or a usable pointer of its own means the project
    # is not inheriting, and `memory.decide: none` means it asked for no decider at all,
    # which is a choice and not a fallback.
    decider_inherited: list[str] = []
    if decider_id and not usable(in_scope.get(decider_id)):
        for pid, org_id, pointer, chat_roles in db.query(
            Project.id, Project.org_id, Project.decider_credential_id, Project.chat_roles
        ).all():
            if (org_id or "") != (scope or ""):
                continue
            spec = (chat_roles or {}).get("memory.decide") or {}
            role_cred = spec.get("credential_id") if isinstance(spec, dict) else None
            if role_cred:
                continue
            own = in_scope.get(pointer) if pointer else None
            if own is not None and usable(own) and provider_registry.serves_decide(own.kind):
                continue
            decider_inherited.append(pid)
        decider_fallen[decider_id] = sorted(
            set(decider_fallen.get(decider_id, [])) | set(decider_inherited)
        )

    return [
        {
            "id": c.id,
            "kind": c.kind,
            "label": c.label,
            "base_url": c.base_url,
            "model": c.model,
            "key_set": c.key_set,
            "state": c.state,
            "last_error": c.last_error,
            # PRD-45 S2: what model type(s) this credential serves
            "serves": provider_registry.serves(c.kind),
            "used_by": sorted(set(used.get(c.id, [])) | set(decider_used.get(c.id, []))),
            # Projects pointing here that are NOT actually getting it (GRPH-525). §4 says a
            # warning nobody is shown is the same defect as no warning one layer along, and
            # the console is the only surface an operator sees without reading logs. Derived
            # from live resolution rather than stored, for the same reason `used_by` is.
            "falling_back": sorted(set(fallen.get(c.id, [])) | set(decider_fallen.get(c.id, []))),
            "is_default": c.id == default_id,
            "is_fallback": c.id == fallback_id,
            "is_embed": c.id == embed_id,
            "is_decider": c.id == decider_id,
        }
        for c in creds
    ]


# ---- Choosing a credential, and refusing to strand one (PRD-25 S2) -----------------------

#: A credential that has never been proven to work cannot be made the default or the fallback.
#:
#: **`unreachable` is deliberately NOT in this set**, and the asymmetry is the point (grill,
#: D-f). `pending_validation` means nobody has ever established that this credential works —
#: selecting it would assert something no one has checked. `unreachable` means it WAS asked and
#: did not answer, which is a fact about the world right now, and an operator who points at it
#: anyway has said something. The system's job there is to show the state, not to overrule the
#: choice; at runtime an unreachable fallback is skipped and the primary failure is terminal.
UNPROVEN = "pending_validation"

#: Asked, and did not answer. A PROJECT credential in this state is fallen past (GRPH-525).
#: An unreachable deployment default is still returned when no usable fallback is set; with
#: one, `resolve_chat` skips the default and uses the fallback. See `resolve_chat`.
UNREACHABLE = "unreachable"


class CredentialInUse(Exception):
    """Deleting would strand a pointer. Carries WHO, because "in use" that does not say by
    what leaves the operator hunting through seven projects by hand."""

    def __init__(self, projects: list[str], roles: list[str]) -> None:
        self.projects = projects
        self.roles = roles
        parts = []
        if projects:
            parts.append("used by " + ", ".join(projects))
        if roles:
            parts.append("set as " + ", ".join(roles))
        super().__init__("; ".join(parts) or "in use")


def _probe_state(kind: str, base_url: str, api_key: str, model: str) -> str:
    """The state a credential should be saved in, from one probe.

    Three outcomes, and only two of them are states — the third is a refusal:

    - the provider answered and has the model  -> `valid`
    - the provider answered and does NOT       -> ValueError, and the caller turns it into the
                                                  422 GRPH-485 established. Unchanged: retry is
                                                  for *could not be asked*, never for *asked and
                                                  told no*.
    - the provider could not be asked          -> `pending_validation`, and S2b retries it

    `known_models` already draws exactly this line and says why — `None` covers both "no listing
    endpoint" and "unreachable", because refusing a save over a briefly-down host would break a
    correct edit for a reason that has nothing to do with the edit.
    """
    if kind == "tier_scorer":
        return "valid"  # in-process: nothing to ask, nothing to be unreachable
    known = probe.known_models(kind, base_url or "", api_key or "")
    if known is None:
        return UNPROVEN
    # System One: an empty listing is not a catalog. TypeSafe `/health` 200
    # `{status: ok}` with no `loaded` returns set(); 422ing a named head because
    # health listed nothing is the GRPH-996 create-path hole. Laya that actually
    # names heads still refuses an unknown one below.
    if not known and provider_registry.kind(kind) == "systemone":
        return UNPROVEN
    if model and model not in known:
        raise ValueError(
            f"{kind} answered and does not have model {model!r}. It offers: "
            + ", ".join(sorted(known)[:10])
        )
    return "valid"


def check_harness_offered(db: Session, user, model: str) -> None:
    """Refuse a `local_harness` credential the server does not offer (GRPH-P106 D1, D5).

    Offered means a machine on the server's OWN host reported this harness with its bridge
    answering `available` (`machines.harness_offer`). A server whose reporting machines are
    all elsewhere offers none, so a harness credential cannot be created there at all: the
    box would depend on a laptop that sleeps.
    """
    from app.services import machines as machines_svc

    if model not in provider_registry.HARNESS_MODELS:
        raise ValueError(
            f"a local_harness credential's model names the harness: one of "
            f"{', '.join(provider_registry.HARNESS_MODELS)} (got {model!r})")
    if user is None:
        raise ValueError("a local harness is offered only to the person whose machine reports it")
    offer = {h["name"]: h for h in machines_svc.harness_offer(db, user)}
    got = offer.get(model)
    if got is None:
        raise ValueError(
            f"{provider_registry.HARNESS_MODELS[model]} is not offered: no machine on this "
            "server's own host reports it (run `gban doctor` on the host)")
    if not got.get("available"):
        why = got.get("detail") or got.get("state") or "not available"
        cmd = f" (run `{got['command']}`)" if got.get("command") else ""
        raise ValueError(f"{got.get('label') or model} is {got.get('state')}: {why}{cmd}")


def create_credential(db: Session, scope: str, *, kind: str, label: str = "",
                      base_url: str = "", api_key: str = "", model: str = "",
                      user=None) -> Credential:
    """Add a credential to a scope, probing once to decide its state.

    A row per credential, so adding a second key for a provider that already has one is an
    ordinary insert rather than a collision anybody has to resolve (D-a).

    A `local_harness` credential is created only when this server offers that harness to
    `user` (`check_harness_offered`); its base_url defaults to the bridge via
    `host.docker.internal`, and its key is the bridge token.
    """
    from secrets import token_urlsafe as _tok

    if provider_registry.is_local_harness(kind):
        check_harness_offered(db, user, model)
        from app.providers import local_harness

        base_url = base_url or local_harness.DEFAULT_BASE_URL

    state = _probe_state(kind, base_url, api_key, model)
    cred = Credential(
        id=f"cred_{_tok(8)}", org_id=scope or None, kind=kind, label=label,
        base_url=base_url, api_key=secrets.encrypt(api_key) if api_key else "",
        model=model, state=state,
    )
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return cred


def update_credential(db: Session, credential_id: str, scope: str, **fields) -> Credential:
    """Edit a credential in place and re-probe.

    **Editing is how rotation happens** — the key, endpoint and model are all editable and the
    row id never changes, so every pointer at this credential keeps pointing at it. Rotation as
    create-and-repoint would mean finding every project that referenced the old row.

    The retry budget resets here because a resave is new information: the thing that could not
    be asked may now be answerable, and a row that stayed `unreachable` after being corrected
    would be reporting the old failure.
    """
    cred = credential_in_scope(db, credential_id, scope)
    if cred is None:
        raise LookupError(credential_id)
    # A harness credential is created only through the offer gate; an edit cannot route
    # around it by changing kind or naming another harness.
    new_kind = fields.get("kind") or cred.kind
    if provider_registry.is_local_harness(new_kind) or provider_registry.is_local_harness(cred.kind):
        if new_kind != cred.kind:
            raise ValueError("a local harness credential cannot change kind; create a new one")
        if fields.get("model") and fields["model"] != cred.model:
            raise ValueError("a local harness credential names one harness; create a new one")
    for key in ("kind", "label", "base_url", "model"):
        if key in fields and fields[key] is not None:
            setattr(cred, key, fields[key])
    if fields.get("api_key"):
        cred.api_key = secrets.encrypt(fields["api_key"])
    cred.state = _probe_state(cred.kind, cred.base_url, secrets.decrypt(cred.api_key), cred.model)
    cred.validation_attempts = 0
    cred.next_attempt_at = None
    cred.last_error = ""
    db.commit()
    db.refresh(cred)
    return cred


def _references(db: Session, credential_id: str, scope: str) -> tuple[list[str], list[str]]:
    """Every pointer at this credential: projects that use it, and roles it fills."""
    projects = [
        pid for (pid,) in db.query(Project.id)
        .filter(Project.credential_id == credential_id).all()
    ]
    row = db.get(DeploymentConfig, scope or "")
    roles = []
    if row is not None:
        if row.default_credential_id == credential_id:
            roles.append("the deployment default")
        if row.fallback_credential_id == credential_id:
            roles.append("the fallback")
        if row.embed_credential_id == credential_id:
            roles.append("the embedding credential")
    for p in db.query(Project).all():
        if (p.org_id or "") != (scope or ""):
            continue
        for name, spec in ((p.chat_roles or {}) if isinstance(p.chat_roles, dict) else {}).items():
            if isinstance(spec, dict) and spec.get("credential_id") == credential_id:
                roles.append(f"{p.id} {name}")
    return sorted(projects), roles


def delete_credential(db: Session, credential_id: str, scope: str) -> None:
    """Remove a credential, refusing while anything still points at it.

    The refusal NAMES every referencing project and role. A bare "in use" makes the operator
    open seven projects to find the one holding it, and the `used_by` tags in the listing exist
    precisely so this refusal is predictable before it happens rather than a surprise after.
    """
    cred = credential_in_scope(db, credential_id, scope)
    if cred is None:
        raise LookupError(credential_id)
    projects, roles = _references(db, credential_id, scope)
    if projects or roles:
        raise CredentialInUse(projects, roles)
    db.delete(cred)
    db.commit()


def scope_default_credential(db: Session, scope: str) -> dict | None:
    """The scope's default chat credential, reduced to what a model picker shows (GRPH-2119).

    The New project wizard and Quick start run before a project exists, so they cannot read
    `list_credentials` through one. This is the row configured as the scope default, including
    an unreachable one: the picker must not hide a broken default. Chat resolution may answer
    from a usable fallback instead of calling it; with no usable fallback, resolution still
    returns it. The api_key is never part of it.
    """
    row = db.get(DeploymentConfig, scope or "")
    cred = credential_in_scope(db, row.default_credential_id if row else None, scope or "")
    if cred is None:
        return None
    return {"id": cred.id, "kind": cred.kind, "label": cred.label or "",
            "model": cred.model or "", "state": cred.state}


def set_scope_defaults(db: Session, scope: str, *, default_credential_id: str | None = ...,
                       fallback_credential_id: str | None = ...,
                       embed_credential_id: str | None = ...,
                       decider_credential_id: str | None = ...) -> DeploymentConfig:
    """Point a scope's default / fallback / embedding / decider at credentials it owns.

    `...` means "leave alone" and `None` means "clear", which are different intentions and
    would be indistinguishable if absence meant clear.

    Every id is checked for scope AND for proof: a credential nobody has established works
    cannot be made the thing everything falls back to. That check is here rather than only in
    the UI because an unusable credential that can still be chosen is the same defect one layer
    along — the UI merely stops being the place it is noticed.
    """
    row, _ = single_row.get_or_insert(db, DeploymentConfig, {"scope": scope or ""})

    for field, value, what in (
        ("default_credential_id", default_credential_id, "default"),
        ("fallback_credential_id", fallback_credential_id, "fallback"),
    ):
        if value is ...:
            continue
        if value is None:
            setattr(row, field, None)
            continue
        cred = credential_in_scope(db, value, scope)
        if cred is None:
            raise LookupError(value)
        if cred.state == UNPROVEN:
            raise ValueError(
                f"{value} has never been validated, so it cannot be the {what}. Use "
                "Test connection, or correct and resave it, first."
            )
        setattr(row, field, value)

    # The embedder gate is a callee nobody called if this field is setattr'd like the
    # other two. PUT /credentials/defaults used to return 200 while vectors_exist was
    # true; `set_embed_credential` is the probe + dimension + vectors_exist check.
    if embed_credential_id is not ...:
        from app.services import embedder as emb_svc
        if embed_credential_id is None:
            row.embed_credential_id = None
            db.commit()
            db.refresh(row)
            emb_svc.apply_embedder(db, scope)
            return row
        cred = credential_in_scope(db, embed_credential_id, scope)
        if cred is None:
            raise LookupError(embed_credential_id)
        if cred.state == UNPROVEN:
            raise ValueError(
                f"{embed_credential_id} has never been validated, so it cannot be the "
                "embedding credential. Use Test connection, or correct and resave it, first."
            )
        db.commit()
        return emb_svc.set_embed_credential(db, scope, embed_credential_id)

    # The decider gate: must serve the decide role (PRD-45 S2).
    if decider_credential_id is not ...:
        if decider_credential_id is None:
            row.decider_credential_id = None
        else:
            cred = credential_in_scope(db, decider_credential_id, scope)
            if cred is None:
                raise LookupError(decider_credential_id)
            if not provider_registry.serves_decide(cred.kind):
                raise ValueError(
                    f"{decider_credential_id} is a {cred.kind} credential, which does not "
                    "serve the decider role. A decider credential must have serves containing "
                    "'decide'."
                )
            check_decider_credential(cred, MEMORY_DECIDE)
            if cred.state == UNPROVEN:
                raise ValueError(
                    f"{decider_credential_id} has never been validated, so it cannot be the "
                    "decider. Use Test connection, or correct and resave it, first."
                )
            row.decider_credential_id = decider_credential_id

    db.commit()
    db.refresh(row)
    return row


def use_scope_default(db: Session, project: Project) -> None:
    """Choose inheritance in the same transaction as the Quick start decision."""
    if scope_default_credential(db, project.org_id or "") is None:
        raise ValueError("No deployment default is configured")
    project.credential_id = None
    project.model_override = ""
    project.credential_migrated = True


def set_project_credential(db: Session, project_id: str, *,
                           credential_id: str | None = ..., model_override: str | None = ...):
    """Point one project at a credential, optionally on a different model.

    The credential must belong to the project's own scope. Checked on the way in as well as at
    resolution — resolution re-checks because a pointer outlives the row it names, and this
    checks because an error at save is one the operator can act on, where a silent fallback at
    resolution is one they discover from a model answering in the wrong voice.
    """
    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    if credential_id is not ...:
        if credential_id is None:
            project.credential_id = None
        else:
            cred = credential_in_scope(db, credential_id, (project.org_id or ""))
            if cred is None:
                raise LookupError(credential_id)
            project.credential_id = credential_id
            # Choosing a credential turns Offline off (GRPH-3320): the owner's choice of a
            # model supersedes the recorded Offline, stamp and all. Clearing the pointer
            # back to inheritance is NOT choosing a model, so it leaves Offline alone.
            project.setup_decisions = setup_svc.without_offline(project.setup_decisions)
        # Any explicit operator decision on this pointer makes the legacy blob vestigial for
        # this project. Without the flag, a pointer set and removed through the console with
        # no boot in between is invisible to the migration's own marking — and the next boot
        # would re-point from the blob, resurrecting a rule the operator just removed.
        project.credential_migrated = True
    if model_override is not ...:
        project.model_override = model_override or ""
    db.commit()
    db.refresh(project)
    return project


# ---- PRD-43: ingest token, surface flags, org enable-all ----

import hashlib


def mint_ingest_token(db: Session, project_id: str) -> tuple[str, str]:
    """PRD-43 D1: mint a new ingest token. Returns (plaintext, prefix).
    Stored hashed; plaintext shown once."""
    cfg = get_config(db, project_id)
    plain = f"gbfb_{token_urlsafe(32)}"
    prefix = plain[:10] + "…"
    cfg.ingest_token_hash = hashlib.sha256(plain.encode()).hexdigest()
    cfg.ingest_token_prefix = prefix
    db.commit()
    return plain, prefix


def verify_ingest_token(db: Session, project_id: str, token: str) -> bool:
    """PRD-43 D1: check if a token matches the project's stored hash."""
    cfg = get_config(db, project_id)
    if not cfg.ingest_token_hash:
        return False
    return hashlib.sha256(token.encode()).hexdigest() == cfg.ingest_token_hash


def resolve_project_by_ingest_token(db: Session, token: str) -> str | None:
    """PRD-43 D1: find which project owns this ingest token."""
    h = hashlib.sha256(token.encode()).hexdigest()
    cfg = db.scalar(
        select(PlatformConfig).where(PlatformConfig.ingest_token_hash == h)
    )
    return cfg.project_id if cfg else None


def update_surface_flags(db: Session, project_id: str, flags: dict) -> PlatformConfig:
    """PRD-43 D4: set per-surface flags."""
    cfg = get_config(db, project_id)
    allowed = {
        "intake_enabled", "public_form_enabled", "public_roadmap_enabled",
        "public_issues_enabled", "public_requests_enabled", "capture_identity",
    }
    for key, val in flags.items():
        if key in allowed:
            setattr(cfg, key, bool(val))
    # PRD-43 D4: public_share_enabled is derived — true if any surface flag is on.
    cfg.public_share_enabled = any(
        getattr(cfg, f) for f in allowed
        if f != "capture_identity" and getattr(cfg, f)
    )
    db.commit()
    db.refresh(cfg)
    return cfg


def org_enable_all_feedback(db: Session, org_id: str) -> int:
    """PRD-43 D4: turn on intake + form for every project in the org.
    Sets feedback_default_on so new projects inherit. Does NOT touch boards/roadmap."""
    from app.models import Organization, Project
    org = db.get(Organization, org_id)
    if org is None:
        raise LookupError(org_id)
    org.feedback_default_on = True
    projects = db.scalars(
        select(Project).where(Project.org_id == org_id)
    ).all()
    count = 0
    for p in projects:
        cfg = get_config(db, p.id)
        cfg.intake_enabled = True
        cfg.public_form_enabled = True
        cfg.public_share_enabled = True
        count += 1
    db.commit()
    return count


# ---- PRD-43 D8: hosted URL grammar, slug management ----

import re

SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

RESERVED_HOSTS = {
    "www", "cloud", "api", "app", "feedback", "admin", "mail",
    "status", "embed", "static", "assets",
}


def validate_slug(slug: str) -> str | None:
    """PRD-43 D8: validate a slug. Returns error message or None if valid."""
    if not slug:
        return "slug is required"
    if not SLUG_RE.match(slug):
        return "slug must be lowercase alphanumeric with hyphens, no leading/trailing hyphen, 1-63 chars"
    if slug in RESERVED_HOSTS:
        return f"slug {slug!r} is reserved"
    return None


def random_slug(length: int = 8) -> str:
    """PRD-43 D8: generate a random slug for initial public_host / public_path_id assignment."""
    return token_urlsafe(length).lower().replace("-", "")[:length]


def _ensure_unique_random_slug(db: Session, length: int = 8, max_attempts: int = 10) -> str:
    """Generate a random slug that is not yet taken as a public_host."""
    from app.models import Organization
    for _ in range(max_attempts):
        candidate = random_slug(length)
        if db.scalar(select(Organization).where(Organization.public_host == candidate)) is None:
            return candidate
    raise RuntimeError("could not generate a unique random slug after multiple attempts")


def claim_org_host(db: Session, org_id: str, slug: str) -> dict:
    """PRD-43 D8: claim a public host for an org with plan gates.

    Plan gates (acceptance 10):
    - free: cannot claim {org_slug} — must use random assignment
    - pro/team: cannot claim org host (only path id)
    - enterprise: can claim both

    On upgrade, the old host becomes a redirect alias (301).
    """
    from app.models import Organization
    from app.services.quotas import plan_of

    org = db.get(Organization, org_id)
    if org is None:
        raise LookupError(org_id)
    err = validate_slug(slug)
    if err:
        raise ValueError(err)

    plan = plan_of(org)
    plan_name = org.plan or "free"

    # Plan gates.
    if plan_name == "free":
        raise ValueError("free plan cannot claim a custom org host; upgrade to enterprise")
    if plan_name in ("pro", "team"):
        raise ValueError("pro/team plans cannot claim org host; upgrade to enterprise")

    # Check uniqueness.
    existing = db.scalar(
        select(Organization).where(Organization.public_host == slug)
    )
    if existing is not None and existing.id != org_id:
        raise ValueError(f"host {slug!r} is taken")

    # Idempotent: if already claimed this slug, just return.
    if org.public_host == slug and org.public_host_custom:
        return {"public_host": slug, "custom": True}

    # Upgrade 301: if there was a previous host, create a redirect.
    old_host = org.public_host
    if old_host and old_host != slug:
        from app.models import SlugRedirect
        # Check if redirect already exists.
        existing_redirect = db.scalar(
            select(SlugRedirect).where(SlugRedirect.old_host == old_host)
        )
        if existing_redirect is None:
            db.add(SlugRedirect(org_id=org_id, old_host=old_host, new_host=slug))

    org.public_host = slug
    org.public_host_custom = True
    db.commit()
    return {"public_host": slug, "custom": True}


def claim_project_path_id(db: Session, project_id: str, slug: str) -> dict:
    """PRD-43 D8: claim a public path id for a project with plan gates.

    Plan gates (acceptance 10):
    - free: cannot claim custom path id
    - pro/team/enterprise: can claim path id

    On upgrade, the old path id becomes a redirect alias.
    """
    from app.models import Project
    from app.services.quotas import plan_of

    project = db.get(Project, project_id)
    if project is None:
        raise LookupError(project_id)
    err = validate_slug(slug)
    if err:
        raise ValueError(err)

    # Plan gate: free cannot claim.
    if project.org_id:
        from app.models import Organization
        org = db.get(Organization, project.org_id)
        if org is not None:
            plan_name = org.plan or "free"
            if plan_name == "free":
                raise ValueError("free plan cannot claim a custom path id; upgrade to pro or higher")

    cfg = get_config(db, project_id)

    # Check uniqueness within the same org.
    existing = db.scalar(
        select(PlatformConfig).where(PlatformConfig.public_path_id == slug)
    )
    if existing is not None and existing.project_id != project_id:
        other_project = db.get(Project, existing.project_id)
        if other_project and other_project.org_id == project.org_id:
            raise ValueError(f"path id {slug!r} is taken in this org")

    # Idempotent.
    if cfg.public_path_id == slug:
        return {"public_path_id": slug}

    # Upgrade 301 for path id: store redirect keyed by org's public_host + old path.
    old_path = cfg.public_path_id
    if old_path and old_path != slug and project.org_id:
        from app.models import SlugRedirect, Organization
        org = db.get(Organization, project.org_id)
        if org and org.public_host:
            old_combined = f"{org.public_host}/{old_path}"
            new_combined = f"{org.public_host}/{slug}"
            existing_redirect = db.scalar(
                select(SlugRedirect).where(SlugRedirect.old_host == old_combined)
            )
            if existing_redirect is None:
                db.add(SlugRedirect(
                    org_id=project.org_id,
                    old_host=old_combined,
                    new_host=new_combined,
                ))

    cfg.public_path_id = slug
    db.commit()
    return {"public_path_id": slug}


def resolve_redirect(db: Session, host: str) -> str | None:
    """PRD-43 D8: resolve a slug redirect. Returns the new host if a redirect exists, else None."""
    from app.models import SlugRedirect
    redirect = db.scalar(
        select(SlugRedirect).where(SlugRedirect.old_host == host)
    )
    return redirect.new_host if redirect else None


def resolve_org_from_host_db(db: Session, host: str) -> "Organization | None":
    """PRD-43 D8: resolve an org from a Host header like 'acme.graphban.dev'.

    Returns the Organization row whose public_host matches the subdomain, or None.
    """
    from app.models import Organization
    from app.config import settings as app_settings

    if not app_settings.hosted_mode:
        return None

    suffix = ".graphban.dev"
    if not host.endswith(suffix):
        return None
    subdomain = host[: -len(suffix)]
    if not subdomain:
        return None

    org = db.scalar(
        select(Organization).where(Organization.public_host == subdomain)
    )
    return org


def resolve_project_by_path_id(db: Session, org_id: str, path_id: str) -> "str | None":
    """PRD-43 D8: resolve a project_id within an org by its public_path_id.

    Returns the project_id or None if no match.
    """
    cfg = db.scalar(
        select(PlatformConfig).where(
            PlatformConfig.public_path_id == path_id,
        )
    )
    if cfg is None:
        return None
    from app.models import Project
    project = db.get(Project, cfg.project_id)
    if project is None or project.org_id != org_id:
        return None
    return cfg.project_id
