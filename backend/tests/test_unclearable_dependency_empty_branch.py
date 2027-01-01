"""GRPH-3548: a waiting item whose branch recorded `nothing` holds no file, so a dependency
on an item declaring the same new file is sound."""
import pytest

from tests.test_link_dependency_deadlock import (  # noqa: F401
    _call, _code_node, _dep_links, _item, _key, _refused, _set, db,
)

MARK = "gbfleet: build outcome: "


def _setup(client, auth, db, evidence):
    key = _key(client, auth)
    page = _item(client, key, "settings page",
                 ["web/src/views/Settings.tsx", "web/src/lib/api.ts"])
    fix = _item(client, key, "settings follow-up", ["web/src/views/Settings.tsx"])
    _code_node(db, page["project_id"], "web/src/lib/api.ts")
    _set(db, page["id"], branch="gb/settings-page", evidence=evidence)
    return key, page, fix


def _note(outcome):
    return {"kind": "note", "detail": f"{MARK}{outcome}: the branch `gb/settings-page` x"}


def test_empty_branch_allows_the_dependency(client, auth, db):
    key, page, fix = _setup(client, auth, db, [_note("nothing")])
    result = _call(client, key, "link_items",
                   {"a": page["id"], "b": fix["id"], "type": "dependency"})
    assert not result.get("isError"), result
    assert len(_dep_links(db, page["id"], fix["id"])) == 1


def test_branch_with_work_is_refused(client, auth, db):
    key, page, fix = _setup(client, auth, db, [_note("committed")])
    assert "exist only on" in _refused(client, key, page["id"], fix["id"])


def test_branch_with_no_outcome_is_refused(client, auth, db):
    key, page, fix = _setup(client, auth, db, [])
    assert "exist only on" in _refused(client, key, page["id"], fix["id"])


def test_nothing_then_work_is_refused(client, auth, db):
    key, page, fix = _setup(client, auth, db, [_note("nothing"), _note("committed")])
    assert "exist only on" in _refused(client, key, page["id"], fix["id"])


def test_older_branch_nothing_does_not_speak_for_the_current_branch(client, auth, db):
    """A `nothing` receipt for a branch this item no longer holds is not an outcome for
    the branch it holds now. That branch has none, so the link is still refused."""
    from app.services.fleet import _build_outcome_receipt

    key, page, fix = _setup(client, auth, db, [
        _build_outcome_receipt(
            branch="gb/previous", commit=None, outcome="nothing", reason=None),
    ])
    assert "exist only on" in _refused(client, key, page["id"], fix["id"])


def test_latest_outcome_for_the_current_branch_wins(client, auth, db):
    """A later receipt for another branch does not replace this branch's own latest.
    `nothing` on the branch held now still leaves the link sound."""
    from app.services.fleet import _build_outcome_receipt

    key, page, fix = _setup(client, auth, db, [
        _build_outcome_receipt(
            branch="gb/settings-page", commit=None, outcome="nothing", reason=None),
        _build_outcome_receipt(
            branch="gb/previous", commit="a" * 40, outcome="committed", reason=None),
    ])
    result = _call(client, key, "link_items",
                   {"a": page["id"], "b": fix["id"], "type": "dependency"})
    assert not result.get("isError"), result
    assert len(_dep_links(db, page["id"], fix["id"])) == 1
