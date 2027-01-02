"""GRPH-3705: a sign-off is a missed bug only when the bug is tied to the work signed off."""
import asyncio
import inspect
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import HarnessReviewCheck
from app.services import harness as hsvc
from app.services import items as items_svc
from app.services import links as links_svc
from test_bug_update_query_count import (  # noqa: F401
    PATH, _bug, _check, _item, _state, _statements, db, proj,
)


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


@pytest.mark.parametrize("text", [
    "GRPH-1 depends on GRPH-2",
    "| GRPH-2723 | 1200 |",
    "the existing GRPH-2421 delete tests pass",
])
def test_a_plain_mention_is_not_blame(db, proj, text):
    item, cid = _setup(db, proj)
    _bug(db, proj, description=f"{text} (see {item.id})")
    assert _state(db, cid) == ("not_known", False)


@pytest.mark.parametrize("fmt", [
    "caused by {id}", "Broken by {id}", "introduced in {id}", "{id} broke the page",
    "regression from {id}",
])
def test_blame_wording_beside_the_id_is_a_miss_without_a_shared_file(db, proj, fmt):
    item, cid = _setup(db, proj)
    _bug(db, proj, description=fmt.format(id=item.id), touchpoints=["backend/elsewhere.py"])
    assert _state(db, cid) == ("miss", True)


def test_a_link_to_the_ticket_is_a_miss_without_a_shared_file_nightly(db, proj):
    item, cid = _setup(db, proj)
    bug = _bug(db, proj, touchpoints=["backend/elsewhere.py"])
    assert _state(db, cid) == ("confirmed", False)
    links_svc.create_link(db, a=bug.id, b=item.id, type_="fixes", project_id=proj)
    db.commit()
    hsvc.check_reviews(db, proj)
    db.commit()
    assert _state(db, cid) == ("miss", True)
    hsvc.check_reviews(db, proj)
    db.commit()
    assert _state(db, cid) == ("miss", True)


# ---- GRPH-3799: the pass runs nightly, reads once, skips early, and isolates failures -----


def test_a_pass_reads_the_projects_items_once_not_once_per_check(db, client, auth):
    counts = {}
    for n in (2, 40):
        pid = client.post("/api/projects", json={"name": f"Q{n}"}, headers=auth).json()["id"]
        for i in range(n):
            item = _item(db, pid, title=f"r{i}", touchpoints=[f"backend/other/{i}.py"])
            _check(db, pid, item.id)
        _bug(db, pid, touchpoints=["backend/elsewhere.py"])
        db.commit()
        db.expire_all()
        with _statements() as seen:
            hsvc.check_reviews(db, pid)
        db.commit()
        counts[n] = len(seen)
    assert counts[2] == counts[40]


def test_a_bug_outside_the_window_is_skipped_before_its_text_is_searched(
        db, proj, monkeypatch):
    item, cid = _setup(db, proj, [f"{PATH}::build"])
    bug = _bug(db, proj, touchpoints=[f"{PATH}::build"])
    bug.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    db.commit()
    called = []
    real = hsvc._names_item

    def spy(bug_row, item_id):
        called.append(bug_row.id)
        return real(bug_row, item_id)

    monkeypatch.setattr(hsvc, "_names_item", spy)
    hsvc.check_reviews(db, proj)
    db.commit()
    assert bug.id not in called
    assert _state(db, cid) == ("confirmed", False)


def test_one_project_failing_does_not_stop_the_others_and_is_logged(
        db, client, auth, monkeypatch, caplog):
    p1 = client.post("/api/projects", json={"name": "P1"}, headers=auth).json()["id"]
    p2 = client.post("/api/projects", json={"name": "P2"}, headers=auth).json()["id"]
    _setup(db, p1)
    _setup(db, p2)
    seen = []
    real = hsvc._recompute_check

    def maybe(db_, check, *args, **kwargs):
        if check.project_id == p1:
            raise RuntimeError("project one broke")
        seen.append(check.id)
        return real(db_, check, *args, **kwargs)

    monkeypatch.setattr(hsvc, "_recompute_check", maybe)
    with caplog.at_level(logging.ERROR, logger="app.services.harness"):
        hsvc.check_reviews_all(db)
    assert seen
    assert all(db.get(HarnessReviewCheck, cid).project_id == p2 for cid in seen)
    assert f"review checks failed for project {p1}" in caplog.text


def test_lifespan_starts_and_stops_the_review_checks_loop():
    from app import main

    src = inspect.getsource(main.lifespan)
    assert "_review_checks_loop" in src
    assert "review_checks_seconds" in src
    assert "review_checks_task" in src


def test_the_loop_runs_a_pass_at_startup_without_waiting(monkeypatch):
    import app.main as main

    calls = {"n": 0}

    def pass_once():
        calls["n"] += 1
        return 0

    monkeypatch.setattr(main, "_review_checks_pass", pass_once)
    monkeypatch.setattr(main.settings, "review_checks_seconds", 3600, raising=False)

    async def drive():
        task = asyncio.create_task(main._review_checks_loop())
        deadline = asyncio.get_event_loop().time() + 1
        while calls["n"] < 1 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert calls["n"] == 1


def test_a_raising_pass_does_not_end_the_loop(monkeypatch):
    import app.main as main

    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "_review_checks_pass", boom)
    monkeypatch.setattr(main.settings, "review_checks_seconds", 0.01, raising=False)

    async def drive():
        task = asyncio.create_task(main._review_checks_loop())
        deadline = asyncio.get_event_loop().time() + 2
        while calls["n"] < 2 and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert calls["n"] >= 2
