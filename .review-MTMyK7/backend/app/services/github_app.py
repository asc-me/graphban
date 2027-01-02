"""The org's own GitHub App, connected to this box (GRPH-2631, PRD-134).

A drain's GitHub traffic runs as one person today: every host, every drain and that person's
own work draw from one 5,000/hour allowance. An App installation has its own. This module is
the connection — the manifest flow that creates the App in the operator's own org, the private
key stored encrypted on the box, and the per-repository answer to "can the App reach it".
Minting installation tokens for drain hosts is GRPH-2632 and is not here.

Three rules this module holds:

- **The key never leaves.** `view` returns a fingerprint, never the PEM, and there is no route
  that reads the stored key back. Rotation is a person pasting a new one, not the box minting.
- **The manifest's permissions are exactly the six drains need.** `PERMISSIONS` is the one
  spelling; the manifest sent to GitHub and the permissions shown on the page read the same
  constant, so the page cannot claim a narrower App than the one it asked GitHub to create.
- **An unchecked repository is not an unreachable one.** `unknown` (GitHub could not be asked)
  is a different answer from `not_installed` (GitHub said no), and a project with no repository
  recorded is neither. The quiet reading is always the reassuring one, so each is named.
"""
# area: cloud
from __future__ import annotations

import hashlib
import hmac
import re
import secrets as pysecrets
from datetime import datetime, timedelta, timezone

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import GitHubApp, Installation, Project, utcnow
from app.security import secrets

SINGLETON_ID = "box"

#: The least drains need, and nothing else (PRD-134, "The org's GitHub App" 3). Contents and
#: Pull requests write so a drain can push a branch, open a PR and merge; Checks, Actions
#: and Commit statuses read so the box can read a head's CI (a private repo refuses the
#: status route without the last, GRPH-3382); Metadata read is what every GitHub App carries.
#: A release is a person's act outside any drain, so nothing here grants what a release needs.
PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "pull_requests": "write",
    "checks": "read",
    "actions": "read",
    "statuses": "read",
    "metadata": "read",
}


def without_statuses(permissions: dict[str, str]) -> dict[str, str]:
    """`permissions` less Commit statuses, for a mint GitHub refused (422) because an App
    connected before that permission was asked for does not hold it (GRPH-3382)."""
    return {k: v for k, v in permissions.items() if k != "statuses"}


def _missing_permissions(granted: object) -> list[str]:
    """The permissions `PERMISSIONS` asks for that an installation's own list lacks or holds
    at a lower level. A non-dict answer says nothing, so nothing is named."""
    if not isinstance(granted, dict):
        return []
    rank = {"read": 1, "write": 2, "admin": 3}
    return sorted(k for k, v in PERMISSIONS.items()
                  if rank.get(str(granted.get(k) or ""), 0) < rank.get(v, 0))


#: How GitHub's own page names a permission, for the sentence that says what to approve.
PERMISSION_LABELS = {"statuses": "Commit statuses: Read", "checks": "Checks: Read",
                     "actions": "Actions: Read", "contents": "Contents: Read and write",
                     "pull_requests": "Pull requests: Read and write",
                     "metadata": "Metadata: Read"}

API = "https://api.github.com"
GITHUB = "https://github.com"
#: GitHub's own ceiling for an App JWT is ten minutes.
_JWT_TTL_SECONDS = 600
#: A manifest flow the operator abandoned must not stay redeemable forever.
MANIFEST_TTL_SECONDS = 900
_TIMEOUT = 10.0

#: `host/owner/name`, the shape `projects.normalize_repo_url` stores.
_REPO = re.compile(r"^([^/]+)/([^/]+)/([^/]+)$")


class GitHubAppError(Exception):
    """A refusal the operator can act on, with the reason in the message."""


def get_row(db: Session) -> GitHubApp | None:
    return db.get(GitHubApp, SINGLETON_ID)


def _row(db: Session) -> GitHubApp:
    row = get_row(db)
    if row is None:
        row = GitHubApp(id=SINGLETON_ID)
        db.add(row)
        db.flush()
    return row


def connected(row: GitHubApp | None) -> bool:
    """An App id AND a key. One without the other is a half-finished flow, not a connection:
    the id alone cannot sign a JWT, and a key alone names no App."""
    return bool(row is not None and row.app_id and row.private_key)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands a timezone column back naive, Postgres aware. Both are UTC, and comparing
    either against `utcnow()` without this raises on one engine and not the other."""
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _iso(dt: datetime | None) -> str | None:
    aware = _aware(dt)
    return aware.isoformat() if aware is not None else None


# ---- the key --------------------------------------------------------------------------------


def fingerprint(pem: str) -> str:
    """`SHA256:AA:BB:…` over the DER public key — the same fingerprint GitHub shows for a
    private key, so a person can compare the box's copy against the one in their org.

    Refuses anything that is not an unencrypted PEM private key: storing a blob that cannot
    sign would connect an App that can never act.
    """
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError, UnicodeError) as exc:
        raise GitHubAppError(
            "that is not an unencrypted PEM private key — paste the whole file GitHub gave "
            "you, including the BEGIN and END lines") from exc
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    digest = hashlib.sha256(der).hexdigest().upper()
    return "SHA256:" + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _store_key(row: GitHubApp, pem: str) -> None:
    row.private_key = secrets.encrypt(pem)
    row.key_fingerprint = fingerprint(pem)
    row.key_updated_at = utcnow()


def rotate_key(db: Session, *, pem: str) -> GitHubApp:
    """A person generated a new private key on GitHub and pastes it here. The App id does not
    move: rotation replaces the key, it does not create a second App."""
    row = get_row(db)
    if not connected(row):
        raise GitHubAppError("no GitHub App is connected to this box — create one first")
    _store_key(row, pem.strip() + "\n")
    seat_installation(db, row)
    db.commit()
    db.refresh(row)
    return row


def app_jwt(row: GitHubApp) -> str:
    """The App's own JWT, for the app-level routes (`/repos/…/installation`). Not an
    installation token: those are minted for drain hosts by GRPH-2632."""
    pem = secrets.decrypt(row.private_key)
    if not pem:
        raise GitHubAppError(
            "the stored private key could not be read — SECRET_ENCRYPTION_KEY may have been "
            "rotated. Paste the key again on this page.")
    now = utcnow()
    return jwt.encode(
        {"iat": int(now.timestamp()) - 60, "exp": int(now.timestamp()) + _JWT_TTL_SECONDS,
         "iss": row.app_id},
        pem, algorithm="RS256")


# ---- the manifest flow ----------------------------------------------------------------------


def _base_url() -> str:
    return (settings.app_base_url or "").rstrip("/")


#: Where an App can be created: an organization, or the operator's own personal account
#: (GRPH-3051 — an outside builder posts review verdicts from an App under their own account).
ACCOUNT_TYPES = ("org", "user")


def manifest(db: Session, *, org: str = "", name: str, started_by: str = "",
             account: str = "org") -> dict:
    """Prepare the manifest and the one-click URL the operator opens on GitHub.

    `account="org"` creates the App in the organization `org`; `account="user"` creates it
    under whichever personal account is signed in to GitHub when the operator opens the URL
    (`org` is then optional and only shown back). Either way the App is private
    (`public: False`), so it can be installed only on the account that owns it.

    No `hook_attributes` and no `default_events`: nothing here needs a webhook. The box reads
    CI by polling (services/ci_pull.py), and a webhook would need an inbound route GitHub can
    reach — which a box behind NAT does not have.
    """
    org = (org or "").strip()
    name = (name or "").strip()
    account = (account or "org").strip().lower()
    if account not in ACCOUNT_TYPES:
        raise GitHubAppError(f"account must be one of {list(ACCOUNT_TYPES)}")
    if account == "org" and not org:
        raise GitHubAppError("name the GitHub organization the App should be created in, or "
                             "create it under your personal account instead")
    if not name:
        raise GitHubAppError("name the App — GitHub requires a name and it must be unique")
    base = _base_url()
    if not base:
        raise GitHubAppError(
            "APP_BASE_URL is not set, so GitHub has nowhere to send the App's key back to")

    row = _row(db)
    state = pysecrets.token_urlsafe(24)
    row.manifest_state = state
    row.manifest_org = org
    row.manifest_started_by = started_by
    row.manifest_expires_at = utcnow() + timedelta(seconds=MANIFEST_TTL_SECONDS)
    db.commit()

    redirect_url = f"{base}/api/settings/github-app/callback"
    body = {
        "name": name,
        "url": base,
        "redirect_url": redirect_url,
        # After the person installs the App, GitHub sends them back to the page that lists
        # their repositories and whether the App reaches each one.
        "setup_url": f"{base}/settings/deployment/github",
        "public": False,
        "default_permissions": dict(PERMISSIONS),
    }
    return {
        "url": (f"{GITHUB}/settings/apps/new?state={state}" if account == "user"
                else f"{GITHUB}/organizations/{org}/settings/apps/new?state={state}"),
        "account": account,
        "manifest": body,
        "state": state,
        "redirect_url": redirect_url,
        "expires_at": _iso(row.manifest_expires_at),
    }


def _exchange(code: str) -> dict:
    """GitHub's one-shot conversion of a manifest code into the App's id and private key."""
    try:
        resp = httpx.post(f"{API}/app-manifests/{code}/conversions",
                          headers={"Accept": "application/vnd.github+json"}, timeout=_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        raise GitHubAppError(
            f"the box could not reach GitHub to finish creating the App: "
            f"{type(exc).__name__}") from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    if status not in (200, 201):
        raise GitHubAppError(
            f"GitHub refused the manifest code ({status}) — it is single-use and expires "
            "quickly. Start the flow again from this page.")
    try:
        body = resp.json()
    except (ValueError, TypeError) as exc:
        raise GitHubAppError("GitHub's answer could not be read") from exc
    if not isinstance(body, dict):
        raise GitHubAppError("GitHub's answer could not be read")
    return body


def complete_manifest(db: Session, *, code: str, state: str) -> GitHubApp:
    """The callback GitHub redirects the operator's browser to.

    The state is the whole authentication of this call: the redirect carries no bearer token,
    so a code arriving without the state this box issued is not the operator's flow. It is
    single-use and expiring for the same reason.
    """
    row = get_row(db)
    if row is None or not row.manifest_state:
        raise GitHubAppError("no GitHub App flow is in progress on this box")
    if not hmac.compare_digest(row.manifest_state, state or ""):
        raise GitHubAppError("this callback does not match the flow this box started")
    if _aware(row.manifest_expires_at) is None or _aware(row.manifest_expires_at) < utcnow():
        row.manifest_state = ""
        db.commit()
        raise GitHubAppError("the GitHub App flow expired — start it again from this page")
    if not code:
        raise GitHubAppError("GitHub sent no manifest code")

    body = _exchange(code)
    app_id = str(body.get("id") or "")
    pem = str(body.get("pem") or "")
    if not app_id or not pem:
        raise GitHubAppError("GitHub's answer carried no App id or private key")
    owner = body.get("owner") or {}
    row.app_id = app_id
    row.slug = str(body.get("slug") or "")
    row.name = str(body.get("name") or "")
    row.owner = str(owner.get("login") or row.manifest_org)
    row.html_url = str(body.get("html_url") or "")
    _store_key(row, pem)
    # Single-use: a replayed callback must not overwrite a connected App.
    row.manifest_state = ""
    row.manifest_expires_at = None
    # A new App reaches nothing until it is installed; the old App's answers are not its own.
    row.reach = {}
    row.reach_checked_at = None
    row.reach_problem = ""
    seat_installation(db, row)
    db.commit()
    db.refresh(row)
    return row


def disconnect(db: Session) -> GitHubApp | None:
    """Forget the App and its key. The App itself keeps existing in the org — deleting it is a
    person's act on GitHub, and this box cannot do it for them."""
    row = get_row(db)
    if row is None:
        return None
    unseat_installation(db)
    db.delete(row)
    db.commit()
    return None


# ---- the installation record (GRPH-2856, GRPH-P136 "GitHub") -------------------------------
#
# This App is the `github` connector on the `forge` shelf. It is seated on the one installation
# record every connector shares — not a second App, and not a second record of its own. The
# box holds the key (`holder="box"`, this deployment), so the row is found by that: connector
# `github`, held by this box. Its grants are the repositories the App installation reaches.

#: The connector and shelf this App is seated as. One spelling, read by the seat and its tests.
CONNECTOR = "github"
SHELF = "forge"


def seated_installation(db: Session) -> Installation | None:
    """The installation record this box's App is seated on, or None.

    A `github` row held by this box. A catalog row the org holds, or one another box holds, is
    not this App's: the key it was minted with is not the one stored here."""
    from app.services.registration import deployment_id

    me = deployment_id(db)
    return db.scalars(
        select(Installation)
        .where(Installation.connector == CONNECTOR, Installation.holder == "box",
               Installation.holder_deployment_id == me)
        .order_by(Installation.created_at, Installation.id)
    ).first()


def _reached_grants(db: Session, row: GitHubApp, seated: Installation | None) -> list[dict]:
    """One grant per project whose repository the App installation reaches.

    `reachable` is granted. `not_installed` is GitHub saying no, so it is not a grant. An
    answer of `unknown` — GitHub could not be asked — is not a no either: a grant the record
    already carried for that repository is kept, read as `unknown`, and none is invented."""
    held = {(g.project_id, g.repo_url) for g in seated.grants} if seated is not None else set()
    answers = row.reach or {}
    grants: list[dict] = []
    for project in db.scalars(select(Project).order_by(Project.name)).all():
        parsed = _repository(project)
        if parsed is None or parsed[0] != "github.com":
            continue
        repo_url = "/".join(parsed)
        answer = answers.get(f"{parsed[1]}/{parsed[2]}")
        state = str(answer.get("state") or "unknown") if isinstance(answer, dict) else "unknown"
        if state == "reachable":
            grants.append({"project_id": project.id, "repo_url": repo_url, "reach": "reachable"})
        elif state == "unknown" and (project.id, repo_url) in held:
            grants.append({"project_id": project.id, "repo_url": repo_url, "reach": "unknown"})
    return grants


def seat_installation(db: Session, row: GitHubApp) -> Installation | None:
    """Seat the connected App on the installation record, or bring that seat up to date.

    connector `github`, shelf `forge`, holder this box, the App's owner as the account, the
    manifest's permissions, the key's fingerprint (never the key), and the repositories the
    App installation reaches as the grants. A row that is not connected seats nothing.
    Flushes; the caller commits."""
    from app.services import projects

    if not connected(row):
        return None
    seated = seated_installation(db)
    return projects.save_installation(
        db, connector=CONNECTOR, shelf=SHELF, account_label=row.owner or "",
        permissions=sorted(PERMISSIONS), key_fingerprint=row.key_fingerprint or None,
        holder="box", grants=_reached_grants(db, row, seated),
        installation_id=seated.id if seated is not None else None)


def unseat_installation(db: Session) -> None:
    """Disconnecting forgets the App's key, so the seat it held goes too — a record that
    still read "github, held by this box" would name a key the box no longer has. A seat the
    console already holds a version of (`base_hash` set) is the org's catalog row as well as
    this box's: it is left for the catalog to retire, with no fingerprint, since the key that
    fingerprint named is gone."""
    seated = seated_installation(db)
    if seated is None:
        return
    if seated.base_hash is None:
        # Its cached tokens were minted with the forgotten key; they go with the row.
        from sqlalchemy import delete

        from app.models import InstallationToken
        db.execute(delete(InstallationToken).where(InstallationToken.installation_id == seated.id))
        db.delete(seated)
    else:
        seated.key_fingerprint = None
    db.flush()


# ---- reach ----------------------------------------------------------------------------------


def _repository(project: Project) -> tuple[str, str, str] | None:
    """`(host, owner, name)` from the project's recorded repository, or None."""
    match = _REPO.match((project.repo_url or "").strip())
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def ask_installation(jwt_token: str, owner: str, repo: str) -> dict:
    """One repository, one call: `GET /repos/{owner}/{repo}/installation`.

    200 is an installation the App can act through; 404 is GitHub saying the App is not
    installed there. Everything else is a failure to ask, which is `unknown` — never 404's
    answer, because "the App cannot reach it" and "we could not find out" lead a person to
    different acts.
    """
    url = f"{API}/repos/{owner}/{repo}/installation"
    try:
        resp = httpx.get(url, headers={"Authorization": f"Bearer {jwt_token}",
                                       "Accept": "application/vnd.github+json"},
                         timeout=_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        return {"state": "unknown", "installation_id": "",
                "detail": f"the box could not reach GitHub: {type(exc).__name__}"}
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 404:
        return {"state": "not_installed", "installation_id": "",
                "detail": "the App is not installed on this repository"}
    if status == 200:
        try:
            body = resp.json()
        except (ValueError, TypeError):
            body = None
        installation = body.get("id") if isinstance(body, dict) else None
        if installation is None:
            return {"state": "unknown", "installation_id": "",
                    "detail": "GitHub's answer carried no installation"}
        out = {"state": "reachable", "installation_id": str(installation), "detail": ""}
        if isinstance(body, dict) and isinstance(body.get("permissions"), dict):
            out["missing_permissions"] = _missing_permissions(body["permissions"])
        return out
    if status in (403, 429):
        return {"state": "unknown", "installation_id": "",
                "detail": f"GitHub rate limited the check ({status})"}
    if status == 401:
        return {"state": "unknown", "installation_id": "",
                "detail": "GitHub refused the App's key (401) — it may have been rotated or revoked"}
    return {"state": "unknown", "installation_id": "",
            "detail": f"GitHub answered {status}"}


def check_reach(db: Session) -> dict:
    """Ask GitHub, once per distinct repository, whether the App's installation reaches it.

    An explicit call rather than a read on every page view: the App's allowance is the thing
    this PRD exists to protect, and opening a settings page must not spend it.
    """
    row = get_row(db)
    if not connected(row):
        raise GitHubAppError("no GitHub App is connected to this box — create one first")
    try:
        token = app_jwt(row)
    except GitHubAppError as exc:
        row.reach_problem = str(exc)
        row.reach_checked_at = utcnow()
        row.reach = {}
        seat_installation(db, row)
        db.commit()
        return view(db)

    answers: dict[str, dict] = {}
    for project in db.scalars(select(Project).order_by(Project.name)).all():
        parsed = _repository(project)
        if parsed is None:
            continue
        host, owner, name = parsed
        if host != "github.com":
            answers[f"{owner}/{name}"] = {
                "state": "not_github", "installation_id": "",
                "detail": f"{host} is not GitHub, so a GitHub App cannot reach it"}
            continue
        key = f"{owner}/{name}"
        if key not in answers:
            answers[key] = ask_installation(token, owner, name)
    row.reach = answers
    row.reach_problem = ""
    row.reach_checked_at = utcnow()
    seat_installation(db, row)
    db.commit()
    return view(db)


def _project_reach(row: GitHubApp | None, project: Project) -> dict:
    parsed = _repository(project)
    if parsed is None:
        return {"state": "no_repository", "installation_id": "",
                "detail": "this project has no repository recorded"}
    host, owner, name = parsed
    if host != "github.com":
        return {"state": "not_github", "installation_id": "",
                "detail": f"{host} is not GitHub, so a GitHub App cannot reach it"}
    if row is None or row.reach_checked_at is None:
        return {"state": "unknown", "installation_id": "",
                "detail": "not checked yet"}
    stored = (row.reach or {}).get(f"{owner}/{name}")
    if not isinstance(stored, dict):
        return {"state": "unknown", "installation_id": "", "detail": "not checked yet"}
    missing = [str(m) for m in stored.get("missing_permissions") or []]
    detail = str(stored.get("detail") or "")
    if missing:
        names = ", ".join(PERMISSION_LABELS.get(m, m) for m in missing)
        detail = (f"the installation lacks {names}; approve the App's new permissions on "
                  "GitHub (the App's installation page, then Review request)")
    return {"state": str(stored.get("state") or "unknown"),
            "installation_id": str(stored.get("installation_id") or ""),
            "detail": detail, "missing_permissions": missing}


def view(db: Session) -> dict:
    """The whole panel in one response. The private key is not in it, in any form."""
    row = get_row(db)
    is_connected = connected(row)
    pending = bool(row is not None and row.manifest_state
                   and _aware(row.manifest_expires_at) is not None
                   and _aware(row.manifest_expires_at) >= utcnow())
    state = "connected" if is_connected else ("pending" if pending else "not_connected")
    projects = []
    for project in db.scalars(select(Project).order_by(Project.name)).all():
        parsed = _repository(project)
        projects.append({
            "project_id": project.id,
            "name": project.name,
            "tag": project.tag,
            "repository": "/".join(parsed[1:]) if parsed else "",
            **_project_reach(row, project),
        })
    return {
        "state": state,
        "permissions": dict(PERMISSIONS),
        "app": None if not is_connected else {
            "app_id": row.app_id,
            "slug": row.slug,
            "name": row.name,
            "owner": row.owner,
            "html_url": row.html_url,
            "key_set": bool(row.private_key),
            "key_fingerprint": row.key_fingerprint,
            "key_updated_at": _iso(row.key_updated_at),
            "install_url": f"{row.html_url}/installations/new" if row.html_url else "",
        },
        "manifest": None if not pending else {
            "org": row.manifest_org,
            "expires_at": _iso(row.manifest_expires_at),
        },
        "projects": projects,
        "installation": _installation_view(db) if is_connected else None,
        "reach_checked_at": _iso(row.reach_checked_at) if row is not None else None,
        "reach_problem": row.reach_problem if row is not None else "",
    }


def _installation_view(db: Session) -> dict | None:
    """The installation record the App is seated on, as the panel shows it."""
    seated = seated_installation(db)
    if seated is None:
        return None
    return {
        "id": seated.id,
        "connector": seated.connector,
        "shelf": seated.shelf,
        "holder": seated.holder,
        "grants": [{"project_id": g.project_id, "repo_url": g.repo_url, "reach": g.reach}
                   for g in seated.grants],
    }
