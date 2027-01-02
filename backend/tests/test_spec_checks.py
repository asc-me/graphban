"""GRPH-3473: a change is checked against a reviewed, live spec only when it touches code
the spec cites (or its PRD changes the spec)."""
from __future__ import annotations

from app.services import spec_checks
from app.services import spec_reviews as reviews
from tests.test_documents import (  # noqa: F401 — fixtures and builders shared with that module
    ACCEPT_COMMIT, _SPEC_DIAGRAM, _accept, _idea, db, pid)

BODY = ("## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\n"
        "only an admin can delete, enforced in `backend/app/auth/roles.py`")


def _paths(db, pid, paths):
    return spec_checks.checks_for_change(db, project_id=pid, paths=paths)["checks"]


def test_change_to_cited_code_is_checked_and_other_change_is_not(db, pid):
    _idea(db, pid, BODY, by="user:writer")
    _accept(db, pid)
    # live but not reviewed: nothing to check against
    assert _paths(db, pid, ["backend/app/auth/roles.py"]) == []
    reviews.record_review(db, project_id=pid, slug="auth-flow", commit=ACCEPT_COMMIT,
                          sound=["roles"], not_checked=["rates"])
    hit = _paths(db, pid, ["backend/app/auth/roles.py"])
    assert [c["slug"] for c in hit] == ["auth-flow"]
    assert hit[0]["reasons"] == ["cites code"] and hit[0]["paths"] == ["backend/app/auth/roles.py"]
    assert _paths(db, pid, ["backend/app/other.py", "README.md"]) == []
    assert _paths(db, pid, []) == []
