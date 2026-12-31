"""Deployment settings — the "This box" surfaces with no project to be scoped by.

Log export (PRD-47 S15 / GRPH-966) and the org's GitHub App (GRPH-2631 / PRD-134) live here.
They get a router of their own rather than a block in `platform.py` because everything in
`platform.py` resolves through a project the authz layer has already vetted, and these records
have no project: one collector endpoint, one exporter, one queue, one App for the whole
instance.

**Gated the way the other "This box" panels are** — `get_current_user`, a logged-in operator,
never an API key. That is `/platform/update-check` and `/platform/update-apply`'s gate, and it
is the only one available for a fact with no project to check a membership against. Nothing new
is invented here, which is what the item asks for.

Hosted 403s on every route, including the read: on a hosted box the operator runs the instance,
and a tenant changing where the whole box's telemetry goes is a cross-tenant write with extra
steps. The web UI redirects the panel away in hosted mode rather than showing a form that can
only fail.
"""
from __future__ import annotations

import dataclasses
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.errors import Refused
from app.config import settings
from app.db import get_db
from app.models import ApiKey, ArbiterWatcherReport, Installation, User
from app.security.apikey import generate_watcher_key, is_api_key, mark_revoked
from app.security.deps import get_current_user
from app.services import arbiter_config, code_sync
from app.services import events as events_svc
from app.services import code_sync, github_app, gitlab, installation_sync, logexport, origin_app
from app.services import linear as linear_svc
from app.services import projects as projects_svc

router = APIRouter(prefix="/settings", tags=["settings"])

BOX_ADMIN_ONLY = "Only the admin of this box can change its box-wide settings."
HOSTED_REFUSED = ("This is a hosted instance: its operator configures log export, not a tenant "
                  "of it.")


def _operator(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> User:
    """The box admin on a self-host box (`code_sync.is_box_admin`, as installs and auto-update)."""
    if settings.hosted_mode:
        raise HTTPException(403, HOSTED_REFUSED)
    if not code_sync.is_box_admin(db, user):
        raise errors.Refused(403, BOX_ADMIN_ONLY, rule_id="settings.needs_box_admin")
    return user


class LogExportPatch(BaseModel):
    """The panel's save. Every field optional; an omitted one is left alone.

    There is no `project_id` and no cursor field. The first because the config is the
    deployment's, the second because a form save must not be able to move the export position.
    """

    enabled: bool | None = None
    endpoint: str | None = None
    protocol: str | None = None
    compression: str | None = None
    headers: dict[str, str] | None = None
    send_events: bool | None = None
    send_tool_calls: bool | None = None
    send_heartbeats: bool | None = None
    event_types: list[str] | None = None
    redact_summaries: bool | None = None
    redact_client_ips: bool | None = None
    mask_api_keys: bool | None = None


class TestBatchIn(BaseModel):
    """Overrides for `Send test batch`, so an endpoint can be probed before it is saved.

    An omitted field uses the stored config — pressing the button tests what is configured, and
    typing into the field tests what you typed.
    """

    endpoint: str | None = None
    protocol: str | None = None
    compression: str | None = None
    headers: dict[str, str] | None = None


@router.get("/log-export")
def get_log_export(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """The whole panel in one response: config, status strip, live sample, and the choices.

    One response rather than a config read beside a counters read, so the panel cannot show a
    config from one moment next to numbers from another.
    """
    del user  # the gate is the dependency; nothing here is per-caller
    return logexport.view(db)


@router.patch("/log-export")
def update_log_export(body: LogExportPatch, db: Session = Depends(get_db),
                      user: User = Depends(_operator)):
    """Save the deployment's export config. 422 on a value this deployment does not define —
    the config is wrong, not the server (GRPH-485's rule)."""
    patch = body.model_dump(exclude_unset=True)
    try:
        _cfg, notes = logexport.update_config(db, **patch)
    except logexport.BadConfig as e:
        raise HTTPException(422, str(e)) from None
    events_svc.record_user(db, user, action="update_log_export", target_type="deployment",
                           target_id=logexport.SINGLETON_ID,
                           meta={"fields": sorted(patch.keys())})
    db.commit()
    return {**logexport.view(db), "notes": notes}


@router.post("/log-export/test-batch")
def test_log_export_batch(body: TestBatchIn, db: Session = Depends(get_db),
                          user: User = Depends(_operator)):
    """`Send test batch`.

    Always 200 with a result object — a failure to reach the collector is the ANSWER, not an
    error in this API. `ok` is true only when the collector accepted records, and `error` names
    which failure it was, so a portless endpoint says so instead of arriving as a generic
    connection error. Nothing about an unrun probe resembles a passed one: the panel starts at
    "not run" and only this call moves it.
    """
    out = logexport.send_test_batch(
        db, endpoint=body.endpoint, protocol=body.protocol,
        compression=body.compression, headers=body.headers)
    events_svc.record_user(db, user, action="log_export_test_batch",
                           target_type="deployment", target_id=logexport.SINGLETON_ID,
                           meta={"ok": out["ok"], "error": out.get("error") or ""})
    db.commit()
    return out


@router.get("/log-export/sample")
def get_log_export_sample(redact_summaries: bool | None = None,
                          redact_client_ips: bool | None = None,
                          mask_api_keys: bool | None = None,
                          db: Session = Depends(get_db),
                          user: User = Depends(_operator)):
    """The sample record under redaction choices the caller has not saved yet.

    A separate call rather than a client-side replay of the rules: the redaction logic has one
    owner, and a panel that re-implemented it to look "live" would be free to disagree with what
    the exporter actually does — which is the whole thing the sample is there to show.
    """
    del user
    cfg = logexport.get_config(db)
    red = logexport.Redaction.of(cfg, summaries=redact_summaries, client_ips=redact_client_ips,
                                 api_keys=mask_api_keys)
    return {"sample": logexport.sample_record(db, red), "redaction": red.dict()}


# ---- Key idle windows (GRPH-P137 "Idle expiry and renewal") --------------------------------


@router.get("/key-idle")
def get_key_idle(user: User = Depends(get_current_user)):
    """The box's idle windows: how long an agent key and a person's or the org's key may go
    unused before they are revoked, and when the owner is told. Read-only here — the agent
    window is the deployment's `AGENT_KEY_IDLE_HOURS` (12 or 24), set where the box is run.

    Any signed-in person may read it, hosted included: it is how long THEIR keys live."""
    del user
    from app.security import apikey

    return {"agent_key_idle_hours": settings.agent_key_idle_hours,
            "agent_key_idle_hours_choices": [12, 24],
            "owner_key_idle_days": apikey.OWNER_IDLE_DAYS,
            "owner_key_notice_days": apikey.OWNER_NOTICE_DAYS}


# ---- The org's GitHub App (GRPH-2631, PRD-134) ----------------------------------------------

APP_HOSTED_REFUSED = ("This is a hosted instance: its operator connects the box's GitHub App, "
                      "not a tenant of it.")
APP_PAGE = "/settings/deployment/github"


class AppManifestIn(BaseModel):
    """Where the App should be created, and what it should be called.

    No permissions field: the manifest asks for exactly `github_app.PERMISSIONS`, and a caller
    that could widen it would defeat the point of the App being the least drains need.
    """

    #: Blank when `account` is "user": the App is created under the signed-in personal account.
    org: str = ""
    name: str
    #: "org" (default) or "user" — a personal account (GRPH-3051).
    account: str = "org"


class AppKeyIn(BaseModel):
    """A private key a person generated on GitHub for the App already connected here."""

    private_key: str


def _app_page(query: str) -> str:
    return f"{(settings.app_base_url or '').rstrip('/')}{APP_PAGE}{query}"


@router.get("/github-app")
def get_github_app(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """The whole panel: the App, its key's fingerprint, and each project's repository with
    whether the App's installation reaches it. Never the key itself."""
    del user
    return github_app.view(db)


@router.post("/github-app/manifest")
def start_github_app_manifest(body: AppManifestIn, db: Session = Depends(get_db),
                              user: User = Depends(_operator)):
    """Prepare the manifest and the one-click URL the operator opens in their own org.

    The box never creates the App: GitHub does, in the operator's org, from a manifest this
    box prepared. That is what keeps a self-hosted box from holding a key someone else owns.
    """
    try:
        out = github_app.manifest(db, org=body.org, name=body.name, started_by=user.id,
                                  account=body.account)
    except github_app.GitHubAppError as exc:
        raise HTTPException(422, str(exc)) from None
    events_svc.record_user(db, user, action="github_app_manifest", target_type="deployment",
                           target_id=github_app.SINGLETON_ID, meta={"org": body.org, "account": body.account})
    db.commit()
    return out


@router.get("/github-app/callback")
def github_app_callback(code: str = "", state: str = "", db: Session = Depends(get_db)):
    """Where GitHub sends the operator's browser after they create the App.

    **No bearer token arrives here** — this is a top-level redirect from github.com, not an
    XHR from the panel — so the single-use `state` this box issued is what ties the call to
    the operator who started the flow. A refusal redirects back to the panel with its reason
    rather than answering JSON at a browser that navigated here.
    """
    if settings.hosted_mode:
        raise errors.Refused(403, APP_HOSTED_REFUSED, rule_id="github_app.hosted_operator")
    try:
        row = github_app.complete_manifest(db, code=code, state=state)
    except github_app.GitHubAppError as exc:
        return RedirectResponse(_app_page(f"?app=refused&reason={quote(str(exc))}"),
                                status_code=302)
    starter = db.get(User, row.manifest_started_by) if row.manifest_started_by else None
    if starter is not None:
        events_svc.record_user(db, starter, action="github_app_connected",
                               target_type="deployment", target_id=github_app.SINGLETON_ID,
                               meta={"app_id": row.app_id})
    else:
        events_svc.record(db, actor_type="user", actor_id=row.manifest_started_by,
                          surface="rest", action="github_app_connected",
                          target_type="deployment", target_id=github_app.SINGLETON_ID,
                          meta={"app_id": row.app_id})
    return RedirectResponse(_app_page("?app=connected"), status_code=302)


@router.post("/github-app/key")
def rotate_github_app_key(body: AppKeyIn, db: Session = Depends(get_db),
                          user: User = Depends(_operator)):
    """Rotation: a person generated a new key on GitHub and pastes it here. The App id stays."""
    try:
        github_app.rotate_key(db, pem=body.private_key)
    except github_app.GitHubAppError as exc:
        raise HTTPException(422, str(exc)) from None
    events_svc.record_user(db, user, action="github_app_key_rotated", target_type="deployment",
                           target_id=github_app.SINGLETON_ID, meta={})
    db.commit()
    return github_app.view(db)


@router.post("/github-app/reach")
def check_github_app_reach(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Ask GitHub whether the App's installation reaches each project's repository.

    Always 200 with the panel's view: a repository GitHub could not be asked about is
    `unknown` with its reason, which is a different answer from `not_installed`. Only "no App
    is connected" is a refusal, because there is nothing to ask with.
    """
    try:
        out = github_app.check_reach(db)
    except github_app.GitHubAppError as exc:
        raise errors.Refused(409, str(exc), rule_id="github_app.reach_needs_app") from None
    events_svc.record_user(db, user, action="github_app_reach_checked", target_type="deployment",
                           target_id=github_app.SINGLETON_ID,
                           meta={"projects": len(out.get("projects") or [])})
    db.commit()
    return out


@router.delete("/github-app")
def disconnect_github_app(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Forget the App and its key on this box. The App keeps existing in the org: deleting it
    there is a person's act, and this box cannot do it for them."""
    github_app.disconnect(db)
    events_svc.record_user(db, user, action="github_app_disconnected", target_type="deployment",
                           target_id=github_app.SINGLETON_ID, meta={})
    db.commit()
    return github_app.view(db)


# ---- installations (GRPH-2846 / GRPH-P136 "The installation") ------------------------------

@router.get("/installations")
def get_installations(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """The installations on this box by shelf, with what the box knows about the org's catalog.

    Reads the cache; it does not call the console. `catalog.state` is `unknown` until a pull
    succeeds and after one fails, with the reason, and the cached rows are still listed."""
    del user
    return installation_sync.catalog_view(db)


@router.post("/installations/pull")
def pull_installations(db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Pull the org's catalog once.

    Always 200 with the same view: a pull that failed is `unknown` with its reason and the
    installations that were there before, never an error page and never an empty shelf."""
    out = installation_sync.pull_catalog(db)
    events_svc.record_user(db, user, action="installations_pulled", target_type="deployment",
                           target_id=installation_sync.CATALOG_ID,
                           meta={"state": out["catalog"]["state"],
                                 "reason": out["catalog"]["reason"]})
    db.commit()
    return out


class InstallationIn(BaseModel):
    """A local save of one installation (GRPH-2848). `installation_id` edits an existing row."""

    connector: str
    shelf: str
    account_label: str = ""
    permissions: list[str] = []
    holder: str = "box"
    local_copy: bool = False
    grants: list[dict] = []
    installation_id: str | None = None


#: What a save says when it would leave a box-held Origin installation with no App key.
ORIGIN_NEEDS_TEST_MINT = (
    "a box-held Origin installation is saved with its Origin App key, after one test token "
    "mint succeeds. Send the app id, the Origin installation id and the private key to "
    "POST /api/settings/installations/origin-app; nothing was saved here.")


@router.post("/installations")
def save_installation(body: InstallationIn, db: Session = Depends(get_db),
                      user: User = Depends(_operator)):
    """Save one installation on this box and return the installations view.

    A connector this box does not know is refused with 422 and the refusal names it; nothing
    is written. A cached catalog row whose connector this box does not know is read-only:
    saving over it is refused with 409, naming the connector. A box-held `origin`
    installation whose App key this box does not hold is refused with 422: that installation
    is saved by the Origin App install, after its test mint (GRPH-2866)."""
    if (body.connector.strip() == "origin" and body.holder == "box"
            and not (body.installation_id
                     and origin_app.holds_key(db, body.installation_id))):
        raise errors.Refused(422, ORIGIN_NEEDS_TEST_MINT,
                             rule_id="installation.origin_test_mint")
    try:
        inst = projects_svc.save_installation(
            db, connector=body.connector, shelf=body.shelf, account_label=body.account_label,
            permissions=body.permissions, holder=body.holder, local_copy=body.local_copy,
            grants=body.grants, installation_id=body.installation_id)
    except projects_svc.ReadOnlyInstallation as exc:
        db.rollback()
        raise errors.Refused(409, str(exc),
                             rule_id="installation.unsupported_read_only") from None
    except ValueError as exc:  # UnknownConnector names the connector in its message
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    events_svc.record_user(db, user, action="installation_saved", target_type="installation",
                           target_id=inst.id,
                           meta={"connector": inst.connector, "shelf": inst.shelf})
    db.commit()
    return installation_sync.catalog_view(db)


# ---- publishing an installation (GRPH-2852 / GRPH-P136 "Publishing and pulling") -----------

def _result(obj) -> dict:
    return dataclasses.asdict(obj)


class PublishIn(BaseModel):
    """`over_current`: after a `stale_base_hash`, publish this box's change over the console's
    version. Without it a refused publish is never pushed again."""

    over_current: bool = False


#: What publishing the Linear row says when this box holds no Linear link to seat.
LINEAR_NOT_LINKED = "this box has no Linear link to publish; connect Linear on this box first"


@router.post("/installations/linear/publish")
def publish_linear_installation(body: PublishIn | None = None, db: Session = Depends(get_db),
                                user: User = Depends(_operator)):
    """Publish this box's Linear link to the org's catalog (GRPH-P136 "Linear on the record").

    The row is seated from the link this box already holds — workspace, the linked teams as
    grants, the token's fingerprint — with no call to Linear, then published like any other
    row. The Linear token is not sent: the catalog row carries no secret, no credential call
    is made, and the token stays on this box. Registered before the generic publish route, so
    `linear` is never read as an installation id."""
    inst = linear_svc.seat_installation(db)
    elsewhere = linear_svc.held_elsewhere_row(db) if inst is None else None
    if elsewhere is not None:
        # The token is another deployment's: this one offers no action on its row (GRPH-2882).
        db.rollback()
        out = installation_sync.PublishResult(
            status="refused", reason=linear_svc.HELD_ELSEWHERE,
            detail=linear_svc.held_elsewhere_detail(linear_svc.holding_deployment(db, elsewhere)))
    elif inst is None:
        db.rollback()
        out = installation_sync.PublishResult(status="refused", reason="linear_not_linked",
                                              detail=LINEAR_NOT_LINKED)
    else:
        db.commit()
        out = installation_sync.publish_installation(
            db, installation_id=inst.id, over_current=bool(body and body.over_current))
    events_svc.record_user(db, user, action="installation_published",
                           target_type="installation", target_id=out.id or "linear",
                           meta={"status": out.status, "reason": out.reason,
                                 "connector": "linear", "current_hash": out.current_hash})
    db.commit()
    return {"result": _result(out), **installation_sync.catalog_view(db)}


@router.post("/installations/{installation_id}/publish")
def publish_installation(installation_id: str, body: PublishIn | None = None,
                         db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Publish one installation to the org's catalog. The body sent carries no secret.

    Always 200 with `result` and the installations view: a conflict, a refusal and no answer
    are results a person reads, and each leaves both versions as they were."""
    out = installation_sync.publish_installation(
        db, installation_id=installation_id, over_current=bool(body and body.over_current))
    events_svc.record_user(db, user, action="installation_published",
                           target_type="installation", target_id=out.id or installation_id,
                           meta={"status": out.status, "reason": out.reason,
                                 "current_hash": out.current_hash})
    db.commit()
    return {"result": _result(out), **installation_sync.catalog_view(db)}


@router.post("/installations/{installation_id}/discard-local-change")
def discard_installation_change(installation_id: str, db: Session = Depends(get_db),
                                user: User = Depends(_operator)):
    """Give up this box's refused change. The next pull is a snapshot and takes the console's
    row; until it lands the row still shows this box's change.

    Always 200 with `result` and the installations view. `result.status` is `discarded`, or
    `no_conflict` when the console had refused no publish of this row and nothing changed."""
    if not installation_sync.discard_local_change(db, installation_id=installation_id):
        return {"result": {"status": "no_conflict"}, **installation_sync.catalog_view(db)}
    events_svc.record_user(db, user, action="installation_change_discarded",
                           target_type="installation", target_id=installation_id, meta={})
    db.commit()
    return {"result": {"status": "discarded"}, **installation_sync.catalog_view(db)}


class CredentialIn(BaseModel):
    """The secret this box holds, sent once to the org. Never stored or echoed by this box."""

    secret: str = Field(repr=False)
    local_copy: bool = False


@router.post("/installations/{installation_id}/credential")
def transfer_installation_credential(installation_id: str, body: CredentialIn,
                                     db: Session = Depends(get_db),
                                     user: User = Depends(_operator)):
    """Transfer the key to the org, or rotate the org-held one. The answer never carries the
    secret: `result.fingerprint` names it, and `result.drop_local_copy` says whether the copy
    sent should now be deleted from this box."""
    out = installation_sync.transfer_credential(
        db, installation_id=installation_id, secret=body.secret, local_copy=body.local_copy)
    events_svc.record_user(db, user, action="installation_credential_sent",
                           target_type="installation", target_id=installation_id,
                           meta={"status": out.status, "reason": out.reason,
                                 "rotation": out.rotation, "fingerprint": out.fingerprint})
    db.commit()
    return {"result": _result(out), **installation_sync.catalog_view(db)}


@router.delete("/installations/{installation_id}/publish")
def unpublish_installation(installation_id: str, db: Session = Depends(get_db),
                           user: User = Depends(_operator)):
    """Remove the row from the org's catalog and delete the org-held secret. A key this box
    still holds is kept."""
    out = installation_sync.unpublish_installation(db, installation_id=installation_id)
    events_svc.record_user(db, user, action="installation_unpublished",
                           target_type="installation", target_id=installation_id,
                           meta={"status": out.status, "reason": out.reason})
    db.commit()
    return {"result": _result(out), **installation_sync.catalog_view(db)}


class OriginAppKeyIn(BaseModel):
    """The Origin App installed in the customer's namespace (GRPH-2864): its app id, Origin's
    id for the installation, and its Ed25519 private key. Never returned.

    Every field defaults to empty so a missing one is refused by the install itself, naming
    what is missing (GRPH-2867). A required field would be refused by request validation,
    whose 422 echoes the whole request body back — the uploaded key with it."""

    app_id: str = ""
    origin_installation_id: str = ""
    private_key: str = ""


class OriginAppInstallIn(OriginAppKeyIn):
    """A new box-held Origin installation and its App key in one call (GRPH-2866)."""

    account_label: str = ""
    permissions: list[str] = []
    grants: list[dict] = []


#: What an upload that did not parse is told after the reason: the check came before Origin.
ORIGIN_NOT_ASKED = "Origin was not asked, and nothing was saved."


def _install_origin_app(db: Session, user: User, body: OriginAppKeyIn, *,
                        installation_id: str | None = None, **new_installation):
    """Mint one test token with the uploaded key, then save; return the installations view.

    The upload is parsed before Origin is called (GRPH-2868): one that does not parse as an
    Ed25519 private key is refused with 422, the refusal says the key is malformed, and no
    request to Origin is made. Once the key parses, a failed test mint shows Origin's own
    error text. A test mint Origin never judged (a timeout, a 5xx) is worded apart from that
    rejection: it says Origin could not be reached and to try again (GRPH-2869). Every
    refusal rolls back, so a refused install leaves no installation and no key."""
    try:
        row = origin_app.install(db, app_id=body.app_id,
                                 origin_installation_id=body.origin_installation_id,
                                 secret=body.private_key, installation_id=installation_id,
                                 **new_installation)
    except origin_app.OriginTestMintFailed as exc:
        db.rollback()
        meta = {"code": exc.code, "origin_error": exc.origin_error}
        if exc.reset_at is not None:
            meta["reset_at"] = exc.reset_at.isoformat()
        if exc.code == origin_app.UNREACHABLE:
            detail = (f"{exc.detail} Nothing was saved, and Origin did not reject the app id "
                      f"or the key.")
        else:
            detail = f"The test token mint failed, so nothing was saved. {exc.detail}"
        raise errors.Refused(422, detail, rule_id="installation.origin_test_mint",
                             meta=meta) from None
    except origin_app.OriginAppError as exc:
        db.rollback()
        if exc.code == origin_app.INSTALLATION_REQUIRED:
            raise errors.Refused(422, f"{exc.detail} {ORIGIN_NOT_ASKED}",
                                 rule_id="installation.origin_installation_required") from None
        if exc.code == origin_app.KEY_MALFORMED:
            # Malformed input, not a policy refusal: a plain 422 that says the key is malformed.
            raise HTTPException(422, f"{exc.detail} {ORIGIN_NOT_ASKED}") from None
        raise HTTPException(404 if exc.code == "not_installed" else 422, exc.detail) from None
    except ValueError as exc:  # grants a local save refuses
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    events_svc.record_user(db, user, action="origin_app_key_stored", target_type="installation",
                           target_id=row.installation_id,
                           meta={"app_id": row.app_id, "fingerprint": row.key_fingerprint,
                                 "test_mint": "ok",
                                 "new_installation": installation_id is None})
    db.commit()
    return installation_sync.catalog_view(db)


@router.post("/installations/origin-app")
def install_new_origin_app(body: OriginAppInstallIn, db: Session = Depends(get_db),
                           user: User = Depends(_operator)):
    """Install the Origin App on this box, the holder: one test token is minted with the
    uploaded key, and only then are the installation and its key saved. A test mint that
    fails is refused with 422 naming Origin's error, and no installation is saved. An upload
    that does not parse as an Ed25519 private key is refused with 422 as malformed before
    Origin is asked — a user API key or a team admin key included. Returns the installations
    view; the key and the test token are never returned."""
    return _install_origin_app(db, user, body, account_label=body.account_label,
                               permissions=body.permissions, grants=body.grants)


@router.post("/installations/{installation_id}/origin-app")
def install_origin_app(installation_id: str, body: OriginAppKeyIn,
                       db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Store the Origin App's private key on this box, the holder, and return the installations
    view. One test token is minted with the uploaded key first: a test mint that fails is
    refused with 422 naming Origin's error and the key is not stored. A key file that does not
    parse as an Ed25519 private key is refused with 422 saying the key is malformed, and
    Origin is not asked. A user API key or a team admin key is refused with 422
    (`origin_installation_required`): those do not act as the installation, and the refusal
    says so. Nothing is written on a refusal."""
    return _install_origin_app(db, user, body, installation_id=installation_id)


# ---- the GitLab service account (GRPH-2859 / GRPH-P136 "GitLab") ---------------------------


class GitLabTokenIn(BaseModel):
    """The GitLab service account on the top-level group: the group, the account's token, and
    the GitLab URL (gitlab.com when omitted). The token is never returned."""

    group: str = ""
    token: str = ""
    base_url: str | None = None


class GitLabRotateIn(BaseModel):
    """Rotation names the token it replaces by its fingerprint. With `token`, that token
    replaces the stored one; without, GitLab rotates the stored token itself."""

    current_fingerprint: str
    token: str | None = None


def _gitlab_refusal(db: Session, exc: gitlab.GitLabError) -> Exception:
    db.rollback()
    if exc.code == "not_installed":
        return HTTPException(404, exc.detail)
    if exc.code in (gitlab.UNREACHABLE, gitlab.RATE_LIMITED):
        return HTTPException(502, exc.detail)
    return HTTPException(422, exc.detail)


class GitLabProjectIn(BaseModel):
    """One project the consent names: this box's project and the GitLab project
    (`group/project`, or `host/group/project`)."""

    project_id: str = ""
    repo_url: str = ""


class GitLabConsentIn(BaseModel):
    """The box-held GitLab consent form (GRPH-2861): the top-level group, the projects, and
    the service account's token, all mandatory. Every field defaults to empty so a missing one
    is refused by the consent itself, naming it — request validation's 422 would echo the
    pasted token back."""

    group: str = ""
    projects: list[GitLabProjectIn] = []
    token: str = ""
    base_url: str | None = None
    account_label: str = ""


@router.post("/installations/gitlab")
def gitlab_consent(body: GitLabConsentIn, db: Session = Depends(get_db),
                   user: User = Depends(_operator)):
    """The box-held GitLab consent: a new GitLab installation held by this box, on the named
    group and projects, with the service account's token. A missing group, projects or token is
    422 (rule `installation.gitlab_consent_complete`) naming the missing field, and GitLab is not
    asked. There is no token-format check: GitLab is asked what kind of token it is (anything
    but a service account's is 422, rule `installation.gitlab_service_account_only`) and
    whether the account is a member of each named project. A project GitLab says it is not a
    member of is 422 (rule `installation.gitlab_consent_membership`) naming that project. A
    refusal saves nothing. Returns the installations view; the token is never returned."""
    try:
        row = gitlab.consent(db, group=body.group,
                             projects_named=[p.model_dump() for p in body.projects],
                             token=body.token, base_url=body.base_url,
                             account_label=body.account_label)
    except gitlab.GitLabError as exc:
        db.rollback()
        if exc.code == gitlab.CONSENT_INCOMPLETE:
            raise errors.Refused(422, exc.detail,
                                 rule_id="installation.gitlab_consent_complete") from None
        if exc.code == gitlab.NOT_A_MEMBER:
            raise errors.Refused(422, exc.detail,
                                 rule_id="installation.gitlab_consent_membership") from None
        if exc.code == gitlab.NOT_SERVICE_ACCOUNT:
            raise errors.Refused(422, exc.detail,
                                 rule_id="installation.gitlab_service_account_only") from None
        if exc.code == gitlab.MEMBERSHIP_UNKNOWN:
            raise HTTPException(502, exc.detail) from None
        raise _gitlab_refusal(db, exc) from None
    except ValueError as exc:  # grants a local save refuses
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    events_svc.record_user(db, user, action="gitlab_consent_stored", target_type="installation",
                           target_id=row.installation_id,
                           meta={"group": row.group_path, "account": row.account_username,
                                 "fingerprint": row.token_fingerprint,
                                 "projects": sorted(g.repo_url for g in
                                                    db.get(Installation, row.installation_id).grants)})
    db.commit()
    return installation_sync.catalog_view(db)


@router.post("/installations/{installation_id}/gitlab")
def store_gitlab_token(installation_id: str, body: GitLabTokenIn,
                       db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Store the GitLab service account's token on this box, the holder of a box-held `gitlab`
    installation. GitLab is asked which account it is and when the token expires, and each
    granted project's membership is checked with GitLab (`reachable` / `unreachable`). A
    token GitLab refuses is 422 and nothing is written. A group access token, a project
    access token or a person's PAT is 422 too (rule
    `installation.gitlab_service_account_only`), naming the kind offered. Returns the installations view; the
    token is never returned — the view carries its fingerprint and expiry."""
    try:
        row = gitlab.store_token(db, installation_id=installation_id, group=body.group,
                                 token=body.token, base_url=body.base_url)
    except gitlab.GitLabError as exc:
        if exc.code == gitlab.NOT_SERVICE_ACCOUNT:
            db.rollback()
            raise errors.Refused(422, exc.detail,
                                 rule_id="installation.gitlab_service_account_only") from None
        raise _gitlab_refusal(db, exc) from None
    events_svc.record_user(db, user, action="gitlab_token_stored", target_type="installation",
                           target_id=installation_id,
                           meta={"group": row.group_path, "account": row.account_username,
                                 "fingerprint": row.token_fingerprint})
    db.commit()
    return installation_sync.catalog_view(db)


@router.post("/installations/{installation_id}/gitlab/rotate")
def rotate_gitlab_token(installation_id: str, body: GitLabRotateIn,
                        db: Session = Depends(get_db), user: User = Depends(_operator)):
    """Rotate the stored GitLab service-account token. `current_fingerprint` must be the
    stored token's fingerprint, else 409 (rule
    `installation.gitlab_rotation_needs_fingerprint`) and nothing changes. Returns the
    installations view with the new fingerprint and expiry."""
    try:
        row = gitlab.rotate(db, installation_id=installation_id,
                            current_fingerprint=body.current_fingerprint, token=body.token)
    except gitlab.GitLabError as exc:
        if exc.code == gitlab.FINGERPRINT_MISMATCH:
            db.rollback()
            raise errors.Refused(409, exc.detail,
                                 rule_id="installation.gitlab_rotation_needs_fingerprint") from None
        if exc.code == gitlab.NOT_SERVICE_ACCOUNT:
            db.rollback()
            raise errors.Refused(422, exc.detail,
                                 rule_id="installation.gitlab_service_account_only") from None
        raise _gitlab_refusal(db, exc) from None
    events_svc.record_user(db, user, action="gitlab_token_rotated", target_type="installation",
                           target_id=installation_id,
                           meta={"previous_fingerprint": body.current_fingerprint,
                                 "fingerprint": row.token_fingerprint})
    db.commit()
    return installation_sync.catalog_view(db)


# ---- the arbiter: one setting for the server (GRPH-3424, GRPH-P163) ----

ARBITER_SETTING_PERSON_RULE = "settings.arbiter_person_only"
ARBITER_SETTING_ADMIN_RULE = "settings.arbiter_needs_box_admin"


class ArbiterSettingIn(BaseModel):
    """Every field optional; one left out is left as it is."""
    on: bool | None = None
    model: str | None = Field(default=None, max_length=200)
    max_running: int | None = Field(default=None, ge=1, le=100)


def _arbiter_setting_out(db: Session, user: User) -> dict:
    from app.services import arbiter_pause

    return {**arbiter_config.read(db), "choices": arbiter_config.choices(),
            "last_failure": arbiter_config.last_failure(db),
            "can_change": code_sync.is_box_admin(db, user),
            "pause": arbiter_pause.read(db)}


@router.get("/arbiter")
def get_arbiter_setting(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The server's arbiter setting: `{on, model, max_running, choices, last_failure,
    can_change}`; `choices` are the `harness:model` an admin may pick (frontier or S).
    A signed-in person."""
    return _arbiter_setting_out(db, user)


ARBITER_STATUS_PERSON_RULE = "settings.arbiter_status_person_only"


@router.get("/arbiter/status")
def get_arbiter_status(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """What the Arbiter page shows (GRPH-3433): the machines, each project the reader may see,
    how often people agreed and the last failure. A signed-in person only; an API key is
    refused. Machine names, the server's totals and the last failure are a server admin's: any
    other person gets the watcher's state and the rows of the projects they can read."""
    from app.security import authz
    from app.services import arbiter_status

    bearer = authorization.split(" ", 1)[1] if authorization and \
        authorization.lower().startswith("bearer ") else ""
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(403, "the Arbiter page is a person's read: an API key cannot make it",
                      rule_id=ARBITER_STATUS_PERSON_RULE,
                      hint="read the project's arbiter at GET /api/projects/{id}/arbiter")
    user = get_current_user(request=request, authorization=authorization, db=db)
    return arbiter_status.status(db, user, is_admin=code_sync.is_box_admin(db, user),
                                 readable_ids=authz.readable_project_ids(db, user.id))


@router.put("/arbiter")
def put_arbiter_setting(
    body: ArbiterSettingIn,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Change the server's arbiter setting. A server admin who is signed in only: an API key
    (`settings.arbiter_person_only`) and any other person (`settings.arbiter_needs_box_admin`)
    are refused and nothing changes. Each change writes a `set_arbiter_setting` event."""
    bearer = authorization.split(" ", 1)[1] if authorization and \
        authorization.lower().startswith("bearer ") else ""
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(403, "changing the server's arbiter setting is a person's act: an API key "
                      "cannot do it", rule_id=ARBITER_SETTING_PERSON_RULE,
                      hint="a server admin does it from the settings page")
    user = get_current_user(request=request, authorization=authorization, db=db)
    if not code_sync.is_box_admin(db, user):
        raise Refused(403, "only a server admin can change the arbiter setting",
                      rule_id=ARBITER_SETTING_ADMIN_RULE,
                      hint="ask the server's operator, or an owner/admin of one of their projects")
    if body.on is None and body.model is None and body.max_running is None:
        raise HTTPException(422, "send `on`, `model`, `max_running` or any of them")
    if body.model is not None and body.model.strip() and \
            body.model.strip() not in {c["model"] for c in arbiter_config.choices()}:
        raise HTTPException(422, f"{body.model.strip()!r} cannot be the arbiter's model: choose "
                            "one of the frontier or S models in `choices` "
                            "(GET /api/settings/arbiter)")
    before, after = arbiter_config.write(db, on=body.on, model=body.model,
                                         max_running=body.max_running)
    if before != after:
        events_svc.record_user(db, user, action="set_arbiter_setting", target_type="instance",
                               target_id="arbiter", meta={"from": before, "to": after})
    return _arbiter_setting_out(db, user)


# ---- the arbiter watcher's key (GRPH-3426, GRPH-P163 "Keys") ----
ARBITER_KEY_PERSON_RULE = "settings.arbiter_key_person_only"
ARBITER_KEY_ADMIN_RULE = "settings.arbiter_key_needs_box_admin"


def _watcher_key_admin(request: Request, authorization: str | None, x_api_key: str | None,
                       db: Session) -> User:
    """A signed-in server admin, and nobody else: an API key and any other person are refused."""
    bearer = authorization.split(" ", 1)[1] if authorization and \
        authorization.lower().startswith("bearer ") else ""
    if x_api_key or (bearer and is_api_key(bearer)):
        raise Refused(403, "the arbiter watcher's key is made, listed and revoked by a person: "
                      "an API key cannot", rule_id=ARBITER_KEY_PERSON_RULE,
                      hint="a server admin does it from the settings page")
    user = get_current_user(request=request, authorization=authorization, db=db)
    if not code_sync.is_box_admin(db, user):
        raise Refused(403, "only a server admin can manage the arbiter watcher's key",
                      rule_id=ARBITER_KEY_ADMIN_RULE,
                      hint="ask the server's operator, or an owner/admin of one of their projects")
    return user


class ArbiterKeyIn(BaseModel):
    name: str = Field(default="arbiter watcher", min_length=1, max_length=100)


def _watcher_key_out(db: Session, row: ApiKey) -> dict:
    reports = db.scalars(select(ArbiterWatcherReport).where(
        ArbiterWatcherReport.key_id == row.id).order_by(ArbiterWatcherReport.machine)).all()
    return {"id": row.id, "name": row.name, "prefix": row.prefix, "created_at": row.created_at,
            "last_used": row.last_used, "revoked": row.revoked, "revoked_at": row.revoked_at,
            "watchers": [{"machine": r.machine, "model": r.model,
                          "check_every_seconds": r.check_every_seconds,
                          "last_checked_at": r.last_checked_at} for r in reports]}


@router.post("/arbiter/keys", status_code=201)
def make_arbiter_key(
    body: ArbiterKeyIn,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Make the whole-server arbiter watcher's key. A signed-in server admin only. The key has
    no project and does not expire; its plaintext (`plaintext`) is in this reply and nowhere
    else, and the audit event carries the id and name only."""
    user = _watcher_key_admin(request, authorization, x_api_key, db)
    row, raw = generate_watcher_key(db, user.id, body.name.strip() or "arbiter watcher")
    events_svc.record_user(db, user, action="make_arbiter_watcher_key", target_type="api_key",
                           target_id=row.id, meta={"name": row.name})
    return {**_watcher_key_out(db, row), "plaintext": raw}


@router.get("/arbiter/keys")
def list_arbiter_keys(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """The watcher keys, with their last use and what each watcher reported. Never a plaintext."""
    _watcher_key_admin(request, authorization, x_api_key, db)
    rows = db.scalars(select(ApiKey).where(ApiKey.arbiter_watcher.is_(True))
                      .order_by(ApiKey.created_at.desc())).all()
    return [_watcher_key_out(db, r) for r in rows]


@router.delete("/arbiter/keys/{key_id}", status_code=204)
def revoke_arbiter_key(
    key_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    """Revoke a watcher key; it stops working on its next call. Idempotent."""
    user = _watcher_key_admin(request, authorization, x_api_key, db)
    row = db.get(ApiKey, key_id)
    if row is None or not row.arbiter_watcher:
        raise HTTPException(404, "key not found")
    mark_revoked(row, "person", user_id=user.id)
    db.commit()
    events_svc.record_user(db, user, action="revoke_arbiter_watcher_key", target_type="api_key",
                           target_id=row.id, meta={"name": row.name})
