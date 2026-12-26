"""GitHub installation tokens for drain traffic (GRPH-2632, P134 "Tokens for drain hosts").

The box mints a repository-scoped installation token on the host's drain credential
(`POST /api/fleet/github-token`, GRPH-2631's App); this module is the host half. It asks
once, caches the grant, asks again before it expires, and overlays the token on every
`gh` call (`propose._gh`) and every git call that talks to the remote (`worktree.git_env`),
so a drain host needs no personal gh login, SSH key or PAT for a repository the App covers.

A box with no GitHub holder at all (`holder: null` on the refusal, or an older box that
does not say) is a refusal the host records and falls back from: the person's own gh login
is used as today, and the drain's start line says which identity it is using and why.
A box that names a holder — it holds the App, or the org or another deployment does — and
gives no token is different (GRPH-2874, P136 "Drains and CI"): the host does not fall back
to the person's login. Every `gh` call answers `HOLDER_REFUSED` naming the holder and the
box's reason without running, and work that needs no forge call continues. A box that
does not answer the ask at all — no reply, a 401 or 403, a 5xx — has not said there is no
holder either (GRPH-2876, P136 "When the holder cannot be reached"): `gh` is refused the
same way, naming the holder as unreached and the last error, until an answer comes back.
"Never asked" is a different answer from
"asked and refused", and both are said — an unasked fallback must not read as a box that
said no.

The token is a credential: it rides the environment of the calls that need it (`GH_TOKEN`,
`GIT_CONFIG_*`), is never written to disk, never logged, and never posted back to the box.
The box keeps its own encrypted copy until expiry so revoking the drain credential revokes
the token on GitHub (owner decision 2026-12-17); the host persists nothing.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .client import Graphban, ObservationRefused

#: Ask for a new token this long before the current one expires, so a call never races
#: the expiry. GitHub's own ceiling is an hour; the margin is a fraction of it.
REFRESH_MARGIN = timedelta(minutes=5)

#: After a failed ask, wait this long before asking again, so an unreachable box is not
#: asked on every gh call. A refusal (no App, not installed) is re-asked on the same
#: interval: the App may be connected mid-drain.
RETRY_AFTER = timedelta(seconds=60)

#: `git ls-remote --get-url` answers from config, not the network; a short bound anyway.
_URL_TIMEOUT = 10.0

#: The stable word a `gh` call refused for want of the holder's token starts with.
HOLDER_REFUSED = "github_holder_refused"

#: Failures to ask that are an answer about holders after all: a box that predates the token
#: route (404, 405) says nothing about holders, as an older box's 422 says nothing. Every
#: other failure — no reply, 401, 403, 429, 5xx — is the holder not reached (GRPH-2876).
_NO_TOKEN_ROUTE = frozenset({404, 405})

_GITHUB_SSH = re.compile(r"^(?:ssh://)?git@github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")
_GITHUB_HTTPS = re.compile(r"^https://(?:[^@/]+@)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$")


def wall_now() -> datetime:
    """The clock a grant's expiry is compared to. Tests replace this; the drain does not."""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class TokenGrant:
    """One token the box minted, as the host holds it: in memory only."""

    token: str
    expires_at: datetime
    repository: str
    identity: str
    #: Who minted it, as the box named it (`the box`, `the org`, a deployment), and the
    #: connector it came through — both named on the drain's start line (GRPH-2875).
    holder: str = ""
    connector: str = "github"


def _github_repo(url: str) -> str | None:
    """`owner/name` when the remote URL is a github.com one, else None."""
    match = _GITHUB_SSH.match(url.strip()) or _GITHUB_HTTPS.match(url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else None


class GithubToken:
    """This host's App token: the grant, the refusal when there is none, and the overlays.

    Process state, like `github_rate._budget`: `until.run` binds it once per run, every
    gh/git call consults it, and tests reset it between cases.
    """

    def __init__(self) -> None:
        self.client: Graphban | None = None
        self.agent_id = ""
        self.drain = ""
        self.scope = ""
        self.host = ""
        self.host_id: str | None = None
        self.grant: TokenGrant | None = None
        #: Why no App token is in use: the box's refusal, or the failure to ask.
        #: "" when a grant is in use, or when nothing has been asked yet.
        self.refusal = ""
        self.asked = False
        #: The GitHub holder the box named for this drain's repository — on a grant or on a
        #: refusal — or "" when it named none. While it is set and no grant is in use, `gh`
        #: is not run with the person's login (GRPH-2874).
        self.holder = ""
        #: True while the box has not answered whether a holder exists — the ask failed
        #: with no reply or a 401/403/5xx — and no holder was named before. The person's
        #: login is not the stand-in for a holder that could not be reached (GRPH-2876).
        self.unreached = False
        self._next_ask_at: datetime | None = None
        self._remote_urls: dict[str, str] = {}

    def bind(self, client: Graphban | None, *, agent_id: str, drain: str = "",
             scope: str = "", host: str = "", host_id: str | None = None) -> None:
        self.client = client
        self.agent_id = agent_id
        self.drain = drain
        self.scope = scope
        self.host = host
        self.host_id = host_id
        self.grant = None
        self.refusal = ""
        self.asked = False
        self.holder = ""
        self.unreached = False
        self._next_ask_at = None
        self._remote_urls.clear()

    def _cannot_ask(self) -> str:
        """Why this run cannot ask the box for a token, or "" when it can. The token is
        scoped to a drain's repository, so a run that names no drain or scope has nothing
        to scope one to — said, not silently skipped."""
        if self.client is None:
            return "no box connection to ask for an App token"
        if not self.agent_id:
            return "this run has no registered agent to ask as"
        if not (self.drain or self.scope):
            return "this run names no drain or scope to ask the box for an App token"
        if not self.host:
            return "this host did not declare a hostname"
        return ""

    def current(self, now: datetime | None = None) -> TokenGrant | None:
        """The grant to act as, asking the box when the cached one is spent or absent.

        A grant inside its refresh margin is returned without a call. A failed ask keeps
        a still-unexpired grant (GitHub still accepts it) and returns None once it expires —
        whether `gh` may then run as the person is `gh_refusal`'s question, and only a box
        that answered "no holder" lets it; the refusal is recorded either way, and the next ask waits
        out `RETRY_AFTER` so an unreachable box is not asked on every call.
        """
        now = now or wall_now()
        if self.grant is not None and self.grant.expires_at > now + REFRESH_MARGIN:
            return self.grant
        if self._cannot_ask():
            return self.grant if self._alive(now) else None
        if self._next_ask_at is not None and now < self._next_ask_at:
            return self.grant if self._alive(now) else None
        self.asked = True
        ask = getattr(self.client, "post_github_token", None)
        if not callable(ask):
            # A client that cannot ask is not a box that said no: the person's login
            # stays in use, and the start line names the missing ask.
            self.refusal = "this client cannot ask the box for an App token"
            self._next_ask_at = now + RETRY_AFTER
            return self.grant if self._alive(now) else None
        try:
            got = ask(
                agent_id=self.agent_id, drain=self.drain, scope=self.scope,
                host=self.host, host_id=self.host_id)
        except ObservationRefused as exc:
            self.refusal = self._refusal_text(exc)
            self._note_holder(exc)
            self._next_ask_at = now + RETRY_AFTER
            return self.grant if self._alive(now) else None
        token = str(got.get("token") or "")
        expires = _parse_expiry(got.get("expires_at"))
        if not token or expires is None:
            self.refusal = "the box's answer carried no token or expiry"
            self._next_ask_at = now + RETRY_AFTER
            return self.grant if self._alive(now) else None
        self.grant = TokenGrant(
            token=token, expires_at=expires,
            repository=str(got.get("repository") or ""),
            identity=str(got.get("identity") or "app"),
            holder=_holder_words(got.get("holder")) or self.holder or "the box",
            connector=str(got.get("connector") or "github").strip()[:40] or "github")
        self.holder = self.grant.holder
        self.unreached = False
        self.refusal = ""
        self._next_ask_at = None
        return self.grant

    def _note_holder(self, exc: ObservationRefused) -> None:
        """Read whether the refusal names a holder. A 422 whose body says `holder: null` is
        the box saying it has none, and the only answer that clears a holder seen before; a
        422 that omits the field is an older box, which said nothing about holders. A
        failure to ask leaves what this run already knew: a holder that cannot be reached
        is still the holder, and the person's login is not its stand-in — nor is it the
        stand-in for a holder the box never got to name (GRPH-2876)."""
        if exc.status in _NO_TOKEN_ROUTE:
            self.unreached = False
            return
        if exc.status != 422:
            self.unreached = True
            return
        self.unreached = False
        try:
            body = json.loads((exc.body or "").strip())
        except ValueError:
            return
        if not isinstance(body, dict) or "holder" not in body:
            return
        self.holder = _holder_words(body.get("holder"))

    def gh_refusal(self, now: datetime | None = None) -> str:
        """Why a `gh` call must not run, or "" when it may.

        A grant in use: it may (as the installation). No holder named: it may (as the
        person, as before). A holder named and no token in use: it must not — the drain
        does not fall back to the person's login, and the sentence names the holder and
        the box's last reason."""
        if self.current(now) is not None:
            return ""
        why = self.refusal or "the box gave no token"
        if not self.holder and self.unreached:
            return (f"{HOLDER_REFUSED}: the GitHub holder could not be reached (the box did "
                    f"not answer which holder covers this drain), so gh is not run with the "
                    f"person's login — {why}")
        if not self.holder:
            return ""
        return (f"{HOLDER_REFUSED}: the GitHub holder ({self.holder}) gave this host no token, "
                f"so gh is not run with the person's login — {why}")

    def _alive(self, now: datetime) -> bool:
        return self.grant is not None and self.grant.expires_at > now

    @staticmethod
    def _refusal_text(exc: ObservationRefused) -> str:
        """The box's own refusal when it answered 422 (no App, not installed, no repo);
        the failure to ask otherwise — never the one read as the other."""
        if exc.status == 422:
            body = (exc.body or "").strip()
            try:
                detail = json.loads(body).get("detail")
                if isinstance(detail, str) and detail.strip():
                    return detail.strip()
            except (ValueError, AttributeError):
                pass
            return f"the box refused an App token: {body[:200]}"
        return f"could not ask the box for an App token: {exc}"

    def identity(self, now: datetime | None = None) -> str:
        """The App identity this host acts as, or "" when it acts as the person."""
        grant = self.current(now)
        return grant.identity if grant is not None else ""

    def kind(self, now: datetime | None = None) -> str:
        return "app" if self.current(now) is not None else "person"

    def env(self, now: datetime | None = None) -> dict[str, str] | None:
        """The environment for a `gh` call: this process's with `GH_TOKEN` overlaid when
        an App token is in use, None otherwise (the person's login, as today)."""
        grant = self.current(now)
        if grant is None:
            return None
        return {**os.environ, "GH_TOKEN": grant.token}

    def start_line(self, now: datetime | None = None) -> str:
        """The drain's start-line sentence: which GitHub identity this run uses, and why.
        Asks once when it can, so the line is a measurement, not a guess."""
        grant = self.current(now)
        if grant is not None:
            return (f"GitHub identity: {grant.identity} — connector {grant.connector}, "
                    f"holder {grant.holder or 'the box'}: App installation token from the "
                    f"box for {grant.repository}, expires "
                    f"{grant.expires_at.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}")
        if not self.asked:
            return f"GitHub identity: the person's gh login — {self._cannot_ask()}"
        if self.holder:
            return (f"GitHub identity: none — the holder ({self.holder}) gave no token, and gh "
                    f"is not run with the person's login: {self.refusal}")
        if self.unreached:
            return (f"GitHub identity: none — the holder could not be reached, and gh is not "
                    f"run with the person's login: {self.refusal}")
        return f"GitHub identity: the person's gh login — {self.refusal}"

    def _remote_url(self, cwd: Path | str) -> str:
        """The remote URL this checkout talks to, read once per path. `--get-url` answers
        from config; no network, and no recursion through `git_env`."""
        key = str(cwd)
        if key in self._remote_urls:
            return self._remote_urls[key]
        url = ""
        try:
            done = subprocess.run(["git", "ls-remote", "--get-url"], cwd=key,
                                  capture_output=True, text=True, timeout=_URL_TIMEOUT)
            if done.returncode == 0:
                url = (done.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            url = ""
        self._remote_urls[key] = url
        return url

    def git_config(self, cwd: Path | str,
                   now: datetime | None = None) -> list[tuple[str, str]] | None:
        """The `url.<token-url>.insteadOf` rewrite that pushes this checkout's remote over
        https with the App token, or None when there is no token or the remote is not the
        github.com repository the token was scoped to. A token for one repository must
        never rewrite a push to another."""
        grant = self.current(now)
        if grant is None:
            return None
        url = self._remote_url(cwd)
        repo = _github_repo(url)
        if repo is None or repo.lower() != grant.repository.lower():
            return None
        target = f"https://x-access-token:{grant.token}@github.com/{grant.repository}.git"
        return [(f"url.{target}.insteadOf", url)]

    def overlay_env(self, env: dict[str, str], cwd: Path | str,
                    now: datetime | None = None) -> dict[str, str]:
        """`env` with the token's git config added when one is in use, unchanged otherwise.
        The config rides `GIT_CONFIG_*` environment variables: nothing is written to any
        git config file, and the token leaves with the process."""
        config = self.git_config(cwd, now)
        if not config:
            return env
        out = dict(env)
        try:
            count = int(out.get("GIT_CONFIG_COUNT", "0") or 0)
        except ValueError:
            count = 0
        for key, value in config:
            out[f"GIT_CONFIG_KEY_{count}"] = key
            out[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
        out["GIT_CONFIG_COUNT"] = str(count)
        out.setdefault("GIT_TERMINAL_PROMPT", "0")
        return out


def _holder_words(value) -> str:
    """The holder as the box named it, said as a holder: `box` is the box that answered."""
    text = str(value or "").strip()[:200]
    if text == "box":
        return "the box"
    if text == "org":
        return "the org"
    return text


def _parse_expiry(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


#: The host's App token. `until.run` binds it; `propose._gh` and `worktree.git_env`
#: consult it on every call; tests reset it between cases.
_token = GithubToken()


def bind(client: Graphban | None, *, agent_id: str, drain: str = "", scope: str = "",
         host: str = "", host_id: str | None = None) -> None:
    _token.bind(client, agent_id=agent_id, drain=drain, scope=scope, host=host,
                host_id=host_id)


def current(now: datetime | None = None) -> TokenGrant | None:
    return _token.current(now)


def identity(now: datetime | None = None) -> str:
    return _token.identity(now)


def kind(now: datetime | None = None) -> str:
    return _token.kind(now)


def env(now: datetime | None = None) -> dict[str, str] | None:
    return _token.env(now)


def start_line(now: datetime | None = None) -> str:
    return _token.start_line(now)


def gh_refusal(now: datetime | None = None) -> str:
    return _token.gh_refusal(now)


def refused_gh(args: tuple[str, ...] | list[str] = ()):
    """A failed `gh` answer made without running `gh`, when the holder gave no token; None
    when the call may run (GRPH-2874)."""
    why = _token.gh_refusal()
    if not why:
        return None
    return subprocess.CompletedProcess(["gh", *args], 1, "", f"{why}\n")


def git_config(cwd: Path | str, now: datetime | None = None) -> list[tuple[str, str]] | None:
    return _token.git_config(cwd, now)


def overlay_env(env: dict[str, str], cwd: Path | str,
                now: datetime | None = None) -> dict[str, str]:
    return _token.overlay_env(env, cwd, now)


def reset() -> None:
    """Drop all state. Tests use it between cases; the drain never does."""
    _token.bind(None, agent_id="")