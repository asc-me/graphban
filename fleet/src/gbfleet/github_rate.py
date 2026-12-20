"""The GitHub budget: one rate-limit hold per identity (GRPH-2633, P134 "Seeing the budget").

A GitHub rate limit belongs to an identity — the person's token today, an App installation
later — not to a host or an item: every call using that identity shares the one allowance.
When a `gh` call dies on a primary or secondary limit, this records ONE `github_rate_limited`
event naming the limit (GraphQL or REST), the identity and the reset, and gates further `gh`
calls for that identity until the reset. Building continues: a build uses git and the Graphban
server, not the GitHub API, so only the GitHub calls wait.

The hold is shared through the drain record: a host posts the last event it saw per identity,
and another host serving the same record seeds its own gate from it, so the whole identity
waits, not just the host that happened to hit the limit first.

The reset is parsed by `propose` (GRPH-2636). A reset that cannot be read stays held for this
process: treating it as free now is the quiet reading. Only a readable reset is persisted, so a
later process is never held by a clock it cannot end.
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


def wall_now() -> datetime:
    """The clock a hold is compared to. Tests replace this; the drain does not."""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class RateEvent:
    """One identity's last rate-limit event. `reset_at` None means it could not be read."""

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
    try:
        done = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"], cwd=str(repo),
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    login = (done.stdout or "").strip()
    return login[:200] if done.returncode == 0 and login else None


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
    draws on; the event still names the identity it belongs to."""

    def __init__(self) -> None:
        self.holds: dict[tuple[str, str], RateEvent] = {}
        self.identity: str = ""
        self.state_dir: Path | None = None

    # -- identity ---------------------------------------------------------------------------
    def resolve_identity(self, repo: Path | str | None = None) -> str:
        """The GitHub login this host's `gh` acts as, read once and cached. Best effort:
        a host that cannot be asked is the person's token, named `person` — not an error."""
        if self.identity:
            return self.identity
        held = self.active_hold()
        if held is not None:
            # Asking GitHub who we are is another call against a spent budget. The hold
            # already names the identity it belongs to; use it instead of probing.
            self.identity = held.identity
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
        first time per (identity, reset window); a repeat before the reset returns None."""
        if done.returncode == 0:
            return None
        text = f"{done.stderr or ''}\n{done.stdout or ''}"
        from . import propose as propose_mod
        if not (propose_mod.github_rate_limited(text) or "rate limit" in text.lower()):
            return None
        now = now or wall_now()
        identity = self.identity or self.resolve_identity(repo)
        epoch = propose_mod.rate_limit_reset_epoch(text)
        reset_at = (datetime.fromtimestamp(epoch, timezone.utc)
                    if epoch is not None else None)
        limit = _limit_kind(text)
        existing = self.holds.get((identity, limit))
        if existing is not None and existing.reset_at == reset_at:
            return None  # this window is already recorded; the gate keeps the calls off
        remaining = None
        match = _REMAINING.search(text)
        if match:
            remaining = int(match.group(1))
        line = next((ln.strip() for ln in text.splitlines()
                     if "rate limit" in ln.lower()), "GitHub rate limit")[:200]
        event = RateEvent(identity=identity, kind="person", limit=limit, reset_at=reset_at,
                          remaining=remaining, seen_at=now, said=line)
        self.holds[(identity, limit)] = event
        self.save()
        reset_text = (reset_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                      if reset_at else "the reset could not be read")
        observe.emit("wait", item="", kind="github_rate_limited",
                     detail=f"{limit} limit for {identity} ({event.kind}); resets at "
                            f"{reset_text}: {line}")
        return event

    # -- the gate ---------------------------------------------------------------------------
    def active_hold(self, now: datetime | None = None, *,
                    limit: str | None = None) -> RateEvent | None:
        """The newest active hold, or None. `limit` names the budget the call draws on
        ("graphql" or "rest"): a spent GraphQL side does not hold the REST quota, which is
        what keeps the REST create fallback alive (GRPH-1752). None is any budget."""
        now = now or wall_now()
        active = [ev for ev in self.holds.values()
                  if ev.active(now) and (limit is None or ev.limit == limit)]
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
        """Take active holds another host posted to the drain record, so this host waits on
        the same identity without having to hit the limit itself. A local hold is kept."""
        if not isinstance(block, dict) or block.get("measured") is not True:
            return
        now = now or wall_now()
        for row in block.get("identities") or []:
            if not isinstance(row, dict) or row.get("active") is not True:
                continue
            identity = str(row.get("identity") or "").strip()
            limit = str(row.get("limit") or "graphql")
            limit = limit if limit in ("graphql", "rest") else "graphql"
            if not identity or (identity, limit) in self.holds:
                continue
            reset_at = _parse_iso(row.get("reset_at"))
            if reset_at is not None and now >= reset_at:
                continue
            self.holds[(identity, limit)] = RateEvent(
                identity=identity, kind=str(row.get("kind") or "person"),
                limit=limit, reset_at=reset_at, remaining=row.get("remaining"),
                seen_at=_parse_iso(row.get("seen_at")) or now)

    def release_expired(self, now: datetime | None = None) -> list[RateEvent]:
        """Drop holds whose reset has arrived. An unreadable reset stays held."""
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
