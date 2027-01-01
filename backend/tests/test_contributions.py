"""Contribution methods — stored setting (GRPH-3554, P170).

A repository with no `RepoContribution` row reads as `own`. Each of the four methods
round-trips; an unknown method is refused by name. `fork` accepts any target repository
(GitHub's parent link is never consulted) and refuses a target that is the repository
itself.

Sabotage:
(a) drop the unknown-method check in `set_contribution` -> the unknown-method test fails.
(b) drop the self-target check for `fork` -> the self-target test fails.
(c) make `read` return the stored row's method regardless of absence (or raise on no row)
    -> the no-row-is-own test fails.
(d) normalize a stored key in read, set_contribution, clear or row_for -> the
    once-normalized key test catches a read, update or deletion of the other row.
(e) strip `.git` case-sensitively in `normalize_repo_url` -> the `.GIT` self-target cases fail.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from app.errors import Validation
from app.models import Project
from app.services import contributions as contrib
from app.services import projects

_BACKEND = pathlib.Path(__file__).parents[1]

REPO = "github.com/acme/app"
TARGET = "github.com/upstream/project"
METHODS = ("own", "fork", "follow", "shared")


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def test_no_row_reads_as_own(db):
    assert contrib.row_for(db, "core", REPO) is None
    setting = contrib.read(db, "core", REPO)
    assert setting == {
        "repo": REPO,
        "method": "own",
        "target_repo": None,
        "target_branch": None,
        "auto_merge": False,
        "never_sent_paths": [],
    }


@pytest.mark.parametrize("method", METHODS)
def test_each_method_round_trips(db, method):
    if method == "own":
        kwargs = dict(target_repo=None, target_branch=None)
    elif method == "shared":
        kwargs = dict(target_repo=REPO, target_branch="integration")
    else:
        kwargs = dict(target_repo=TARGET, target_branch="trunk")
    saved = contrib.set_contribution(
        db, "core", REPO, method=method, auto_merge=True,
        never_sent_paths=["vendor/", "*.lock", "vendor/"], **kwargs,
    )
    db.commit()
    db.expire_all()
    setting = contrib.read(db, "core", REPO)
    assert saved == setting
    assert setting["method"] == method
    assert setting["target_repo"] == kwargs["target_repo"]
    assert setting["target_branch"] == kwargs["target_branch"]
    assert setting["auto_merge"] is True
    assert setting["never_sent_paths"] == ["vendor/", "*.lock"]


def test_unknown_method_is_refused_by_name(db):
    with pytest.raises(Validation) as exc:
        contrib.set_contribution(db, "core", REPO, method="fast-forward")
    assert "fast-forward" in str(exc.value)
    assert contrib.read(db, "core", REPO)["method"] == "own"


def test_fork_accepts_a_target_github_does_not_list_as_parent(db):
    # No GitHub lookup happens: any repository other than this one is a valid target.
    saved = contrib.set_contribution(
        db, "core", REPO, method="fork", target_repo="github.com/someone/entirely-other"
    )
    db.commit()
    assert saved["method"] == "fork"
    assert saved["target_repo"] == "github.com/someone/entirely-other"
    assert contrib.read(db, "core", REPO)["target_repo"] == "github.com/someone/entirely-other"


@pytest.mark.parametrize("method", ["fork", "follow"])
@pytest.mark.parametrize("repo_raw,target_raw", [
    (REPO, "github.com/acme/app.git"),
    ("github.com/acme/app.git", REPO),
    ("https://github.com/Acme/App.git", "git@github.com:acme/app"),
    # `.GIT` is the same repository. A case-sensitive suffix strip, done before
    # lowercasing, leaves it as `github.com/acme/app.git` and the self-target passes.
    ("https://github.com/Acme/App.GIT", "git@github.com:acme/app"),
    ("https://github.com/Acme/App.git", "git@github.com:Acme/App.GIT"),
])
def test_fork_refuses_a_target_that_is_the_repository_itself(db, repo_raw, target_raw, method):
    with pytest.raises(Validation) as exc:
        contrib.set_contribution(
            db, "core", repo_raw, method=method, target_repo=target_raw,
        )
    assert "itself" in str(exc.value)
    assert contrib.read(db, "core", repo_raw)["method"] == "own"


def test_normalized_key_is_used_once(db):
    """The project names two distinct repositories, app.git and app."""
    raw = "https://github.com/acme/app.git.git"
    other = "https://github.com/acme/app.git"
    project = db.get(Project, "core")
    projects.set_repos(project, [raw, other])
    db.commit()
    stored = project.repo_url
    assert stored == "github.com/acme/app.git"
    assert project.repos == [stored, REPO]

    saved = contrib.set_contribution(
        db, "core", raw, method="fork", target_repo=TARGET, target_branch="trunk",
    )
    other_saved = contrib.set_contribution(
        db, "core", other, method="follow", target_repo=TARGET, target_branch="trunk",
    )
    db.commit()
    db.expire_all()
    assert saved["repo"] == stored
    assert saved["method"] == "fork"
    assert other_saved["repo"] == REPO
    assert other_saved["method"] == "follow"
    assert contrib.read(db, "core", raw) == saved
    assert contrib.read(db, "core", project.repo_url) == saved
    assert contrib.read(db, "core", project.repos[1]) == other_saved
    with pytest.raises(Validation, match="itself"):
        contrib.set_contribution(db, "core", project.repo_url, method="fork", target_repo=raw)
    with pytest.raises(Validation, match="itself"):
        contrib.set_contribution(db, "core", raw, method="fork", target_repo=project.repo_url)

    updated = contrib.set_contribution(
        db, "core", project.repo_url, method="shared", target_branch="integration",
    )
    db.commit()
    db.expire_all()
    assert updated["repo"] == stored
    assert updated["method"] == "shared"
    assert updated["target_repo"] == stored
    assert contrib.read(db, "core", raw) == updated
    assert contrib.list_for_project(db, "core") == [other_saved, updated]

    cleared = contrib.clear(db, "core", project.repo_url)
    db.commit()
    db.expire_all()
    assert cleared["repo"] == stored
    assert cleared["method"] == "own"
    assert contrib.read(db, "core", project.repo_url) == cleared
    assert contrib.list_for_project(db, "core") == [other_saved]


def test_fork_normalizes_target_and_repo(db):
    saved = contrib.set_contribution(
        db, "core", "https://github.com/Acme/App.git", method="fork",
        target_repo="git@github.com:Upstream/Project.git",
    )
    assert saved["repo"] == REPO
    assert saved["target_repo"] == TARGET
    assert contrib.list_for_project(db, "core") == [saved]


def test_shared_target_is_the_repository_itself(db):
    saved = contrib.set_contribution(
        db, "core", REPO, method="shared", target_branch="integration"
    )
    assert saved["target_repo"] == REPO
    with pytest.raises(Validation):
        contrib.set_contribution(
            db, "core", REPO, method="shared", target_repo=TARGET
        )


def test_clear_returns_the_repository_to_own(db):
    contrib.set_contribution(
        db, "core", REPO, method="follow", target_repo=TARGET
    )
    db.commit()
    cleared = contrib.clear(db, "core", REPO)
    db.commit()
    assert cleared["method"] == "own"
    assert contrib.read(db, "core", REPO)["method"] == "own"


# ---- migration --------------------------------------------------------------------------------

def _migration():
    # gbfleet renumbers new migrations when another PR lands first.
    versions = _BACKEND / "alembic" / "versions"
    migration, = versions.glob("*_repo_contributions.py")
    spec = importlib.util.spec_from_file_location("mig_repo_contributions", migration)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(eng, fn):
    with eng.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            fn()


def test_contribution_migration_upgrade_and_downgrade_round_trip():
    eng = create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE projects (id VARCHAR PRIMARY KEY)"))
    mod = _migration()
    _run(eng, mod.upgrade)
    cols = {c["name"] for c in inspect(eng).get_columns("repo_contributions")}
    assert {"project_id", "repo", "method", "target_repo", "target_branch",
            "auto_merge", "never_sent_paths"} <= cols
    _run(eng, mod.downgrade)
    assert "repo_contributions" not in inspect(eng).get_table_names()
    _run(eng, mod.upgrade)


def test_contribution_migration_follows_previous_revision():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(_BACKEND / "alembic"))
    revision = script.get_revision(_migration().revision)
    assert revision.down_revision == f"{int(revision.revision) - 1:04d}"
