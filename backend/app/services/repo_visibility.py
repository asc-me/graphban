"""Whether a project's repository is public, from GitHub's own answer (GRPH-3716).

Unauthenticated `GET api.github.com/repos/{owner}/{name}`: 200 with `private: false` is public.
Anything else — private, 404, an error, a non-GitHub host, a reply that does not say — is not
known public. The answer is recorded on the project and read again once `RECHECK_AFTER` has
passed, so a repository that turns private stops showing pull request links.
"""
# area: core
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from app.models import Project, utcnow

RECHECK_AFTER = timedelta(hours=6)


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


def refresh(db: Session, project: Project) -> bool | None:
    """Ask GitHub now and record the answer. A failed check records unknown (NULL)."""
    answer = _fetch(project.repo_url) if project.repo_url else None
    project.repo_public = answer
    project.repo_public_checked_at = utcnow()
    db.commit()
    return answer


def known_public(db: Session, project_id: str | None) -> bool:
    project = db.get(Project, project_id) if project_id else None
    if project is None or not project.repo_url:
        return False
    checked = project.repo_public_checked_at
    if checked is None or utcnow() - _aware(checked) >= RECHECK_AFTER:
        refresh(db, project)
    return project.repo_public is True
