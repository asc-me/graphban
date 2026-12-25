"""`GET /api/fleet` `review_siblings` (GRPH-2844, P143 "Telemetry").

The Fleet page lists what is being built on files an item in review also declares, and which
reviews wait on the hunks of a conflicted rebase.

Sabotage: drop `review_siblings` from the route -> every test that reads it fails; drop the `undeclared`
list -> the undeclared test fails; pass `shared=None` -> the shared-file test fails; list a
recheck a sign-off already answered -> the answered test fails.
"""
import pytest

from app.models import Item
from app.services import fleet as fleet_svc
from app.services import rule_toggles
from tests.test_recheck_hunks import (  # noqa: F401 - `key` and `proj` are fixtures
    LABELS, RESOLVED, _back_in_review_after_a_conflict, _ok, key, proj,
)


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(db, client, key, title, status, touchpoints, **fields):  # noqa: F811
    made = _ok(client, key, "create_item", {"title": title, "touchpoints": touchpoints})
    row = db.get(Item, made["id"])
    row.status = status
    for name, value in fields.items():
        setattr(row, name, value)
    db.commit()
    return row.key


def _read(client, auth, proj):  # noqa: F811
    got = client.get("/api/fleet", params={"project_id": proj}, headers=auth)
    assert got.status_code == 200, got.text
    return got.json()["review_siblings"]


def test_a_build_on_a_file_held_by_a_review_is_listed(client, auth, db, key, proj):  # noqa: F811
    review = _item(db, client, key, "reviewed", "review", ["src/a.py", "src/b.py"])
    build = _item(db, client, key, "sibling", "in_progress", ["src/a.py", "src/c.py"],
                  claimed_by="AGT-1")
    _item(db, client, key, "elsewhere", "in_progress", ["src/z.py"])
    _item(db, client, key, "not started", "next", ["src/a.py"])

    got = _read(client, auth, proj)

    (row,) = got["building"]
    assert (row["key"], row["review_key"], row["files"], row["builder"]) == (
        build, review, ["src/a.py"], "AGT-1")
    assert got["undeclared"] == [] and got["rechecks"] == []


def test_an_item_with_no_touchpoint_is_named_not_read_as_clear(client, auth, db, key, proj):  # noqa: F811
    _item(db, client, key, "reviewed", "review", ["src/a.py"])
    blank = _item(db, client, key, "says nothing", "in_progress", [])

    got = _read(client, auth, proj)

    assert got["building"] == [] and got["undeclared"] == [blank]


def test_a_file_every_item_shares_is_not_an_overlap(client, auth, db, key, proj):  # noqa: F811
    shared = next(p for p in rule_toggles.shared_file_patterns(db, proj) if "*" not in p)
    _item(db, client, key, "reviewed", "review", [shared])
    _item(db, client, key, "sibling", "in_progress", [shared])

    assert _read(client, auth, proj)["building"] == []


def test_another_projects_review_is_not_an_overlap(client, auth, db, key, proj):  # noqa: F811
    _item(db, client, key, "sibling", "in_progress", ["src/a.py"])
    other = client.post("/api/projects", json={"name": "Other"}, headers=auth).json()["id"]
    theirs = client.post("/api/api-keys", json={"name": "o", "project_id": other},
                         headers=auth).json()["plaintext"]
    _item(db, client, theirs, "reviewed", "review", ["src/a.py"])

    assert fleet_svc.review_siblings(db, None)["building"] == []


@pytest.mark.parametrize("signed", [True, False])
def test_a_resolved_conflict_waits_for_a_recheck(client, auth, key, proj, signed):  # noqa: F811
    _back_in_review_after_a_conflict(client, key, signed=signed)

    (row,) = _read(client, auth, proj)["rechecks"]

    assert row["commit"] == RESOLVED and row["hunks"] == LABELS
    assert row["recheck_only"] is signed


def test_a_recheck_a_sign_off_answered_is_not_listed(client, auth, db, key, proj):  # noqa: F811
    item, reviewer = _back_in_review_after_a_conflict(client, key)
    _ok(client, key, "sign_off", {"id": item, "agent_id": reviewer, "commit": RESOLVED,
                                  "evidence": [{"kind": "note", "detail": ", ".join(LABELS)}]})
    row = db.get(Item, item)
    row.status = "review"       # back in review for something else
    db.commit()

    assert _read(client, auth, proj)["rechecks"] == []
