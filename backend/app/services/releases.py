"""Published releases of a project, and which merged tasks are in each (GRPH-3489, P166).

The caller sends the commits in the release (`commits`). The server never reads the repository,
so a private repository, or a box with no access to it, records a release correctly: the
caller already has the checkout and can run `git rev-list <previous-tag>..<tag>`.

A task is in a release when its merge commit is in `commits` or is the release's own commit.
A merged task with no known merge commit is `unknown`: never unreleased, never released by a
guess. "Released" means published; it says nothing about which install runs it.
"""
# area: accounts
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import Item, Release, utcnow

#: Shorter than this a hex prefix matches too many commits to mean anything.
MIN_SHA = 7


class ReleaseInvalid(ValueError):
    """The call was malformed; the message says what to send."""


def _clean_commits(commits) -> list[str]:
    out: list[str] = []
    for c in commits or []:
        c = str(c).strip().lower()
        if c and c not in out:
            out.append(c)
    return out


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def record_release(db: Session, project_id: str, *, version: str, tag: str, commit: str,
                   published_at: datetime, commits: list[str] | None = None,
                   recorded_by: str = "") -> tuple[Release, bool]:
    """Record a release; returns `(release, created)`.

    Recording the same version again returns the existing release (`created` False) and only
    adds commits the first call did not send, so a retry that sends a fuller list fixes a
    partial record. Its version, tag, commit and publish time are never overwritten."""
    version, tag, commit = version.strip(), tag.strip(), commit.strip().lower()
    if not version or not tag or not commit:
        raise ReleaseInvalid("send version, tag and commit")
    sent = _clean_commits(commits)
    row = db.scalar(select(Release).where(Release.project_id == project_id,
                                          Release.version == version))
    if row is not None:
        merged = list(row.commits or [])
        added = [c for c in sent if c not in merged]
        if added:
            row.commits = merged + added
            db.flush()
        return row, False
    row = Release(project_id=project_id, version=version, tag=tag, commit=commit,
                  published_at=_aware(published_at), commits=sent, recorded_by=recorded_by)
    db.add(row)
    db.flush()
    return row, True


def release_dict(row: Release) -> dict:
    return {"version": row.version, "tag": row.tag, "commit": row.commit,
            "published_at": _aware(row.published_at).isoformat(),
            "commit_count": len(row.commits or [])}


def list_releases(db: Session, project_id: str) -> list[Release]:
    rows = db.scalars(select(Release).where(Release.project_id == project_id)).all()
    return sorted(rows, key=lambda r: (_aware(r.published_at), r.version))


def get_release(db: Session, project_id: str, version: str) -> Release:
    row = db.scalar(select(Release).where(Release.project_id == project_id,
                                          Release.version == version))
    if row is None:
        raise errors.NotFound(f"release {version} not found")
    return row


def _matches(commit: str, sha: str) -> bool:
    """The one match rule: exact, or a hex prefix of at least MIN_SHA either way."""
    return commit == sha or (
        len(commit) >= MIN_SHA and (commit.startswith(sha) or sha.startswith(commit)))


def _contains(release: Release, sha: str) -> bool:
    if len(sha) < MIN_SHA:
        return False
    sha = sha.lower()
    for c in [release.commit, *(release.commits or [])]:
        if _matches(c, sha):
            return True
    return False


class ReleaseIndex:
    """Commit -> releases, built once so a lookup is a bucket hit, not a scan of every release.

    Same match rule as `_contains` (`_matches`: exact, or a hex prefix of at least MIN_SHA
    either way), by bucketing every recorded commit on its first MIN_SHA characters."""

    def __init__(self, releases: list[Release]):
        self.releases = releases
        self._buckets: dict[str, list[tuple[str, int]]] = {}
        for at, r in enumerate(releases):
            for c in {r.commit, *(r.commits or [])}:
                c = str(c or "").lower()
                if len(c) >= MIN_SHA:
                    self._buckets.setdefault(c[:MIN_SHA], []).append((c, at))

    def _hits(self, sha: str) -> list[int]:
        sha = (sha or "").strip().lower()
        if len(sha) < MIN_SHA:
            return []
        return sorted({at for c, at in self._buckets.get(sha[:MIN_SHA], ())
                       if _matches(c, sha)})

    def all(self, sha: str) -> list[Release]:
        """Every release holding `sha`, in recorded order (empty for a sha too short to match)."""
        return [self.releases[at] for at in self._hits(sha)]

    def first(self, sha: str) -> Release | None:
        """The earliest release holding `sha`, or None (also for a sha too short to mean anything)."""
        hits = self._hits(sha)
        return self.releases[hits[0]] if hits else None

    @property
    def first_published(self) -> datetime | None:
        """When the earliest recorded release was published; None when none is recorded."""
        return min((_aware(r.published_at) for r in self.releases), default=None)


_WHEN_UNSET = object()


def predates_records(db: Session, item: Item, first_published: datetime | None, *,
                     when: datetime | None | object = _WHEN_UNSET) -> bool:
    """True when the task merged before the first recorded release was published.

    Such a merge is in no recorded range, so it cannot be called unreleased: its release is
    not known. False when no merge time is recorded (the old answer stands) or no release is.
    Pass `when` from a batched `merge_times` read so a board load does not query per task."""
    from app.services import audit_export  # local: it imports a wide service graph

    if first_published is None:
        return False
    if when is _WHEN_UNSET:
        when, _source = audit_export.merge_time(db, item)
    return when is not None and _aware(when) < first_published


def merged_tasks(db: Session, project_id: str) -> list[tuple[Item, str]]:
    """Every merged task of the project with its merge commit ("" when none is known)."""
    from app.services import audit_export  # local: it imports a wide service graph

    out = []
    for item in db.scalars(select(Item).where(Item.project_id == project_id,
                                              Item.status == "done")).all():
        if not audit_export.is_merged(item):
            continue
        out.append((item, audit_export.merge_commit(item)))
    return out


def _first_published(releases: list[Release]) -> datetime | None:
    return min((_aware(r.published_at) for r in releases), default=None)


def _row(db: Session, item: Item, sha: str, index: ReleaseIndex,
         first_published: datetime | None, when: datetime | None) -> dict:
    if not sha:
        state, first, inside = "unknown", None, []
    else:
        inside = index.all(sha)
        first = inside[0] if inside else None
        state = "released" if first else "unreleased"
        if not first and predates_records(db, item, first_published, when=when):
            state = "unknown"
    return {"id": item.key, "title": item.title, "merge_commit": sha,
            "state": state,
            "first_release": first.version if first else None,
            "releases": [r.version for r in inside]}


def task_releases(db: Session, project_id: str) -> list[dict]:
    """Each merged task: its merge commit, `state` and the release it first went out in.

    `state` is `released` (in a recorded release), `unreleased` (merge commit known, in none)
    or `unknown` (no merge commit on record, or a merge older than the first recorded release's
    publish time: it is in no recorded range, so its release is not known)."""
    from app.services import audit_export  # local: it imports a wide service graph

    releases = list_releases(db, project_id)
    index = ReleaseIndex(releases)
    first_published = _first_published(releases)
    merged = merged_tasks(db, project_id)
    times = audit_export.merge_times(db, [item for item, _sha in merged]) if first_published else {}
    rows = [_row(db, item, sha, index, first_published, times.get(item.id))
            for item, sha in merged]
    return sorted(rows, key=lambda r: r["id"])


def release_tasks(db: Session, release: Release) -> dict:
    """The merged tasks in one release, and which of them first went out in it."""
    from app.services import audit_export  # local: it imports a wide service graph

    releases = list_releases(db, release.project_id)
    if all(r.version != release.version for r in releases):
        # A release not recorded yet (its story is drafted before it is published).
        releases = sorted([*releases, release], key=lambda r: (_aware(r.published_at), r.version))
    index = ReleaseIndex(releases)
    first_published = _first_published(releases)
    merged = merged_tasks(db, release.project_id)
    times = audit_export.merge_times(db, [item for item, _sha in merged]) if first_published else {}
    inside, unknown = [], []
    for item, sha in merged:
        row = _row(db, item, sha, index, first_published, times.get(item.id))
        if release.version in row["releases"]:
            row["first_in_this_release"] = row["first_release"] == release.version
            inside.append(row)
        elif row["state"] == "unknown":
            unknown.append(row)
    inside.sort(key=lambda r: r["id"])
    unknown.sort(key=lambda r: r["id"])
    return {**release_dict(release), "tasks": inside, "unknown": unknown}
