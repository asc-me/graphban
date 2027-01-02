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
`unknown`. The check runs when the token is stored and when it is rotated, and again before a
mint on a grant stored `unreachable` or one GitLab refused (GRPH-2863): an `unreachable`
project is refused with that reason, never minted on, and a pipeline read GitLab answers
403/404 is the project being unreachable, never an empty pipeline list. The installation's
account label is the top-level group; reach is per granted project.

**Minting.** The holder creates a project access token on the granted project with the stored
service-account token on every mint (`POST /projects/:id/access_tokens`). GitLab takes a
project token's expiry as a date, so GitLab itself would let the token live until the next
midnight UTC. GitLab has no shorter expiry, so **the holder revokes the token itself**
(`DELETE /projects/:id/access_tokens/:token_id`):

- every mint writes a `gitlab_minted_tokens` row with GitLab's id for the token (never the
  token), committed before the token is returned. A token whose id GitLab did not give, or
  whose row could not be written, is not handed out;
- the handed-out `expires_at` is `TOKEN_MAX_TTL - REVOKE_SLACK` after the mint (55 minutes),
  or GitLab's own expiry when that is earlier. The box's cache
  (`installation_sync.forge_token`) keeps the token no longer than that;
- `revoke_due` revokes at GitLab every token whose `expires_at` has passed and deletes its
  row once GitLab answered. It runs on the leader's sweep timer (`main._question_sweep_pass`,
  every `QUESTION_SWEEP_SECONDS`, 60 by default) and at the start of every mint, so tokens
  do not pile up on the project even with the timer off. `REVOKE_SLACK` is the room the
  timer has: with it running, the credential is dead at GitLab inside `TOKEN_MAX_TTL` (one
  hour) of the mint;
- a revocation GitLab did not accept keeps its row and is tried again with a backoff until
  GitLab's own expiry passes. `account_view` counts those rows, so the page can say that a
  handed-out token is past its hour and still live.

**Only a service account's token is this connector (GRPH-2860).** GitLab's own answer to
`GET /user` decides which kind of token was pasted (`token_kind`): a group access token acts
as a bot named `group_<id>_bot_…`, a project access token as `project_<id>_bot_…`, and a
person's PAT as an account that is not a bot. Each is refused at consent and at a pasted
rotation, the refusal names the kind that was offered, and nothing is written. The token
never travels in the catalog body: it arrives on the credential call.
"""
# area: cloud
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import GitLabMintedToken, GitLabServiceAccount, Installation, utcnow
from app.security import secrets
from app.services import projects

DEFAULT_BASE_URL = "https://gitlab.com"
API_PREFIX = "/api/v4"
TIMEOUT = 10.0
#: A token the holder hands out is dead at GitLab within this, counted from the mint.
TOKEN_MAX_TTL = timedelta(hours=1)
#: The room the revocation timer has inside `TOKEN_MAX_TTL`: a token is handed out for this
#: much less than the hour, and its revocation is due the moment that passes.
REVOKE_SLACK = timedelta(minutes=5)
#: Minutes before a failed revocation is tried again: the first retry, the second, … The last
#: value repeats until GitLab's own expiry ends the token.
REVOKE_BACKOFF_MINUTES = (1, 2, 4, 8, 15)
#: Revocations one `revoke_due` pass makes at most. What is left is due on the next pass.
REVOKE_BATCH = 50
#: What a minted project access token may do: push branches and open merge requests.
MINT_SCOPES = ("api", "write_repository")
#: Developer: can push a branch and open a merge request, cannot change the project.
MINT_ACCESS_LEVEL = 30
#: GitLab's own error text is quoted up to this many characters.
GITLAB_ERROR_MAX = 300

log = logging.getLogger(__name__)

UNREACHABLE = "gitlab_unreachable"
#: GRPH-2863: GitLab says the service account is not a member of a granted project (or the
#: project is not visible to it). The grant is `unreachable`; nothing is minted or read for it.
PROJECT_UNREACHABLE = "gitlab_project_unreachable"
RATE_LIMITED = "gitlab_rate_limited"
#: Rotation named a fingerprint that is not the stored token's.
FINGERPRINT_MISMATCH = "gitlab_fingerprint_mismatch"
#: The pasted token is not a service account's: a group or project access token, or a PAT.
NOT_SERVICE_ACCOUNT = "gitlab_not_service_account"

#: The kinds of token `token_kind` tells apart. Only `SERVICE_ACCOUNT` is accepted.
SERVICE_ACCOUNT = "service_account"
GROUP_ACCESS_TOKEN = "group_access_token"  # nosec B105 — a token kind's name, not a credential
PROJECT_ACCESS_TOKEN = "project_access_token"  # nosec B105 — a token kind's name, not a credential
PERSONAL_ACCESS_TOKEN = "personal_access_token"  # nosec B105 — a token kind's name, not a credential
UNKNOWN_KIND = "unknown"
#: GitLab names the bot behind a group or project access token `group_<id>_bot_<hash>` /
#: `project_<id>_bot_<hash>`; that username cannot be chosen.
_GROUP_BOT = re.compile(r"^group_\d+_bot(_|$)")
_PROJECT_BOT = re.compile(r"^project_\d+_bot(_|$)")
_KIND_WORDS = {
    GROUP_ACCESS_TOKEN: "a group access token",
    PROJECT_ACCESS_TOKEN: "a project access token",
    PERSONAL_ACCESS_TOKEN: "a person's personal access token (PAT)",
    UNKNOWN_KIND: "a token GitLab did not say is a bot account's",
}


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


def token_kind(user: dict) -> str:
    """Which kind of token GitLab's `GET /user` answer is for. A group or project access token
    acts as GitLab's generated bot (`group_<id>_bot_…`, `project_<id>_bot_…`); a person's PAT
    acts as an account GitLab does not call a bot; any other bot account is a service account.
    An answer without `bot` is `unknown`: it decides nothing."""
    username = user.get("username") if isinstance(user.get("username"), str) else ""
    if _GROUP_BOT.match(username):
        return GROUP_ACCESS_TOKEN
    if _PROJECT_BOT.match(username):
        return PROJECT_ACCESS_TOKEN
    bot = user.get("bot")
    if bot is True:
        return SERVICE_ACCOUNT
    if bot is False:
        return PERSONAL_ACCESS_TOKEN
    return UNKNOWN_KIND


def whoami(base_url: str, token: str, *,
           transport: httpx.BaseTransport | None = None) -> Account:
    """The account the token acts as, and the expiry GitLab reports for the token. Refuses
    (`NOT_SERVICE_ACCOUNT`) a token that is not a service account's, naming the kind offered,
    before anything else is asked of GitLab."""
    resp = _call("GET", base_url, "/user", token, transport=transport)
    if resp.status_code != 200:
        raise _not_ok(resp, "the account lookup", token)
    user = _json(resp)
    if user.get("id") in (None, "") or not isinstance(user.get("username"), str):
        raise GitLabError("gitlab_error", "GitLab answered the account lookup without an account")
    kind = token_kind(user)
    if kind != SERVICE_ACCOUNT:
        raise GitLabError(NOT_SERVICE_ACCOUNT,
                          f"the token offered is {_KIND_WORDS[kind]} (it acts as "
                          f"{user['username']!r}), not the GitLab service account's token. "
                          "The GitLab connector is a service account on the top-level group: "
                          "paste that account's token. Nothing was written.")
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


def reach_reason(reach: str, username: str, repo_url: str) -> str | None:
    """Why a granted project has the reach it has, in words a person can act on. None when
    it is `reachable` (GRPH-2863)."""
    who = f"the service account {username!r}" if username else "the service account"
    if reach == "reachable":
        return None
    if reach == "unreachable":
        return (f"GitLab says {who} is not a member of {repo_url} (or cannot see it). "
                "Add it to that project in GitLab; until then nothing is minted or read there.")
    return f"GitLab has not answered whether {who} is a member of {repo_url}."


def _unreachable(username: str, repo_url: str) -> GitLabError:
    return GitLabError(PROJECT_UNREACHABLE, reach_reason("unreachable", username, repo_url))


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
    # GRPH-2863: the account label is the top-level group. Reach is per granted project.
    inst.account_label = row.group_path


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


#: GRPH-2861: the consent form names a field it refused by its own name.
CONSENT_INCOMPLETE = "gitlab_consent_incomplete"
#: GRPH-2861: GitLab said the service account is not a member of a named project.
NOT_A_MEMBER = "gitlab_not_a_member"
#: GRPH-2861: GitLab gave no answer on a named project's membership.
MEMBERSHIP_UNKNOWN = "gitlab_membership_unknown"
#: GRPH-2861: a named project is not a `host/group/…/project` on this GitLab.
PROJECT_INVALID = "gitlab_project_invalid"


def _consent_repo(base: str, raw: str) -> str:
    """A named GitLab project as `host/group/…/project`. A bare `group/project` is on the
    GitLab URL's host; a project on another host is refused, naming it."""
    value = (raw or "").strip()
    host = _host(base)
    first = value.split("/", 1)[0] if "://" not in value and "@" not in value else ""
    if first and "." not in first and ":" not in first:
        value = f"{host}/{value}"
    try:
        repo = projects.normalize_repo_url(value) or ""
    except ValueError:
        raise GitLabError(PROJECT_INVALID, f"the project {raw!r} is not a GitLab project path "
                                           "(group/project). Nothing was saved.") from None
    if _project_path(base, repo) is None:
        raise GitLabError(PROJECT_INVALID, f"the project {raw!r} is not on {host}. "
                                           "Nothing was saved.")
    return repo


def consent(db: Session, *, group: str, projects_named: list[dict], token: str,
            base_url: str | None = None, account_label: str = "",
            transport: httpx.BaseTransport | None = None) -> GitLabServiceAccount:
    """The box-held consent form (GRPH-2861): a new box-held GitLab installation on the named
    group and projects, holding the service account's token. Flushes; the caller commits.

    The group, the projects and the token are all mandatory: a missing one is refused
    (`CONSENT_INCOMPLETE`) naming the field, before GitLab is asked. There is no token-format
    check — GitLab's answer is the validation. GitLab is asked what kind of token it is
    (only a service account's is taken) and whether the account is a member of each named
    project. A project GitLab says the account is not a member of is refused (`NOT_A_MEMBER`)
    naming that project; one GitLab gave no answer on is refused (`MEMBERSHIP_UNKNOWN`)
    naming it. Every refusal comes before anything is written, so a refusal saves nothing.

    Each entry of `projects_named` is `{"project_id": <this box's project>, "repo_url":
    <the GitLab project, `group/project` or `host/group/project`>}`.
    """
    group = (group or "").strip().strip("/")
    token = (token or "").strip()
    named = [p if isinstance(p, dict) else {} for p in projects_named or []]
    named = [{"project_id": str(p.get("project_id") or "").strip(),
              "repo_url": str(p.get("repo_url") or "").strip()} for p in named]
    named = [p for p in named if p["project_id"] or p["repo_url"]]
    missing = [field for field, value in (("group", group), ("projects", named),
                                          ("token", token)) if not value]
    if missing:
        raise GitLabError(CONSENT_INCOMPLETE,
                          f"the GitLab consent needs the {_and(missing)}: "
                          f"{'it is' if len(missing) == 1 else 'they are'} missing. "
                          "Nothing was saved.")
    for p in named:
        if not p["project_id"] or not p["repo_url"]:
            which = "repo_url" if p["project_id"] else "project_id"
            raise GitLabError(CONSENT_INCOMPLETE,
                              f"the project {p['project_id'] or p['repo_url']!r} is missing "
                              f"its {'GitLab project' if which == 'repo_url' else 'Graphban project'}. "
                              "Nothing was saved.")
    base = _base_url(base_url)
    grants = []
    for p in named:
        repo = _consent_repo(base, p["repo_url"])
        if not _project_path(base, repo).startswith(group.lower() + "/"):
            raise GitLabError(PROJECT_INVALID,
                              f"the project {repo!r} is not under the group {group!r}. "
                              "Nothing was saved.")
        grants.append({"project_id": p["project_id"], "repo_url": repo})
    account = whoami(base, token, transport=transport)
    for g in grants:
        reach = member_reach(base, token, account.id, g["repo_url"], transport=transport)
        if reach == "unreachable":
            raise GitLabError(NOT_A_MEMBER,
                              f"GitLab says the service account {account.username!r} is not a "
                              f"member of the project {g['repo_url']!r}. Add it to that project "
                              "in GitLab, or leave the project out. Nothing was saved.")
        if reach != "reachable":
            raise GitLabError(MEMBERSHIP_UNKNOWN,
                              f"GitLab did not answer whether the service account "
                              f"{account.username!r} is a member of the project "
                              f"{g['repo_url']!r}. Try again. Nothing was saved.")
        g["reach"] = reach
    inst = projects.save_installation(db, connector="gitlab", shelf="forge", holder="box",
                                      account_label=account_label,
                                      permissions=list(MINT_SCOPES), grants=grants)
    row = GitLabServiceAccount(installation_id=inst.id, base_url=base, group_path=group)
    db.add(row)
    _write(row, inst, token, account)
    db.flush()
    return row


def _and(words: list[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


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
    inst = db.get(Installation, installation_id)
    expires = _aware(row.token_expires_at) if row.token_expires_at else None
    minted = GitLabMintedToken
    outstanding = db.scalar(select(func.count()).select_from(minted).where(
        minted.installation_id == installation_id)) or 0
    failed = db.scalar(select(func.count()).select_from(minted).where(
        minted.installation_id == installation_id, minted.attempts > 0)) or 0
    return {
        "base_url": row.base_url,
        "group": row.group_path,
        "account_username": row.account_username,
        "token_fingerprint": row.token_fingerprint,
        # None: GitLab named no expiry for the token.
        "token_expires_at": _iso(expires),
        "token_expired": bool(expires and expires <= now),
        # GRPH-2863: reach is per granted project, GitLab's answer, with the reason when it
        # is not `reachable` — an unreachable project is never an empty pipeline list.
        "projects": [{"project_id": g.project_id, "repo_url": g.repo_url,
                      "reach": g.reach or projects.UNKNOWN,
                      "reason": reach_reason(g.reach or projects.UNKNOWN,
                                             row.account_username, g.repo_url)}
                     for g in (inst.grants if inst is not None else [])],
        # Project tokens this box handed out and has not yet seen revoked at GitLab.
        "minted_tokens_outstanding": outstanding,
        # Of those, the ones past their window whose revocation GitLab has not accepted:
        # each is still live at GitLab until GitLab's own expiry (the next midnight UTC).
        "minted_revocations_failed": failed,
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

    GitLab takes a project token's expiry as a date, so the earliest it allows is tomorrow.
    The handed-out `expires_at` is `TOKEN_MAX_TTL - REVOKE_SLACK` after the mint, or GitLab's
    own expiry when that is earlier, and the token is revoked at GitLab when it passes
    (`revoke_due`). The row that revocation is made from is **committed here**, before the
    token is returned: a caller's rollback must not lose the record of a credential that is
    live at GitLab. Tokens of this installation that are already past their window are
    revoked first.

    Raises `GitLabError` naming why when there is no token, the token no longer opens, the
    repository is on another host, GitLab does not return a token and its id, or the row
    could not be written. In the last case the new token is revoked at once and not returned.

    A granted project the service account is not a member of is `PROJECT_UNREACHABLE`
    (GRPH-2863): a grant already `unreachable` is asked again first, and a mint GitLab
    refuses with 403/404 is checked with GitLab's membership answer; either way the grant is
    stored `unreachable` and the refusal names the project.
    """
    now = _aware(now or utcnow())
    row = db.get(GitLabServiceAccount, installation_id)
    if row is None:
        raise GitLabError("gitlab_token_missing",
                          f"this box holds no GitLab token for {installation_id!r}")
    base_url = row.base_url
    path = _project_path(base_url, repo_url)
    if path is None:
        raise GitLabError("gitlab_other_host", f"{repo_url} is not on {_host(base_url)}")
    token = _stored_token(row)
    inst = db.get(Installation, installation_id)
    grant = next((g for g in (inst.grants if inst is not None else [])
                  if g.repo_url == repo_url), None)
    if grant is not None and grant.reach == "unreachable":
        _recheck_reach(db, row, grant, token, transport)
    try:
        revoke_due(db, installation_id=installation_id, now=now, transport=transport)
    except SQLAlchemyError:  # what is still due stays on record for the timer
        db.rollback()
        log.warning("gitlab: revoking the due tokens of %s before a mint failed",
                    installation_id, exc_info=True)
    asked = (now + timedelta(days=1)).date()
    resp = _call("POST", base_url, f"/projects/{quote(path, safe='')}/access_tokens", token,
                 json_body={"name": f"graphban-{installation_id}",
                            "scopes": list(MINT_SCOPES), "access_level": MINT_ACCESS_LEVEL,
                            "expires_at": asked.isoformat()},
                 transport=transport)
    if resp.status_code in (403, 404) and grant is not None:
        _recheck_reach(db, row, grant, token, transport)
    if resp.status_code not in (200, 201):
        raise _not_ok(resp, "the project token request", token)
    if grant is not None and grant.reach != "reachable":
        grant.reach = "reachable"  # GitLab minted on it: the account reaches the project
    data = _json(resp)
    minted = data.get("token")
    if not isinstance(minted, str) or not minted:
        raise GitLabError("gitlab_error", "GitLab answered without a project access token")
    raw_id = data.get("id")
    token_id = (str(raw_id).strip()
                if isinstance(raw_id, (int, str)) and not isinstance(raw_id, bool) else None)
    if not token_id:
        # Without GitLab's id the token cannot be revoked when its window ends, so it would
        # live until GitLab's own expiry. It is dropped here and nobody receives it.
        raise GitLabError("gitlab_error",
                          "GitLab answered without the project access token's id, so the "
                          "token could not be revoked within the hour. It was not handed out.")
    gitlab_expiry = _gitlab_expiry(data.get("expires_at"))
    window_end = now + TOKEN_MAX_TTL - REVOKE_SLACK
    expires_at = min(gitlab_expiry or window_end, window_end)
    if expires_at <= now:
        raise GitLabError("gitlab_error", "GitLab answered with a token that has already expired")
    db.add(GitLabMintedToken(installation_id=installation_id, base_url=base_url,
                             repo_path=path, gitlab_token_id=token_id, minted_at=now,
                             revoke_at=expires_at, gitlab_expires_at=gitlab_expiry))
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        gone, why = _revoke(base_url, path, token_id, token, transport)
        log.error("gitlab: the minted token %s on %s could not be recorded for revocation; "
                  "revoked at once: %s", token_id, path, "yes" if gone else f"no ({why})")
        raise GitLabError("gitlab_mint_not_recorded",
                          "the new project access token could not be recorded for "
                          "revocation, so it was not handed out"
                          + ("." if gone else f", and revoking it at GitLab failed ({why}). "
                                              "GitLab ends it at the next midnight UTC.")
                          ) from None
    return GitLabToken(token=minted, expires_at=expires_at)


def _recheck_reach(db: Session, row: GitLabServiceAccount, grant, token: str,
                   transport: httpx.BaseTransport | None) -> None:
    """Ask GitLab again whether the account is a member of `grant`'s project and store the
    answer. Raises `PROJECT_UNREACHABLE` when GitLab says it is not; returns otherwise."""
    reach = member_reach(row.base_url, token, row.account_id, grant.repo_url,
                         transport=transport)
    if reach == grant.reach and reach != "unreachable":
        return
    grant.reach = reach
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        log.warning("gitlab: storing the reach of %s failed", grant.repo_url, exc_info=True)
    if reach == "unreachable":
        raise _unreachable(row.account_username, grant.repo_url)


def mark_unreachable(db: Session, inst: Installation, repo_url: str) -> None:
    """Store a granted project as `unreachable` after GitLab answered a read with 403/404
    (GRPH-2863). Flushes; the caller commits."""
    for g in inst.grants:
        if g.repo_url == repo_url:
            g.reach = "unreachable"
    db.flush()


# ---- revoking what was handed out -----------------------------------------------------------


def _revoke(base_url: str, path: str, token_id: str, sa_token: str,
            transport: httpx.BaseTransport | None) -> tuple[bool, str]:
    """Revoke one project access token at GitLab with the service-account token.

    `(True, "")` when GitLab says the token is gone: it revoked it (204), or it has no such
    token (404, already revoked). `(False, code)` for everything else, a 404 that names the
    *project* included: a project the service account no longer sees says nothing about the
    token, which is still live.
    """
    try:
        resp = _call("DELETE", base_url, f"/projects/{quote(path, safe='')}/access_tokens/"
                                         f"{quote(token_id, safe='')}", sa_token,
                     transport=transport)
    except GitLabError as e:
        return False, e.code
    if resp.status_code in (200, 202, 204):
        return True, ""
    if resp.status_code == 404:
        said = gitlab_error_text(resp, never=(sa_token,)).lower()
        if "project not found" in said:
            return False, "gitlab_project_not_visible"
        return True, ""
    return False, f"gitlab_answered_{resp.status_code}"


def _retry_after(attempts: int) -> timedelta:
    index = min(max(attempts, 1), len(REVOKE_BACKOFF_MINUTES)) - 1
    return timedelta(minutes=REVOKE_BACKOFF_MINUTES[index])


def revoke_due(db: Session, *, installation_id: str | None = None,
               now: datetime | None = None,
               transport: httpx.BaseTransport | None = None) -> dict:
    """Revoke at GitLab every handed-out token whose window has passed (`revoke_at <= now`),
    for one installation or for all. **Commits** after each token, so a later failure does
    not undo a revocation GitLab already made.

    A token GitLab revoked, or no longer has, loses its row. A token past GitLab's own expiry
    loses its row without a call. A revocation that failed keeps its row with `attempts`,
    `last_error` and a `retry_at`, and is counted in `failed`; when GitLab did not answer, was
    rate-limiting, or refused the service-account token, the installation's other tokens
    wait for the next pass. Never raises for a GitLab answer.

    Returns `{"revoked", "lapsed", "failed"}`.
    """
    now = _aware(now or utcnow())
    # Plain rows, read once: each token below ends in a commit, and another worker's pass may
    # delete a row in the meantime, so nothing here is a loaded object that would be re-read.
    query = select(GitLabMintedToken.__table__).where(GitLabMintedToken.revoke_at <= now)
    if installation_id is not None:
        query = query.where(GitLabMintedToken.installation_id == installation_id)
    due = db.execute(query.order_by(GitLabMintedToken.revoke_at, GitLabMintedToken.id)
                     .limit(REVOKE_BATCH)).all()
    out = {"revoked": 0, "lapsed": 0, "failed": 0}
    waiting: set[str] = set()  # installations whose GitLab gave no usable answer this pass
    for minted in due:
        row_id, iid = minted.id, minted.installation_id
        if minted.gitlab_expires_at and _aware(minted.gitlab_expires_at) <= now:
            outcome, why = "lapsed", ""
        elif iid in waiting or (minted.retry_at and _aware(minted.retry_at) > now):
            continue
        else:
            account = db.get(GitLabServiceAccount, iid)
            gone, why = False, ""
            if account is None:
                why = "gitlab_token_missing"
            elif account.base_url != minted.base_url:
                why = "gitlab_other_host"
            else:
                try:
                    sa_token = _stored_token(account)
                except GitLabError as e:
                    why = e.code
                else:
                    gone, why = _revoke(minted.base_url, minted.repo_path,
                                        minted.gitlab_token_id, sa_token, transport)
            outcome = "revoked" if gone else "failed"
        if outcome == "failed":
            attempts = minted.attempts + 1
            db.execute(update(GitLabMintedToken).where(GitLabMintedToken.id == row_id).values(
                attempts=attempts, last_error=why, retry_at=now + _retry_after(attempts)))
            if why in (UNREACHABLE, RATE_LIMITED, "gitlab_refused", "gitlab_token_missing",
                       "gitlab_token_unreadable", "gitlab_other_host"):
                waiting.add(iid)
            log.warning("gitlab: revoking minted token %s on %s for %s failed (%s), attempt "
                        "%d; it is live at GitLab until %s", minted.gitlab_token_id,
                        minted.repo_path, iid, why, attempts,
                        _iso(minted.gitlab_expires_at) or "GitLab's own expiry")
        else:
            db.execute(delete(GitLabMintedToken).where(GitLabMintedToken.id == row_id))
        out[outcome] += 1
        db.commit()
    return out


# ---- the connector's callers: drains and ci_pull (GRPH-2862) --------------------------------
#
# A repository uses this connector when its host is `gitlab.com`, or any other GitLab host the
# person named on an installation (a granted `repo_url`, or the stored account's base URL). The
# token a caller acts with is always the holder's: minted here when this box holds the service
# account's token, pulled from the org when the org does (`installation_sync.forge_token`,
# cached until `expires_at`). A missing token names the holder; nothing falls back to `gh`, and
# an org that answers `gitlab_token_unavailable` is never replaced with a stored copy.

#: The pipelines of one commit read per call: the newest decides.
PIPELINES_PER_SHA = 20
#: Jobs of one pipeline read per call (GitLab's own page ceiling).
JOBS_PER_PIPELINE = 100
#: GitLab job states that have not finished. Anything else is settled.
_RUNNING_JOBS = frozenset({"created", "pending", "running", "waiting_for_resource",
                           "preparing", "scheduled", "waiting_for_callback"})
_JOB_CONCLUSION = {"success": "success", "failed": "failure", "canceled": "cancelled",
                   "canceling": "", "skipped": "skipped", "manual": "skipped"}


def gitlab_hosts(db: Session) -> set[str]:
    """`gitlab.com` and every other GitLab host a person named on an installation."""
    from app.models import InstallationGrant

    hosts = {_host(DEFAULT_BASE_URL)}
    for (url,) in db.execute(
            select(InstallationGrant.repo_url)
            .join(Installation, Installation.id == InstallationGrant.installation_id)
            .where(Installation.connector == "gitlab")).all():
        host = (url or "").strip().lower().partition("/")[0]
        if host:
            hosts.add(host)
    for (base,) in db.execute(select(GitLabServiceAccount.base_url)).all():
        if base:
            hosts.add(_host(base))
    return hosts


def is_gitlab_repo(db: Session, repo_url: str | None) -> bool:
    """Whether a normalized `host/group/…/project` is on a GitLab host this connector serves."""
    host, _, path = (repo_url or "").strip().lower().partition("/")
    return bool(host and "/" in path) and host in gitlab_hosts(db)


def installation_for(db: Session, project_id: str, repo_url: str) -> Installation | None:
    """The GitLab installation granted on this project's `repo_url`, or None."""
    from app.models import InstallationGrant

    want = (repo_url or "").strip().lower()
    rows = db.execute(
        select(Installation, InstallationGrant)
        .join(InstallationGrant, InstallationGrant.installation_id == Installation.id)
        .where(Installation.connector == "gitlab", InstallationGrant.project_id == project_id)
        .order_by(Installation.created_at, Installation.id)).all()
    return next((inst for inst, grant in rows
                 if (grant.repo_url or "").strip().lower() == want), None)


def box_is_holder(db: Session, inst: Installation) -> bool:
    """This box mints for `inst`: the installation names a box as its holder, and that box is
    this one (it holds the account's token, or the holder names this deployment). A box-held
    installation whose token was removed is still this box's to mint for, so its refusal is
    `gitlab_token_missing` naming this box, and the console is not asked.

    A stored copy on a box the installation does not name as its holder is not a holder: the
    org is asked, and an org that cannot mint (`gitlab_token_unavailable`) is not replaced
    with that copy."""
    from app.services.registration import deployment_id

    if inst.connector != "gitlab" or inst.holder != "box":
        return False
    if holds_token(db, inst.id):
        return True
    named = inst.holder_deployment_id
    return named in (None, "") or named == deployment_id(db)


def holder_words(db: Session, inst: Installation) -> str:
    """Who holds `inst`'s key, as a refusal names it."""
    from app.services.registration import deployment_id

    if inst.holder == "org":
        return "the org"
    if inst.holder == "box":
        if inst.holder_deployment_id in (None, "", deployment_id(db)):
            return "this box"
        return f"deployment {inst.holder_deployment_id}"
    return f"the {inst.holder or 'unnamed'} holder"


def _job_as_check(job: dict) -> dict:
    """One GitLab job in the shape `ci_pull.judge` reads (a check run)."""
    status = str(job.get("status") or "").lower()
    if status in _RUNNING_JOBS or status not in _JOB_CONCLUSION:
        state, conclusion = "in_progress", ""
    else:
        conclusion = _JOB_CONCLUSION[status]
        if conclusion == "failure" and job.get("allow_failure") is True:
            conclusion = "neutral"  # GitLab itself lets the pipeline pass on this job
        state = "completed" if conclusion else "in_progress"
    return {"name": str(job.get("name") or "job"), "status": state, "conclusion": conclusion,
            "html_url": str(job.get("web_url") or ""),
            "started_at": job.get("started_at"), "completed_at": job.get("finished_at")}


@dataclass
class PipelineRead:
    """One commit's newest pipeline at GitLab. `jobs` is None when the read failed, and then
    `problem` says why; `status` is GitLab's HTTP answer, `backoff` seconds to wait."""

    jobs: list | None = None
    problem: str = ""
    status: int = 0
    backoff: float = 0.0
    run_ref: str = ""
    #: GitLab answered 403/404: the project is not visible to the token (GRPH-2863).
    unreachable: bool = False


def read_pipeline(repo_url: str, sha: str, token: str, *,
                  transport: httpx.BaseTransport | None = None) -> PipelineRead:
    """The jobs of the newest pipeline GitLab ran for `sha` on `repo_url`, as check runs.

    No pipeline for the commit is an empty list (`judge` calls that absent, never a pass).
    A 403 or 404 is the project being `unreachable` for the token, named so, never an empty
    list (GRPH-2863). Read with the holder's project access token; GitHub is never asked."""
    host, _, path = repo_url.partition("/")
    base_url = f"https://{host}"
    project = quote(path, safe="")
    what = "the box could not read GitLab pipelines"
    try:
        resp = _call("GET", base_url, f"/projects/{project}/pipelines?sha={quote(sha, safe='')}"
                                      f"&per_page={PIPELINES_PER_SHA}&order_by=id&sort=desc",
                     token, transport=transport)
        if resp.status_code in (403, 404):
            return PipelineRead(problem=f"{what}: {repo_url} is unreachable — GitLab answered "
                                        f"{resp.status_code}, so the token cannot see the "
                                        "project. This is not an empty pipeline list.",
                                status=resp.status_code, unreachable=True)
        if resp.status_code != 200:
            return PipelineRead(problem=f"{what}: GitLab answered {resp.status_code}",
                                status=resp.status_code)
        try:
            pipelines = resp.json()
        except ValueError:
            pipelines = None
        if not isinstance(pipelines, list):
            return PipelineRead(problem=f"{what}: bad response", status=200)
        if not pipelines:
            return PipelineRead(jobs=[], status=200)
        newest = max((p for p in pipelines if isinstance(p, dict)),
                     key=lambda p: int(p.get("id") or 0), default=None)
        if newest is None:
            return PipelineRead(problem=f"{what}: bad response", status=200)
        resp = _call("GET", base_url, f"/projects/{project}/pipelines/{int(newest['id'])}"
                                      f"/jobs?per_page={JOBS_PER_PIPELINE}",
                     token, transport=transport)
    except GitLabError as e:
        if e.code == RATE_LIMITED:
            return PipelineRead(problem=f"{what}: gitlab_rate_limited", status=429,
                                backoff=60.0)
        return PipelineRead(problem=f"{what}: {e.detail}",
                            status=401 if e.code == "gitlab_refused" else 0)
    if resp.status_code != 200:
        return PipelineRead(problem=f"{what}: GitLab answered {resp.status_code}",
                            status=resp.status_code)
    try:
        jobs = resp.json()
    except ValueError:
        jobs = None
    if not isinstance(jobs, list):
        return PipelineRead(problem=f"{what}: bad response", status=200)
    return PipelineRead(jobs=[_job_as_check(j) for j in jobs if isinstance(j, dict)],
                        status=200, run_ref=str(newest.get("web_url") or ""))
