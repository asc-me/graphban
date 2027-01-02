"""GRPH-3575: a save on a `bug` item must not read one row per signed-off review check."""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select

from app.models import HarnessReviewCheck, WorkClassification
from app.services import harness as hsvc
from app.services import items as items_svc
from tests import test_prd41_s3 as s3

PATH = "backend/app/services/thing.py"


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "BugSave"}, headers=auth).json()["id"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@contextmanager
def _statements():
    from app.db import engine

    seen: list[str] = []

    def _hook(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", _hook)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _hook)


def _item(db, proj, title="reviewed", **kw):
    kw.setdefault("touchpoints", [PATH])
    return items_svc.create_item(db, title=title, project_id=proj, **kw)


def _check(db, proj, item_id, *, ago=timedelta(days=1), kind="confirmed"):
    row = HarnessReviewCheck(
        id=f"hrc_{uuid.uuid4().hex[:12]}", project_id=proj, delegation_id=uuid.uuid4().hex,
        item_id=item_id, reviewer_agent_id="r", verdict="signed_off", kind=kind,
        verdict_at=datetime.now(timezone.utc) - ago)
    db.add(row)
    return row


def _bug(db, proj, **kw):
    kw.setdefault("tags", ["bug"])
    return _item(db, proj, title="a bug", status="next", **kw)


def _finish(db, bug_id):
    items_svc.update_item(db, bug_id, status="done", evidence=[{
        "kind": "attestation", "adapter": "test", "commit": "abc",
        "predicates": [{"name": "suite_green", "passed": True}]}])


def _state(db, check_id):
    db.expire_all()
    row = db.get(HarnessReviewCheck, check_id)
    return row.kind, row.unconfirmed


def _count_save(db, proj, checks: int) -> list[str]:
    for n in range(checks):
        # Outside the window and inside it, so neither kind of row is read one at a time.
        item = _item(db, proj, title=f"r{n}", touchpoints=[f"backend/other/{n}.py"])
        _check(db, proj, item.id, ago=timedelta(days=1 if n % 2 else 40))
    db.commit()
    bug = _bug(db, proj)
    bug_id = bug.id
    db.expire_all()
    with _statements() as seen:
        items_svc.update_item(db, bug_id, tags=["bug", "regression"])
    assert any("harness_review_checks" in s for s in seen)
    return seen


@pytest.mark.parametrize("checks", [10, 1000])
def test_a_bug_save_runs_the_same_number_of_queries(db, proj, checks):
    baseline = len(_count_save(db, proj, 2))
    # Same project, more checks: the count must not move with them.
    assert len(_count_save(db, proj, checks)) == baseline


def test_an_evidence_only_save_reads_no_review_checks(db, proj):
    item = _item(db, proj)
    _check(db, proj, item.id)
    db.commit()
    bug_id = _bug(db, proj).id
    db.expire_all()
    with _statements() as seen:
        items_svc.update_item(db, bug_id, evidence=[{"kind": "note", "detail": "n"}])
    assert not [s for s in seen if "harness_review_checks" in s]


@pytest.mark.parametrize("ago,change,expected", [
    (timedelta(days=1), {}, ("miss", True)),
    (timedelta(days=20), {}, ("confirmed", False)),
    (-timedelta(days=1), {}, ("confirmed", False)),
    (timedelta(days=1), {"touchpoints": ["backend/elsewhere.py"]}, ("miss", True)),
    (timedelta(days=1), {"description": "GRPH-1 depends on the thing"}, ("not_known", False)),
    (timedelta(days=1), {"status": "done"}, ("miss", False)),
    (timedelta(days=1), {"tags": ["bug", "not-a-bug"]}, ("withdrawn", False)),
])
def test_verdicts_for_a_filed_bug(db, proj, ago, change, expected):
    item = _item(db, proj)
    check_id = _check(db, proj, item.id, ago=ago).id
    db.commit()
    kw = {"touchpoints": [PATH], "tags": ["bug"], "status": "next",
          "description": f"caused by {item.id}", **change}
    done = kw.pop("status") == "done"
    bug_id = items_svc.create_item(db, title="a bug", project_id=proj, status="next", **kw).id
    if done:
        _finish(db, bug_id)
    assert _state(db, check_id) == expected


def test_later_changes_to_the_bug_update_the_check(db, proj):
    item = _item(db, proj)
    check_id = _check(db, proj, item.id).id
    db.commit()
    bug_id = _bug(db, proj, touchpoints=["backend/elsewhere.py"]).id
    assert _state(db, check_id) == ("confirmed", False)
    items_svc.update_item(db, bug_id, description=f"caused by {item.id}")
    assert _state(db, check_id) == ("miss", True)
    _finish(db, bug_id)
    assert _state(db, check_id) == ("miss", False)
    items_svc.update_item(db, bug_id, tags=["bug", "not-a-bug"])
    assert _state(db, check_id) == ("withdrawn", False)


def test_an_unrelated_classification_withdraws(db, proj):
    item = _item(db, proj)
    check_id = _check(db, proj, item.id).id
    db.commit()
    bug = _bug(db, proj, description=f"caused by {item.id}")
    db.add(WorkClassification(item_id=bug.id, prd_id="p", outcome="unrelated",
                              reasoning="r", confidence=0.9, graded_by="t"))
    db.commit()
    hsvc.on_bug_updated(db, bug)
    db.commit()
    assert _state(db, check_id) == ("withdrawn", False)


def test_an_old_miss_is_not_withdrawn(db, proj):
    item = _item(db, proj)
    old = timedelta(days=hsvc.WITHDRAWAL_DAYS + 5)
    check = _check(db, proj, item.id, ago=old, kind="miss")
    check_id = check.id
    db.commit()
    bug = _bug(db, proj, touchpoints=["backend/elsewhere.py"])
    # Filed inside the window of that old verdict.
    bug.created_at = datetime.now(timezone.utc) - old + timedelta(days=1)
    bug.touchpoints = [PATH]
    db.commit()
    items_svc.update_item(db, bug.id, tags=["bug", "not-a-bug"])
    assert _state(db, check_id) == ("miss", False)
    assert db.scalar(select(HarnessReviewCheck.contradicted_by).where(
        HarnessReviewCheck.id == check_id)) is None


def test_signing_off_a_bug_confirms_its_miss(client, auth, db, proj):
    """`sign_off` writes `done` itself, and no later evidence-only save would catch up."""
    key = client.post("/api/api-keys", json={"name": "bs", "project_id": proj,
                                             "scopes": ["read", "write", "gate"]},
                      headers=auth).json()["plaintext"]
    item = _item(db, proj)
    check_id = _check(db, proj, item.id).id
    db.commit()
    bug_id = items_svc.create_item(db, title="a bug", description=f"caused by {item.id}",
                                   project_id=proj, status="next",
                                   tags=["bug"], touchpoints=[PATH]).id
    builder = s3._agent(client, key, "builder", capabilities={"vendor": "a", "model": "m"})
    assert items_svc.claim_item(db, bug_id, builder) is not None
    s3._ok(s3._mcp(client, key, "update_item",
                   {"id": bug_id, "status": "review", "agent_id": builder}))
    assert _state(db, check_id) == ("miss", True)
    reviewer = s3._agent(client, key, "reviewer", capabilities={"vendor": "b", "model": "n"})
    s3._ok(s3._mcp(client, key, "sign_off", {
        "id": bug_id, "agent_id": reviewer,
        "evidence": [{"kind": "note", "detail": "read"}]}))
    assert _state(db, check_id) == ("miss", False)


def test_classifying_a_bug_unrelated_withdraws(db, proj, monkeypatch):
    from types import SimpleNamespace

    from app.models import Item
    from app.services import platform as platform_svc
    from app.services import prds as prd_svc

    item = _item(db, proj)
    check_id = _check(db, proj, item.id).id
    db.commit()
    bug = _bug(db, proj, description=f"caused by {item.id}")
    prd = prd_svc.create_prd(db, title="goal", project_id=proj)
    bug.prd_id, bug.status = prd.id, "done"
    db.commit()
    monkeypatch.setattr(prd_svc, "baseline_of", lambda *a, **kw: SimpleNamespace(version=1))
    monkeypatch.setattr(prd_svc, "_judge_context", lambda *a: "")
    monkeypatch.setattr(prd_svc, "_grader_id", lambda *a: "t")
    monkeypatch.setattr(platform_svc, "resolve_role", lambda *a: SimpleNamespace(
        provider_id="x", chat=SimpleNamespace(
            chat=lambda **kw: '{"outcome": "unrelated", "confidence": 0.9}')))
    assert prd_svc.classify_work(db, db.get(Item, bug.id)).outcome == "unrelated"
    assert _state(db, check_id) == ("withdrawn", False)


@pytest.mark.parametrize("n", [2, 40])
def test_a_bug_save_runs_no_link_query_per_sharing_signoff(db, proj, n):
    for i in range(n):
        item = _item(db, proj, title=f"s{i}")
        _check(db, proj, item.id)
    db.commit()
    bug_id = _bug(db, proj).id
    db.expire_all()
    with _statements() as seen:
        items_svc.update_item(db, bug_id, tags=["bug", "regression"])
    links = [s for s in seen if "FROM links" in s]
    assert len(links) <= 1, (n, len(links))
