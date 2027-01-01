"""Whether a project's repositories are public, from GitHub's own answer (GRPH-3716).

Unauthenticated `GET api.github.com/repos/{owner}/{name}`: 200 with `private: false` is public.
Anything else — private, 404, an error, a non-GitHub host, a reply that does not say — is not
known public. Each owned repository's answer is recorded on the project and read again once
`RECHECK_AFTER` has passed, so a repository that turns private stops showing pull request links.

The public roadmap only reads the recorded answer. A missing or stale answer is unknown, and
unknown is treated as private. The GitHub check itself runs in the background loop, never on
an anonymous GET. The loop asks again at `REFRESH_AFTER`, an hour before `RECHECK_AFTER`
expires the answer, so a still-public repository does not lose its links while the next
pass is due.

A check that could not tell is asked again after `RETRY_AFTER` (15 minutes), not the
five-hour refresh wait — still well inside GitHub's 60 unauthenticated requests an hour.
A failed check does not replace an earlier definite answer still inside `RECHECK_AFTER`:
that answer keeps its own `checked_at`, so it still expires on schedule, while `failed_at`
schedules the retry (GRPH-3719).
"""
# area: core
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Project, utcnow

RECHECK_AFTER = timedelta(hours=6)
REFRESH_AFTER = timedelta(hours=5)
RETRY_AFTER = timedelta(minutes=15)


def _fetch(repo_url: str) -> bool | None:
    """True public, False private, None could not tell. Never raises."""
    host, _, path = repo_url.partition("/")
    if host != "github.com" or path.count("/") != 1:
        return None
    try:
        r = httpx.get(f"https://api.github.com/repos/{path}", timeout=5.0,
                      headers={"Accept": "application/vnd.github+json"})
        if r.status_code == 404:
            return False  # unauthenticated: a private repository reads as not found
        if r.status_code != 200:
            return None
        private = r.json().get("private")
        return (not private) if isinstance(private, bool) else None
    except Exception:  # noqa: BLE001 — a failed check is "unknown", never an error
        return None


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_checked(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _aware(value)
    try:
        return _aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def owned_repos(project: Project) -> list[str]:
    """The repositories this project currently owns, `repo_url` first."""
    out: list[str] = []
    for value in [project.repo_url, *(project.repos or [])]:
        if value and value not in out:
            out.append(value)
    return out


def _entry(project: Project, repo: str) -> dict | None:
    vis = project.repo_visibility or {}
    entry = vis.get(repo)
    return entry if isinstance(entry, dict) else None


def _sync_primary(project: Project) -> None:
    """Keep `repo_public` / `repo_public_checked_at` as the primary repository's answer."""
    entry = _entry(project, project.repo_url) if project.repo_url else None
    if not entry:
        project.repo_public = None
        project.repo_public_checked_at = None
        return
    public = entry.get("public")
    project.repo_public = public if isinstance(public, bool) else None
    project.repo_public_checked_at = _parse_checked(entry.get("checked_at"))


def forget_unowned(project: Project) -> None:
    """Drop recorded answers for repositories the project no longer owns."""
    owned = set(owned_repos(project))
    vis = dict(project.repo_visibility or {})
    project.repo_visibility = {repo: entry for repo, entry in vis.items() if repo in owned}
    _sync_primary(project)


def recorded_public(project: Project | None, repo: str | None) -> bool:
    """True only when this owned repository has a fresh recorded public answer. Read-only."""
    if project is None or not repo or repo not in owned_repos(project):
        return False
    entry = _entry(project, repo)
    if not entry:
        return False
    checked = _parse_checked(entry.get("checked_at"))
    if checked is None or utcnow() - checked >= RECHECK_AFTER:
        return False
    return entry.get("public") is True


def _needs_check(project: Project, repo: str) -> bool:
    entry = _entry(project, repo)
    if not entry:
        return True
    now = utcnow()
    checked = _parse_checked(entry.get("checked_at"))
    failed = _parse_checked(entry.get("failed_at"))
    if failed is not None and (checked is None or failed >= checked):
        return now - failed >= RETRY_AFTER
    if checked is None:
        return True
    if entry.get("public") is None:
        return now - checked >= RETRY_AFTER
    return now - checked >= REFRESH_AFTER


def refresh(db: Session, project: Project) -> dict[str, bool | None]:
    """Ask GitHub about every owned repository and record each answer."""
    now = utcnow()
    vis = dict(project.repo_visibility or {})
    answers: dict[str, bool | None] = {}
    for repo in owned_repos(project):
        answer = _fetch(repo)
        answers[repo] = answer
        if answer is None:
            previous = vis.get(repo)
            previous = previous if isinstance(previous, dict) else None
            checked = _parse_checked(previous.get("checked_at")) if previous else None
            keep = (
                previous is not None
                and isinstance(previous.get("public"), bool)
                and checked is not None
                and now - checked < RECHECK_AFTER
            )
            if keep:
                vis[repo] = {**previous, "failed_at": now.isoformat()}
            else:
                vis[repo] = {
                    "public": None,
                    "checked_at": now.isoformat(),
                    "failed_at": now.isoformat(),
                }
        else:
            vis[repo] = {"public": answer, "checked_at": now.isoformat()}
    owned = set(owned_repos(project))
    project.repo_visibility = {repo: entry for repo, entry in vis.items() if repo in owned}
    _sync_primary(project)
    db.commit()
    return answers


def refresh_due(db: Session) -> int:
    """Refresh every project that has an owned repository whose answer is missing or stale."""
    n = 0
    for project in db.scalars(select(Project)):
        repos = owned_repos(project)
        if repos and any(_needs_check(project, repo) for repo in repos):
            refresh(db, project)
            n += 1
    return n


def known_public(db: Session, project_id: str | None) -> bool:
    """Whether the primary repository is known public from the recorded answer. Read-only."""
    project = db.get(Project, project_id) if project_id else None
    if project is None or not project.repo_url:
        return False
    return recorded_public(project, project.repo_url)
