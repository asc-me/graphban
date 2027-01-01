"""Repository visibility retries and keeping a definite answer through a failed check (GRPH-3719)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.models import Project
from app.services import repo_visibility

REPO = "github.com/acme/app"
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


class _FakeDb:
    def __init__(self, project: Project | None = None):
        self.project = project

    def commit(self) -> None:
        pass

    def scalars(self, _stmt):
        return [self.project] if self.project is not None else []


def _project() -> Project:
    return Project(
        id="p",
        name="P",
        tag="P",
        repo_url=REPO,
        repos=[REPO],
        repo_visibility={},
    )


def _clock(monkeypatch) -> list[datetime]:
    now = [T0]
    monkeypatch.setattr(repo_visibility, "utcnow", lambda: now[0])
    return now


def test_failed_check_keeps_public_answer_until_its_six_hours_expire(monkeypatch):
    now = _clock(monkeypatch)
    project = _project()
    project.repo_visibility = {
        REPO: {"public": True, "checked_at": (now[0] - timedelta(hours=5)).isoformat()}
    }
    monkeypatch.setattr(repo_visibility, "_fetch", lambda _repo: None)

    repo_visibility.refresh(_FakeDb(project), project)

    assert repo_visibility.recorded_public(project, REPO) is True
    assert project.repo_public is True
    # The definite answer kept its own check time.
    assert project.repo_visibility[REPO]["checked_at"] == (
        now[0] - timedelta(hours=5)
    ).isoformat()

    now[0] = T0 + timedelta(hours=1)
    assert repo_visibility.recorded_public(project, REPO) is False


def test_failed_check_is_retried_after_fifteen_minutes_not_five(monkeypatch):
    now = _clock(monkeypatch)
    project = _project()
    db = _FakeDb(project)
    asked: list[str] = []

    def fail(repo):
        asked.append(repo)
        return None

    monkeypatch.setattr(repo_visibility, "_fetch", fail)

    assert repo_visibility.refresh_due(db) == 1
    assert asked == [REPO]

    now[0] = T0 + timedelta(minutes=5)
    assert repo_visibility.refresh_due(db) == 0
    assert asked == [REPO]

    now[0] = T0 + timedelta(minutes=15)
    assert repo_visibility.refresh_due(db) == 1
    assert asked == [REPO, REPO]


def _gh_response(status: int, body=None) -> httpx.Response:
    req = httpx.Request("GET", "https://api.github.com/repos/acme/app")
    return httpx.Response(status, json=body if body is not None else {}, request=req)


@pytest.mark.parametrize(
    "status,body",
    [(404, {}), (200, {"private": True})],
)
def test_public_answer_then_not_found_or_private_is_false_at_once(monkeypatch, status, body):
    now = _clock(monkeypatch)
    project = _project()
    db = _FakeDb(project)

    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: _gh_response(200, {"private": False})
    )
    repo_visibility.refresh(db, project)
    assert repo_visibility.recorded_public(project, REPO) is True

    now[0] = T0 + timedelta(minutes=1)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _gh_response(status, body))
    repo_visibility.refresh(db, project)

    assert repo_visibility.recorded_public(project, REPO) is False
    assert project.repo_public is False
    assert project.repo_visibility[REPO]["public"] is False


def test_first_check_failure_is_not_known_public(monkeypatch):
    _clock(monkeypatch)
    project = _project()
    monkeypatch.setattr(repo_visibility, "_fetch", lambda _repo: None)

    repo_visibility.refresh(_FakeDb(project), project)

    assert repo_visibility.recorded_public(project, REPO) is False
    assert project.repo_public is None
