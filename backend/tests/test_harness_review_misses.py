"""GRPH-3705: a sign-off is a missed bug only when the bug is tied to the work signed off."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import HarnessReviewCheck
from app.services import harness as hsvc
from app.services import items as items_svc
from app.services import links as links_svc
from test_bug_update_query_count import PATH, _bug, _check, _item, _state, db, proj  # noqa: F401


def _setup(db, proj, tps=None):
    item = _item(db, proj, touchpoints=tps or [PATH])
    cid = _check(db, proj, item.id).id
    db.commit()
    return item, cid


def test_same_file_different_function_is_not_known(db, proj):
    item, cid = _setup(db, proj, [f"{PATH}::build"])
    _bug(db, proj, touchpoints=[f"{PATH}::render"])
    assert _state(db, cid) == ("not_known", False)


def test_a_bug_naming_the_ticket_is_a_miss(db, proj):
    item, cid = _setup(db, proj)
    _bug(db, proj, description=f"regressed by {item.id}")
    assert _state(db, cid) == ("miss", True)


def test_a_bug_linked_found_during_is_a_miss(db, proj):
    item, cid = _setup(db, proj)
    bug = _bug(db, proj)
    assert _state(db, cid) == ("not_known", False)
    links_svc.create_link(db, a=bug.id, b=item.id, type_="found_during", project_id=proj)
    db.commit()
    hsvc.check_reviews(db, proj)
    db.commit()
    assert _state(db, cid) == ("miss", True)


def test_a_bug_in_the_same_function_is_a_miss(db, proj):
    item, cid = _setup(db, proj, [f"{PATH}::build"])
    _bug(db, proj, touchpoints=[f"{PATH}::build"])
    assert _state(db, cid) == ("miss", True)


def test_a_id_that_only_prefixes_another_is_not_named(db, proj):
    item, cid = _setup(db, proj)
    _bug(db, proj, description=f"see {item.id}0 and x{item.id}")
    assert _state(db, cid) == ("not_known", False)


def test_stored_miss_on_a_shared_file_is_worked_out_again_and_stable(db, proj):
    item = _item(db, proj)
    row = _check(db, proj, item.id, kind="miss")
    row.unconfirmed = True
    db.commit()
    cid = row.id
    bug = _bug(db, proj)
    row = db.get(HarnessReviewCheck, cid)
    row.kind, row.unconfirmed, row.contradicted_by = "miss", True, bug.id
    db.commit()
    for _ in range(2):
        hsvc.check_reviews(db, proj)
        db.commit()
        assert _state(db, cid) == ("not_known", False)


def test_miss_rate_leaves_not_known_out_and_counts_it(db, proj):
    for i, kind in enumerate(["miss", "confirmed", "not_known", "not_known", "confirmed"]):
        item = _item(db, proj, title=f"r{i}")
        row = _check(db, proj, item.id, kind=kind)
        row.reviewer_vendor, row.reviewer_model = "anthropic", "opus"
        row.capabilities = ["A4"]
    db.commit()
    cells = [c for c in hsvc.review_cells(db, [proj]) if c["key"]["capability"] == "A4"]
    f2 = cells[0]["f2"]
    assert (f2["miss"], f2["confirmed"], f2["not_known"], f2["n"]) == (1, 2, 2, 3)
    assert f2["rate"] == pytest.approx(0.333, abs=0.001)
