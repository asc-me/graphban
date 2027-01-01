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
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import Validation
from app.models import RepoContribution, utcnow
from app.services.projects import normalize_repo_url

METHODS = ("own", "fork", "follow", "shared")
DEFAULT_METHOD = "own"
#: Methods that track a different target repository.
TARGETED_METHODS = ("fork", "follow")
#: What a watcher last read of the target (GRPH-3556). Unknown until a watcher reports, so
#: an unreported target is never shown as readable.
TARGET_UNKNOWN = "unknown"
TARGET_READABLE = "readable"
TARGET_UNREADABLE = "unreadable"
TARGET_STATES = (TARGET_UNKNOWN, TARGET_READABLE, TARGET_UNREADABLE)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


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
    checked = row.target_checked_at if row is not None else None
    return {
        "repo": _key(repo),
        "method": row.method if row is not None else DEFAULT_METHOD,
        "target_repo": row.target_repo if row is not None else None,
        "target_branch": row.target_branch if row is not None else None,
        "auto_merge": bool(row.auto_merge) if row is not None else False,
        "never_sent_paths": list(row.never_sent_paths or []) if row is not None else [],
        "target_state": (row.target_state if row is not None else TARGET_UNKNOWN)
        or TARGET_UNKNOWN,
        "target_checked_at": _aware(checked).isoformat() if checked else None,
        "target_can_open_pr": (row.target_can_open_pr if row is not None else None),
        "branches": list(row.branches or []) if row is not None else [],
    }


def read(db: Session, project_id: str, repo: str) -> dict:
    """Read one repository's setting; no row reads as `own`."""
    return view(repo, row_for(db, project_id, repo))


def _no_repository() -> dict:
    """What an agent reads when there is no repository to report."""
    return {
        "repo": None,
        "method": DEFAULT_METHOD,
        "target_repo": None,
        "target_branch": None,
        "auto_merge": False,
        "never_sent_paths": [],
        "target_state": TARGET_UNKNOWN,
        "target_checked_at": None,
        "target_can_open_pr": None,
        "branches": [],
    }


def for_agent(db: Session, project_id: str | None, repo: str | None) -> dict:
    """The contribution setting as `get_context` hands it to an agent (GRPH-3557, P170).

    A project with no repository, or a repository with no stored row, reads as `own`.
    `target_state` carries the last watcher report — `unknown` until one reports — so an
    unreadable target is reported as unreadable, never as a readable or current fork.

    An address that does not parse is the same answer. Writes normalize addresses now, so
    this is an older row (`"app"`, a local path). `_key` still refuses it; this read must
    not, because `get_context` is every agent's first call.
    """
    if not project_id or not repo:
        return _no_repository()
    try:
        _key(repo)
    except Validation:
        return _no_repository()
    return read(db, project_id, repo)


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
    auto_merge: bool | None = None,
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
    previous_target = row.target_repo if row is not None else None
    # Starting to track a target defaults to merging after tests pass. Preserve
    # the saved choice when the repository already tracks a target.
    if auto_merge is None:
        if row is None or row.method == DEFAULT_METHOD:
            auto_merge = cleaned_method != DEFAULT_METHOD
        else:
            auto_merge = row.auto_merge
    if row is None:
        row = RepoContribution(
            id=uuid.uuid4().hex, project_id=project_id, repo=normalized_repo
        )
        db.add(row)
    row.method = cleaned_method
    row.target_repo = normalized_target
    if normalized_target != previous_target or not normalized_target:
        # A different target has not been read yet; the old report was about another repo.
        row.target_state = TARGET_UNKNOWN
        row.target_checked_at = None
        row.target_can_open_pr = None
        row.branches = []
    row.target_branch = _branch(target_branch)
    row.auto_merge = auto_merge
    row.never_sent_paths = _paths(never_sent_paths)
    db.flush()
    return view(normalized_repo, row)


#: The most target branches a report stores (GRPH-3717): busiest first.
MAX_TARGET_BRANCHES = 20


def _can_open_pr(raw) -> bool | None:
    """True, False or None. A non-bool is refused rather than coerced into an answer."""
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise Validation("can_open_pr must be true, false or null")
    return raw


def _branches(raw) -> list[dict]:
    """Validate a target branch report: `{name, merged_count}`, busiest first, at most 20."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise Validation("branches must be a list of {name, merged_count}")
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise Validation("branches must be a list of {name, merged_count}")
        name = str(entry.get("name") or "").strip()
        if not name:
            raise Validation("a target branch needs a name")
        count = entry.get("merged_count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise Validation(f"branch {name!r} needs a non-negative integer merged_count")
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "merged_count": count})
    # Stable sort: busiest first, keeping the watcher's own tie order.
    out.sort(key=lambda row: -row["merged_count"])
    return out[:MAX_TARGET_BRANCHES]


def record_target_report(
    db: Session,
    project_id: str,
    repo: str,
    *,
    target_repo: str,
    readable: bool,
    checked_at: datetime | None = None,
    can_open_pr: bool | None = None,
    branches: list[dict] | None = None,
) -> dict:
    """Store what a watcher read of this repository's target, and when it read it.

    `target_repo` is the target the watcher actually read. It is normalized with `_key` and
    must be the stored target: a report about a target the row no longer names is refused,
    and the stored state and time stay as they were. The person's GitHub login stays on the
    watcher's machine and is never stored or passed here. A repository without a stored
    target cannot be reported and is refused rather than silently creating a setting.

    `can_open_pr` is true, false, or None when the watcher could not tell; an omitted
    report (an older watcher) stores None rather than keeping an older answer. `branches`
    is stored when sent; omitted keeps the last branch list, because branch counting has
    its own slower refresh. A report from an older watcher sends neither and is accepted.
    """
    normalized_repo = _key(repo)
    row = row_for(db, project_id, normalized_repo)
    if row is None:
        raise Validation(
            f"no contribution setting is stored for {normalized_repo}; the watcher reports "
            "only a repository with a target"
        )
    if not row.target_repo:
        raise Validation(
            f"contribution method {row.method!r} has no target to read for {normalized_repo}"
        )
    reported = _key(target_repo, field="target repository")
    if reported != row.target_repo:
        raise Validation(
            f"this report read {reported}, and the stored target is {row.target_repo}"
        )
    at = _aware(checked_at or utcnow()).astimezone(timezone.utc)
    row.target_state = TARGET_READABLE if readable else TARGET_UNREADABLE
    row.target_checked_at = at
    row.target_can_open_pr = _can_open_pr(can_open_pr)
    if branches is not None:
        row.branches = _branches(branches)
    db.flush()
    return view(normalized_repo, row)


def clear(db: Session, project_id: str, repo: str) -> dict:
    """Remove a repository's row so it reads as `own` again."""
    row = row_for(db, project_id, repo)
    if row is not None:
        db.delete(row)
        db.flush()
    return view(repo)
