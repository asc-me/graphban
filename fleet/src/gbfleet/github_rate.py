"""The GitHub budget: one rate-limit hold per identity (GRPH-2633, P134 "Seeing the budget").

A GitHub rate limit belongs to an identity — the person's token today, an App installation
later — not to a host or an item: every call using that identity shares the one allowance.
When a `gh` call dies on a primary or secondary limit, this records ONE `github_rate_limited`
event naming the limit (GraphQL or REST), the identity and the reset, and gates further `gh`
calls for that identity until the reset. Building continues: a build uses git and the Graphban
server, not the GitHub API, so only the GitHub calls wait.

The hold is shared through the drain record: a host posts the last event it saw for its own
identity, and another host acting as that same identity seeds its gate from it, so the whole
identity waits, not just the host that happened to hit the limit first. Another identity's
hold never gates this host: that allowance is not ours to wait on, and reposting it would
list this host as affected when it is not.

The reset is parsed by `propose` (GRPH-2636). `gh pr create`/`pr view` print GitHub's sentence
without the response headers, so a failure often names no reset: it is then read from
`gh api rate_limit` (the endpoint GitHub exempts from the limit), and failing that bounded to
one window — an hour for a primary limit, a minute for a secondary. Every hold therefore ends.
Only a hold with a readable reset is persisted, posted or seeded, so a later process and every
other host of the drain are never held by a clock they cannot end.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import observe

_REMAINING = re.compile(r"(?:x-)?ratelimit-remaining\s*[:=]\s*(\d+)\b", re.IGNORECASE)

#: A primary limit's window is one hour. When neither the failure text nor the exempt
#: endpoint names a reset, the hold ends one window after it was seen — never "never".
_PRIMARY_FALLBACK_S = 3600.0
#: A secondary limit is a short cooldown the exempt endpoint does not report. GitHub's
#: own minimum is about a minute; a `retry-after` in the text is already parsed by propose.
_SECONDARY_FALLBACK_S = 60.0


def wall_now() -> datetime:
    """The clock a hold is compared to. Tests replace this; the drain does not."""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class RateEvent:
    """One identity's last rate-limit event. The recorder always names a reset (read
    from the failure, the exempt endpoint, or a bounded window); `reset_at` None is an
    event constructed without one, which is never persisted, posted or seeded."""

    identity: str
    #: "person" today; "app" once a drain runs as an installation (GRPH-2631/2632).
    kind: str
    #: "graphql" or "rest".
    limit: str
    reset_at: datetime | None
    remaining: int | None
    seen_at: datetime
    said: str = ""

    def active(self, now: datetime) -> bool:
        return self.reset_at is None or now < self.reset_at

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "limit": self.limit,
            "reset_at": self.reset_at.isoformat() if self.reset_at else None,
            "remaining": self.remaining,
            "seen_at": self.seen_at.isoformat(),
        }


def _limit_kind(text: str) -> str:
    """GraphQL when the limit text names GraphQL, else REST."""
    return "graphql" if "graphql" in (text or "").lower() else "rest"


def _probe_login(repo: Path | str) -> str | None:
    """Ask `gh` which login this host acts as. None when it cannot be asked. The suite
    pins this so no test reaches the real GitHub for an identity."""
    from . import github_token
    if github_token.gh_refusal():
        return None  # GRPH-2874: the person's login is not asked in the holder's place
    try:
        done = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"], cwd=str(repo),
            capture_output=True, text=True, timeout=15, env=github_token.env())
    except (OSError, subprocess.SubprocessError):
        return None
    login = (done.stdout or "").strip()
    return login[:200] if done.returncode == 0 and login else None


def _probe_rate_reset(limit: str) -> float | None:
    """The reset epoch `gh api rate_limit` names for the budget, or None. That endpoint
    is exempt from the limit itself, so asking it while held costs nothing. The suite
    pins this so no test reaches the real GitHub for a reset."""
    resource = "graphql" if limit == "graphql" else "core"
    from . import github_token
    if github_token.gh_refusal():
        return None  # GRPH-2874
    try:
        done = subprocess.run(
            ["gh", "api", "rate_limit", "--jq", f".resources.{resource}.reset"],
            capture_output=True, text=True, timeout=15, env=github_token.env())
    except (OSError, subprocess.SubprocessError):
        return None
    token = (done.stdout or "").strip()
    if done.returncode != 0 or not token.isdigit():
        return None
    return float(token)


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


class GithubRate:
    """Per-identity holds for one host, one per budget: the GraphQL point allowance and
    the REST core quota are separate (GRPH-1752), so a spent GraphQL side still lets a
    REST call through. The gate waits on the newest active hold for the budget the call
    draws on, and only for THIS host's identity — another identity's allowance is not
    ours to wait on. The event still names the identity it belongs to."""

    def __init__(self) -> None:
        self.holds: dict[tuple[str, str], RateEvent] = {}
        self.identity: str = ""
        self.state_dir: Path | None = None

    # -- identity ---------------------------------------------------------------------------
    def resolve_identity(self, repo: Path | str | None = None) -> str:
        """The GitHub login this host's `gh` acts as, read once and cached. Best effort:
        a host that cannot be asked is the person's token, named `person` — not an error.
        An App token in use is this host's identity (GRPH-2632): the budget belongs to
        the installation, not to the person's login the host would otherwise probe."""
        from . import github_token
        app_identity = github_token.identity()
        if app_identity:
            if self.identity != app_identity:
                self.identity = app_identity
                self.save()
            return self.identity
        # A cached App identity is not this run's person login.
        if self.identity.endswith("[bot]") or self.identity.startswith("app:"):
            self.identity = ""
        if self.identity:
            return self.identity
        if self.holds:
            # Asking GitHub who we are is another call against a spent budget. Every hold
            # here is this host's own (note records under the resolved identity; seed takes
            # only matching ones), so one names us. Read the map directly: active_hold
            # consults this method, so going through it would recurse.
            self.identity = next(iter(self.holds.values())).identity
            return self.identity
        if repo is not None:
            login = _probe_login(repo)
            if login:
                self.identity = login
                self.save()
                return self.identity
        return "person"

    # -- recording --------------------------------------------------------------------------
    def note(self, done: subprocess.CompletedProcess, *, repo: Path | str | None = None,
             now: datetime | None = None) -> RateEvent | None:
        """Record one event when a `gh` call died on a rate limit. Returns the event the
        first time per (identity, reset window); a repeat before the reset returns None.
        A reset the failure text does not name is read from the exempt endpoint or bounded
        to one window, so every recorded hold ends."""
        if done.returncode == 0:
            return None
        text = f"{done.stderr or ''}\n{done.stdout or ''}"
        from . import propose as propose_mod
        if not (propose_mod.github_rate_limited(text) or "rate limit" in text.lower()):
            return None
        now = now or wall_now()
        identity = self.identity or self.resolve_identity(repo)
        limit = _limit_kind(text)
        epoch = propose_mod.rate_limit_reset_epoch(text)
        if epoch is None:
            epoch = self._unreadable_reset_epoch(text, limit, now)
        reset_at = datetime.fromtimestamp(epoch, timezone.utc)
        existing = self.holds.get((identity, limit))
        if existing is not None and existing.reset_at == reset_at:
            return None  # this window is already recorded; the gate keeps the calls off
        remaining = None
        match = _REMAINING.search(text)
        if match:
            remaining = int(match.group(1))
        line = next((ln.strip() for ln in text.splitlines()
                     if "rate limit" in ln.lower()), "GitHub rate limit")[:200]
        from . import github_token
        event = RateEvent(identity=identity, kind=github_token.kind(), limit=limit,
                          reset_at=reset_at, remaining=remaining, seen_at=now, said=line)
        self.holds[(identity, limit)] = event
        self.save()
        observe.emit("wait", item="", kind="github_rate_limited",
                     detail=f"{limit} limit for {identity} ({event.kind}); resets at "
                            f"{reset_at.strftime('%Y-%m-%dT%H:%M:%SZ')}: {line}")
        return event

    def _unreadable_reset_epoch(self, text: str, limit: str, now: datetime) -> float:
        """A reset for a failure that names none — the common case, since `gh pr create`
        prints GitHub's sentence without the response headers. A hold with no reset would
        never end, and would spread to every host of the drain through the record. A
        secondary limit is a short cooldown the exempt endpoint does not report; a primary
        limit's reset is read from `gh api rate_limit`, and failing that bounded to one
        window."""
        if "secondary rate limit" in text.lower():
            return now.timestamp() + _SECONDARY_FALLBACK_S
        probed = _probe_rate_reset(limit)
        if probed is not None and probed > now.timestamp():
            return probed
        return now.timestamp() + _PRIMARY_FALLBACK_S

    # -- the gate ---------------------------------------------------------------------------
    def active_hold(self, now: datetime | None = None, *,
                    limit: str | None = None) -> RateEvent | None:
        """The newest active hold for THIS host's identity, or None. `limit` names the
        budget the call draws on ("graphql" or "rest"): a spent GraphQL side does not hold
        the REST quota, which is what keeps the REST create fallback alive (GRPH-1752).
        None is any budget. A hold naming another identity never gates this host — that
        allowance is separate, and waiting on it would idle a host with budget to spare."""
        now = now or wall_now()
        identity = self.resolve_identity()
        active = [ev for ev in self.holds.values()
                  if ev.identity == identity and ev.active(now)
                  and (limit is None or ev.limit == limit)]
        if not active:
            return None
        return max(active, key=lambda ev: ev.seen_at)

    def gate(self, repo: Path | str | None = None,
             now: datetime | None = None, *,
             limit: str | None = None) -> subprocess.CompletedProcess | None:
        """A synthetic rate-limit answer while the call's budget is held, so no real `gh`
        call is made against it before the reset. None when nothing holds that budget. The
        text reads as the limit kind it stands for and carries the reset, so the caller
        waits exactly as on a real one."""
        event = self.active_hold(now, limit=limit)
        if event is None:
            return None
        reset_clause = (f" (resets at {event.reset_at.strftime('%Y-%m-%dT%H:%M:%SZ')})"
                        if event.reset_at else "")
        header = (f"X-RateLimit-Reset: {int(event.reset_at.timestamp())}\n"
                  if event.reset_at else "")
        if event.limit == "graphql":
            line = f"GraphQL: API rate limit already exceeded for {event.identity}{reset_clause}"
        else:
            line = f"rest create failed: API rate limit exceeded for {event.identity}{reset_clause}"
        return subprocess.CompletedProcess(["gh"], 1, "", f"{line}\n{header}")

    # -- sharing ----------------------------------------------------------------------------
    def seed_from_record(self, block, now: datetime | None = None) -> None:
        """Take active holds another host posted for THIS host's identity, so this host
        waits on the same allowance without having to hit the limit itself. Another
        identity's hold is not taken: its budget is not this host's to wait on, and
        reposting it would list this host as affected when it is not. A hold with no
        readable reset is never taken — it could never end. A local hold is kept."""
        if not isinstance(block, dict) or block.get("measured") is not True:
            return
        now = now or wall_now()
        identity = self.resolve_identity()
        for row in block.get("identities") or []:
            if not isinstance(row, dict) or row.get("active") is not True:
                continue
            row_identity = str(row.get("identity") or "").strip()
            if not row_identity or row_identity != identity:
                continue
            limit = str(row.get("limit") or "graphql")
            limit = limit if limit in ("graphql", "rest") else "graphql"
            if (identity, limit) in self.holds:
                continue
            reset_at = _parse_iso(row.get("reset_at"))
            if reset_at is None or now >= reset_at:
                continue
            self.holds[(identity, limit)] = RateEvent(
                identity=identity, kind=str(row.get("kind") or "person"),
                limit=limit, reset_at=reset_at, remaining=row.get("remaining"),
                seen_at=_parse_iso(row.get("seen_at")) or now)

    def release_expired(self, now: datetime | None = None) -> list[RateEvent]:
        """Drop holds whose reset has arrived. Every recorded hold names a reset — the
        recorder bounds an unreadable one — so every hold ends."""
        now = now or wall_now()
        released = []
        for key, event in list(self.holds.items()):
            if event.reset_at is not None and now >= event.reset_at:
                released.append(event)
                del self.holds[key]
        if released:
            self.save()
        return released

    def summary(self, now: datetime | None = None) -> dict:
        """What this host reports to the drain record: the last event per identity. An empty
        identity list is 'looked, and no limit holds this host' — not 'nobody looked'. Both
        budgets can hold one identity; the record shows the newest event, as it does across
        hosts."""
        now = now or wall_now()
        self.release_expired(now)
        latest: dict[str, RateEvent] = {}
        for ev in self.holds.values():
            if ev.reset_at is None:
                continue  # never post a hold other hosts could not end
            cur = latest.get(ev.identity)
            # >=: on an equal clock the later-recorded event is the last one.
            if cur is None or ev.seen_at >= cur.seen_at:
                latest[ev.identity] = ev
        return {"measured": True,
                "identities": {i: ev.as_dict() for i, ev in sorted(latest.items())}}

    # -- persistence ------------------------------------------------------------------------
    def bind(self, state_dir: Path | str | None, repo: Path | str | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir else None
        self.load()
        self.resolve_identity(repo)

    def _path(self) -> Path | None:
        if self.state_dir is None:
            return None
        return self.state_dir / "github-rate.json"

    def load(self) -> None:
        path = self._path()
        if path is None or not path.is_file():
            return
        try:
            got = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return
        if not isinstance(got, dict):
            return
        self.identity = str(got.get("identity") or "")
        now = wall_now()
        for row in got.get("holds") or []:
            if not isinstance(row, dict):
                continue
            identity = str(row.get("identity") or "")
            reset_at = _parse_iso(row.get("reset_at"))
            # A hold with no readable reset is not persisted, and an expired one is dropped:
            # the next process offers the call again rather than waiting on a clock it cannot end.
            if not identity or reset_at is None or now >= reset_at:
                continue
            limit = str(row.get("limit") or "graphql")
            limit = limit if limit in ("graphql", "rest") else "graphql"
            self.holds[(identity, limit)] = RateEvent(
                identity=identity, kind=str(row.get("kind") or "person"),
                limit=limit, reset_at=reset_at, remaining=row.get("remaining"),
                seen_at=_parse_iso(row.get("seen_at")) or now,
                said=str(row.get("said") or ""))

    def save(self) -> None:
        path = self._path()
        if path is None:
            return
        rows = [dict(identity=ev.identity, **ev.as_dict(), said=ev.said)
                for ev in sorted(self.holds.values(), key=lambda e: (e.identity, e.limit))
                if ev.reset_at is not None]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"identity": self.identity, "holds": rows}),
                            encoding="utf-8")
        except OSError:
            pass


#: The host's budget. `until` binds it to the state dir; `propose._gh` consults it on every
#: call, and the heartbeat posts its summary to the drain record.
_budget = GithubRate()


def bind(state_dir: Path | str | None, repo: Path | str | None = None) -> None:
    _budget.bind(state_dir, repo)


def note(done: subprocess.CompletedProcess, *, repo: Path | str | None = None,
         now: datetime | None = None) -> RateEvent | None:
    return _budget.note(done, repo=repo, now=now)


def gate(repo: Path | str | None = None,
         now: datetime | None = None, *,
         limit: str | None = None) -> subprocess.CompletedProcess | None:
    return _budget.gate(repo, now=now, limit=limit)


def summary(now: datetime | None = None) -> dict:
    return _budget.summary(now)


def active(now: datetime | None = None) -> list[RateEvent]:
    now = now or wall_now()
    _budget.release_expired(now)
    return sorted((ev for ev in _budget.holds.values() if ev.active(now)),
                  key=lambda ev: ev.identity)


def seed_from_record(block, now: datetime | None = None) -> None:
    _budget.seed_from_record(block, now=now)


def release_expired(now: datetime | None = None) -> list[RateEvent]:
    return _budget.release_expired(now)


def reset() -> None:
    """Drop all state. Tests use it between cases; the drain never does."""
    _budget.holds.clear()
    _budget.identity = ""
    _budget.state_dir = None
