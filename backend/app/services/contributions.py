"""Contribution methods for a project's repositories (GRPH-3554, P170).

Each project repository has one method:

- `own` (default): branches are pushed to this repository, finished work goes nowhere else.
- `fork`: branches go to this repository, a fork; finished work is sent to the target by PR.
- `follow`: like `fork` with sending turned off.
- `shared`: this repository is run by someone else; its target repository is itself and
  an integration branch follows the target branch.

A repository with no `RepoContribution` row is `own`, so a project that never sets one
behaves exactly as before. This module is the only writer of those rows.
"""
# area: core
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import Validation
from app.models import RepoContribution
from app.services.projects import normalize_repo_url

METHODS = ("own", "fork", "follow", "shared")
DEFAULT_METHOD = "own"
#: Methods that track a different target repository.
TARGETED_METHODS = ("fork", "follow")


def _key(raw: str, *, field: str = "repository") -> str:
    """Use the same key for a remote and a stored project address, including App.GIT."""
    try:
        key = normalize_repo_url(raw)
    except ValueError as exc:
        raise Validation(f"{field}: {exc}") from exc
    if not key:
        raise Validation(f"a contribution setting needs a {field}")
    while key.endswith(".git"):
        key = key.removesuffix(".git")
    return key


def _paths(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out: list[str] = []
    for entry in raw:
        path = str(entry).strip()
        if path and path not in out:
            out.append(path)
    return out


def _branch(raw) -> str | None:
    value = str(raw).strip() if raw is not None else ""
    return value or None


def row_for(db: Session, project_id: str, repo: str) -> RepoContribution | None:
    """The stored row for one repository, or None when the repository has no setting."""
    return db.scalar(
        select(RepoContribution).where(
            RepoContribution.project_id == project_id,
            RepoContribution.repo == _key(repo),
        )
    )


def view(repo: str, row: RepoContribution | None = None) -> dict:
    """The public shape of a setting. A missing row is `own`."""
    return {
        "repo": _key(repo),
        "method": row.method if row is not None else DEFAULT_METHOD,
        "target_repo": row.target_repo if row is not None else None,
        "target_branch": row.target_branch if row is not None else None,
        "auto_merge": bool(row.auto_merge) if row is not None else False,
        "never_sent_paths": list(row.never_sent_paths or []) if row is not None else [],
    }


def read(db: Session, project_id: str, repo: str) -> dict:
    """Read one repository's setting; no row reads as `own`."""
    return view(repo, row_for(db, project_id, repo))


def list_for_project(db: Session, project_id: str) -> list[dict]:
    """Every stored setting for the project, ordered by repository."""
    rows = db.scalars(
        select(RepoContribution)
        .where(RepoContribution.project_id == project_id)
        .order_by(RepoContribution.repo)
    )
    return [view(row.repo, row) for row in rows]


def set_contribution(
    db: Session,
    project_id: str,
    repo: str,
    *,
    method: str = DEFAULT_METHOD,
    target_repo: str | None = None,
    target_branch: str | None = None,
    auto_merge: bool = False,
    never_sent_paths: list[str] | None = None,
) -> dict:
    """Store one repository's contribution method and return its view.

    The method must be one of `METHODS`; an unknown method is refused by name. `fork`
    and `follow` need a target repository other than the repository itself — GitHub's
    fork link is never consulted, so any other repository is accepted. For `shared` the
    target repository is the repository itself.
    """
    raw_method = method
    cleaned_method = str(method or "").strip().lower()
    if cleaned_method not in METHODS:
        raise Validation(
            f"unknown contribution method {raw_method!r}; methods are {', '.join(METHODS)}"
        )
    normalized_repo = _key(repo)
    normalized_target = (
        _key(target_repo, field="target repository") if target_repo and target_repo.strip() else None
    )

    if cleaned_method in TARGETED_METHODS:
        if not normalized_target:
            raise Validation(
                f"method {cleaned_method!r} needs a target repository"
            )
        if normalized_target == normalized_repo:
            raise Validation(
                f"method {cleaned_method!r} refuses a target that is the repository itself: "
                f"{normalized_repo}"
            )
    elif cleaned_method == "shared":
        if normalized_target and normalized_target != normalized_repo:
            raise Validation(
                f"method 'shared' has the repository as its target; got {normalized_target!r}"
            )
        normalized_target = normalized_repo

    row = row_for(db, project_id, normalized_repo)
    if row is None:
        row = RepoContribution(
            id=uuid.uuid4().hex, project_id=project_id, repo=normalized_repo
        )
        db.add(row)
    row.method = cleaned_method
    row.target_repo = normalized_target
    row.target_branch = _branch(target_branch)
    row.auto_merge = bool(auto_merge)
    row.never_sent_paths = _paths(never_sent_paths)
    db.flush()
    return view(normalized_repo, row)


def clear(db: Session, project_id: str, repo: str) -> dict:
    """Remove a repository's row so it reads as `own` again."""
    row = row_for(db, project_id, repo)
    if row is not None:
        db.delete(row)
        db.flush()
    return view(repo)
