"""The GitLab connector is a service account (GRPH-2859, GRPH-P136 "GitLab").

The connector is a GitLab **service account on the top-level group**, added only to the
projects the installation grants. When this box is the holder it stores that account's token
encrypted (`gitlab_service_accounts`, through `security.secrets`); no API returns the token,
only its fingerprint and the expiry GitLab reports for it. The page shows that expiry and
offers rotation, and **rotation requires the current fingerprint**: a caller that cannot name
the token it replaces is refused and nothing changes.

**Membership is GitLab's answer, not a local filter.** Each granted project is checked with
GitLab (`GET /projects/:id/members/all/:user_id`): a member is `reachable`, a project the
account is not a member of is `unreachable`, and anything GitLab did not decide stays
`unknown`. The check runs when the token is stored and when it is rotated.

**Minting.** The holder creates a project access token on the granted project with the stored
service-account token on every mint (`POST /projects/:id/access_tokens`). GitLab counts a
project token's expiry in whole days, so it would let the token live until tomorrow; the
holder never hands it out for longer than `TOKEN_MAX_TTL` (one hour). The handed-out
`expires_at` is the earlier of the two, and the box's cache (`installation_sync.forge_token`)
keeps it no longer than that.

A group access token and a person's PAT are not this connector; refusing them at consent is
GRPH-2860. The token never travels in the catalog body: it arrives on the credential call.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy.orm import Session

from app.models import GitLabServiceAccount, Installation, utcnow
from app.security import secrets
from app.services import projects

DEFAULT_BASE_URL = "https://gitlab.com"
API_PREFIX = "/api/v4"
TIMEOUT = 10.0
#: A token the holder hands out never outlives this, counted from the mint.
TOKEN_MAX_TTL = timedelta(hours=1)
#: What a minted project access token may do: push branches and open merge requests.
MINT_SCOPES = ("api", "write_repository")
#: Developer: can push a branch and open a merge request, cannot change the project.
MINT_ACCESS_LEVEL = 30
#: GitLab's own error text is quoted up to this many characters.
GITLAB_ERROR_MAX = 300

UNREACHABLE = "gitlab_unreachable"
RATE_LIMITED = "gitlab_rate_limited"
#: Rotation named a fingerprint that is not the stored token's.
FINGERPRINT_MISMATCH = "gitlab_fingerprint_mismatch"


class GitLabError(Exception):
    """A refusal with a stable `code` and a sentence a person can act on. Never carries a
    token. `gitlab_error` is GitLab's own error text when it gave one."""

    def __init__(self, code: str, detail: str, *, gitlab_error: str = ""):
        self.code, self.detail, self.gitlab_error = code, detail, gitlab_error
        super().__init__(detail)


# ---- small helpers --------------------------------------------------------------------------


def token_fingerprint(token: str) -> str:
    """`SHA256:AA:BB:…` over the token, as the other connectors spell a fingerprint. Names the
    token without revealing it."""
    digest = hashlib.sha256(token.encode()).hexdigest().upper()
    return "SHA256:" + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def _base_url(raw: str | None) -> str:
    value = (raw or "").strip().rstrip("/") or DEFAULT_BASE_URL
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/"):
        raise GitLabError("gitlab_base_url_invalid",
                          f"the GitLab URL must be https://host, not {value!r}")
    return f"https://{parts.netloc.lower()}"


def _host(base_url: str) -> str:
    return (urlsplit(base_url).hostname or "").lower()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _aware(dt).astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z")


def _gitlab_expiry(value: object) -> datetime | None:
    """GitLab's `expires_at`: a date (`2027-01-01`, the token stops at 00:00 UTC that day) or
    a timestamp. None when it named none or it does not parse."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        if len(value) == 10:
            d = date.fromisoformat(value)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def gitlab_error_text(resp: httpx.Response, *, never: tuple[str, ...] = ()) -> str:
    """GitLab's own error text (`message`, `error`, `error_description`), one line, at most
    `GITLAB_ERROR_MAX` characters. Any string in `never` (a token) is cut out."""
    text = ""
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        for name in ("message", "error", "error_description"):
            value = data.get(name)
            if isinstance(value, (dict, list)):
                value = str(value)
            if isinstance(value, str) and value.strip():
                text = value
                break
    for secret in never:
        if secret:
            text = text.replace(secret, "[removed]")
    text = " ".join(text.split())
    if len(text) > GITLAB_ERROR_MAX:
        text = text[:GITLAB_ERROR_MAX - 1].rstrip() + "…"
    return text


def _call(method: str, base_url: str, path: str, token: str, *, json_body: dict | None = None,
          transport: httpx.BaseTransport | None = None) -> httpx.Response:
    """One GitLab API request with `token`. Raises `GitLabError` for no answer, a 5xx, a rate
    limit and a 401; returns every other answer for the caller to read."""
    try:
        with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
            resp = client.request(method, base_url + API_PREFIX + path, json=json_body,
                                  headers={"PRIVATE-TOKEN": token,
                                           "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise GitLabError(UNREACHABLE, f"GitLab could not be reached ({type(exc).__name__}). "
                                       "Try again.") from None
    said = gitlab_error_text(resp, never=(token,))
    quoted = f' GitLab said: "{said}".' if said else ""
    if resp.status_code >= 500:
        raise GitLabError(UNREACHABLE, f"GitLab could not be reached (it answered "
                                       f"{resp.status_code}). Try again.", gitlab_error=said)
    if resp.status_code == 429:
        raise GitLabError(RATE_LIMITED, f"GitLab rate-limited the service account.{quoted}",
                          gitlab_error=said)
    if resp.status_code == 401:
        raise GitLabError("gitlab_refused", f"GitLab refused the service-account token "
                                            f"(401).{quoted} It may be revoked or expired.",
                          gitlab_error=said)
    return resp


def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _not_ok(resp: httpx.Response, what: str, token: str) -> GitLabError:
    said = gitlab_error_text(resp, never=(token,))
    quoted = f' GitLab said: "{said}".' if said else ""
    return GitLabError("gitlab_error", f"GitLab answered {resp.status_code} to {what}.{quoted}",
                       gitlab_error=said)


# ---- what GitLab says about the token -------------------------------------------------------


@dataclass
class Account:
    id: str
    username: str
    expires_at: datetime | None


def whoami(base_url: str, token: str, *,
           transport: httpx.BaseTransport | None = None) -> Account:
    """The account the token acts as, and the expiry GitLab reports for the token."""
    resp = _call("GET", base_url, "/user", token, transport=transport)
    if resp.status_code != 200:
        raise _not_ok(resp, "the account lookup", token)
    user = _json(resp)
    if user.get("id") in (None, "") or not isinstance(user.get("username"), str):
        raise GitLabError("gitlab_error", "GitLab answered the account lookup without an account")
    expires_at = None
    resp = _call("GET", base_url, "/personal_access_tokens/self", token, transport=transport)
    if resp.status_code == 200:
        expires_at = _gitlab_expiry(_json(resp).get("expires_at"))
    return Account(id=str(user["id"]), username=user["username"], expires_at=expires_at)


def _project_path(base_url: str, repo_url: str) -> str | None:
    """The GitLab project path of a granted `host/group/…/project`, or None for another host."""
    host, _, path = repo_url.partition("/")
    return path if host == _host(base_url) and path else None


def member_reach(base_url: str, token: str, account_id: str, repo_url: str, *,
                 transport: httpx.BaseTransport | None = None) -> str:
    """GitLab's answer on whether the account is a member of the project: `reachable`,
    `unreachable` (GitLab said it is not, or the project is not visible to it), or `unknown`
    (GitLab did not decide: no answer, a rate limit, another host)."""
    path = _project_path(base_url, repo_url)
    if path is None:
        return projects.UNKNOWN
    try:
        resp = _call("GET", base_url, f"/projects/{quote(path, safe='')}/members/all/"
                                      f"{quote(account_id, safe='')}", token,
                     transport=transport)
    except GitLabError as e:
        if e.code in (UNREACHABLE, RATE_LIMITED):
            return projects.UNKNOWN
        raise
    if resp.status_code == 200:
        return "reachable"
    if resp.status_code in (403, 404):
        return "unreachable"
    return projects.UNKNOWN


def _refresh_reach(inst: Installation, row: GitLabServiceAccount, token: str,
                   transport: httpx.BaseTransport | None) -> None:
    for grant in inst.grants:
        grant.reach = member_reach(row.base_url, token, row.account_id, grant.repo_url,
                                   transport=transport)


# ---- storing and rotating the token ---------------------------------------------------------


def _box_held_gitlab(db: Session, installation_id: str) -> Installation:
    inst = db.get(Installation, installation_id)
    if inst is None:
        raise GitLabError("not_installed", f"this box has no installation {installation_id!r}")
    if inst.connector != "gitlab":
        raise GitLabError("not_gitlab", f"installation {installation_id!r} is "
                                        f"{inst.connector!r}, not a GitLab installation")
    if inst.holder != "box":
        raise GitLabError("holder_elsewhere", f"installation {installation_id!r} is held by "
                                              f"the {inst.holder or 'unknown'} holder, not this box")
    return inst


def _write(row: GitLabServiceAccount, inst: Installation, token: str, account: Account) -> None:
    fp = token_fingerprint(token)
    row.account_id, row.account_username = account.id, account.username
    row.token, row.token_fingerprint = secrets.encrypt(token), fp
    row.token_expires_at = account.expires_at
    inst.key_fingerprint = fp
    if not inst.account_label:
        inst.account_label = f"{row.group_path} · {account.username}"


def store_token(db: Session, *, installation_id: str, group: str, token: str,
                base_url: str | None = None,
                transport: httpx.BaseTransport | None = None) -> GitLabServiceAccount:
    """Store the service account's token for a box-held GitLab installation. GitLab is asked
    which account the token is and when it expires, and every granted project's membership
    is checked with GitLab before the flush. Flushes; the caller commits.

    Refuses, writing nothing: a missing group or token, an installation that is not `gitlab`,
    one whose holder is not this box, and a token GitLab does not accept.
    """
    group, token = (group or "").strip().strip("/"), (token or "").strip()
    if not group or not token:
        raise GitLabError("gitlab_incomplete",
                          "a GitLab installation needs the top-level group and the "
                          "service-account token")
    base = _base_url(base_url)
    inst = _box_held_gitlab(db, installation_id)
    account = whoami(base, token, transport=transport)
    row = db.get(GitLabServiceAccount, installation_id)
    if row is None:
        row = GitLabServiceAccount(installation_id=installation_id)
        db.add(row)
    row.base_url, row.group_path = base, group
    _write(row, inst, token, account)
    _refresh_reach(inst, row, token, transport)
    db.flush()
    return row


def _stored_token(row: GitLabServiceAccount) -> str:
    token = secrets.decrypt(row.token)
    if not token:
        raise GitLabError("gitlab_token_unreadable",
                          "the stored GitLab token could not be read — SECRET_ENCRYPTION_KEY "
                          "may have been rotated. Store the token again.")
    return token


def rotate(db: Session, *, installation_id: str, current_fingerprint: str,
           token: str | None = None,
           transport: httpx.BaseTransport | None = None) -> GitLabServiceAccount:
    """Replace the stored service-account token. Flushes; the caller commits.

    `current_fingerprint` must be the stored token's fingerprint, or `FINGERPRINT_MISMATCH`
    is raised and nothing changes. With `token`, that token replaces the stored one, and it
    must act as the same service account. Without one, GitLab rotates the stored token itself
    (`POST /personal_access_tokens/self/rotate`): the old token stops working and the new one
    is stored. Membership is checked again either way.
    """
    inst = _box_held_gitlab(db, installation_id)
    row = db.get(GitLabServiceAccount, installation_id)
    if row is None:
        raise GitLabError("gitlab_token_missing",
                          f"this box holds no GitLab token for {installation_id!r}")
    if (current_fingerprint or "").strip() != row.token_fingerprint:
        raise GitLabError(FINGERPRINT_MISMATCH,
                          "rotation names the current token by its fingerprint, and the one "
                          "given is not the stored token's. Nothing was changed.")
    new = (token or "").strip()
    if new:
        account = whoami(row.base_url, new, transport=transport)
        if account.id != row.account_id:
            raise GitLabError("gitlab_other_account",
                              f"the new token acts as {account.username!r}, not the installed "
                              f"service account {row.account_username!r}. Nothing was changed.")
    else:
        old = _stored_token(row)
        resp = _call("POST", row.base_url, "/personal_access_tokens/self/rotate", old,
                     transport=transport)
        if resp.status_code not in (200, 201):
            raise _not_ok(resp, "the token rotation", old)
        data = _json(resp)
        new = data.get("token") if isinstance(data.get("token"), str) else ""
        if not new:
            raise GitLabError("gitlab_error", "GitLab answered the rotation without a token")
        account = Account(id=row.account_id, username=row.account_username,
                          expires_at=_gitlab_expiry(data.get("expires_at")))
    _write(row, inst, new, account)
    _refresh_reach(inst, row, new, transport)
    db.flush()
    return row


def holds_token(db: Session, installation_id: str) -> bool:
    return db.get(GitLabServiceAccount, installation_id) is not None


def account_view(db: Session, installation_id: str, *, now: datetime | None = None) -> dict | None:
    """What the page shows for a box-held GitLab token: the group, the account, the token's
    fingerprint and expiry. Never the token. None when this box holds no token."""
    row = db.get(GitLabServiceAccount, installation_id)
    if row is None:
        return None
    now = _aware(now or utcnow())
    expires = _aware(row.token_expires_at) if row.token_expires_at else None
    return {
        "base_url": row.base_url,
        "group": row.group_path,
        "account_username": row.account_username,
        "token_fingerprint": row.token_fingerprint,
        # None: GitLab named no expiry for the token.
        "token_expires_at": _iso(expires),
        "token_expired": bool(expires and expires <= now),
    }


# ---- minting --------------------------------------------------------------------------------


@dataclass
class GitLabToken:
    """A project access token the holder hands out. Never in a repr or a log."""

    token: str = field(repr=False)
    expires_at: datetime


def mint(db: Session, *, installation_id: str, repo_url: str,
         transport: httpx.BaseTransport | None = None,
         now: datetime | None = None) -> GitLabToken:
    """Create a project access token on `repo_url` with the stored service-account token.

    GitLab takes a project token's expiry as a date, so the earliest it allows is tomorrow;
    the handed-out `expires_at` is never later than `TOKEN_MAX_TTL` after the mint, whatever
    GitLab would allow. Raises `GitLabError` naming why when there is no token, the token no
    longer opens, the repository is on another host, or GitLab does not return a token.
    """
    now = _aware(now or utcnow())
    row = db.get(GitLabServiceAccount, installation_id)
    if row is None:
        raise GitLabError("gitlab_token_missing",
                          f"this box holds no GitLab token for {installation_id!r}")
    path = _project_path(row.base_url, repo_url)
    if path is None:
        raise GitLabError("gitlab_other_host", f"{repo_url} is not on {_host(row.base_url)}")
    token = _stored_token(row)
    asked = (now + timedelta(days=1)).date()
    resp = _call("POST", row.base_url, f"/projects/{quote(path, safe='')}/access_tokens", token,
                 json_body={"name": f"graphban-{installation_id}",
                            "scopes": list(MINT_SCOPES), "access_level": MINT_ACCESS_LEVEL,
                            "expires_at": asked.isoformat()},
                 transport=transport)
    if resp.status_code not in (200, 201):
        raise _not_ok(resp, "the project token request", token)
    data = _json(resp)
    minted = data.get("token")
    if not isinstance(minted, str) or not minted:
        raise GitLabError("gitlab_error", "GitLab answered without a project access token")
    expires_at = min(_gitlab_expiry(data.get("expires_at")) or now + TOKEN_MAX_TTL,
                     now + TOKEN_MAX_TTL)
    if expires_at <= now:
        raise GitLabError("gitlab_error", "GitLab answered with a token that has already expired")
    return GitLabToken(token=minted, expires_at=expires_at)
