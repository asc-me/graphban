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


def _normalize(raw, *, field: str) -> str | None:
    try:
        return normalize_repo_url(raw, accept_key=True)
    except ValueError as exc:
        raise Validation(f"{field}: {exc}") from exc


def _repo(raw, *, field: str = "repository") -> str:
    repo = _normalize(raw, field=field)
    if not repo:
        raise Validation(f"a contribution setting needs a {field}")
    return repo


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
    """The stored row for one repository, or None when the repository has no setting.

    `repo` is the stored key. Callers normalize the user's spelling once and pass that
    key through. Normalizing again strips a repository whose name ends in `.git`
    (`https://github.com/acme/app.git.git` stores as `github.com/acme/app.git`) and the
    read or the update hits `github.com/acme/app` instead.
    """
    return db.scalar(
        select(RepoContribution).where(
            RepoContribution.project_id == project_id,
            RepoContribution.repo == repo,
        )
    )


def view(repo: str, row: RepoContribution | None = None) -> dict:
    """The public shape of a setting. A missing row is `own`."""
    return {
        "repo": repo,
        "method": row.method if row is not None else DEFAULT_METHOD,
        "target_repo": row.target_repo if row is not None else None,
        "target_branch": row.target_branch if row is not None else None,
        "auto_merge": bool(row.auto_merge) if row is not None else False,
        "never_sent_paths": list(row.never_sent_paths or []) if row is not None else [],
    }


def read(db: Session, project_id: str, repo: str) -> dict:
    """Read one repository's setting; no row reads as `own`."""
    normalized = _repo(repo)
    return view(normalized, row_for(db, project_id, normalized))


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
    normalized_repo = _repo(repo)
    normalized_target = _normalize(target_repo, field="target repository")

    if cleaned_method in TARGETED_METHODS:
        if not normalized_target:
            raise Validation(
                f"method {cleaned_method!r} needs a target repository"
            )
        # A bare name ending in .git can be a stored key or a remote. Compare
        # the original inputs under both readings so we only strip one suffix.
        if (
            normalized_target == normalized_repo
            or normalize_repo_url(target_repo) == normalize_repo_url(repo)
        ):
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
    normalized = _repo(repo)
    row = row_for(db, project_id, normalized)
    if row is not None:
        db.delete(row)
        db.flush()
    return view(normalized)
