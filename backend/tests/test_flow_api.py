"""GRPH-2984: the Flow page read — headline, stage bar, CI panel, findings, slowest items,
filters and the comparison."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.models import Event, FlowCiJob, FlowStage
from app.services import flow as flow_svc
from app.services import flow_stages as fs
from app.services import items as items_svc

START = datetime(2026, 11, 10, tzinfo=timezone.utc)
END = START + timedelta(days=7)
Q = {"project_id": "core", "start": START.isoformat(), "end": END.isoformat()}


def _h(hours):
    return START + timedelta(hours=hours)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _merged(db, title, spans, *, kind="feature", bounced=False):
    """A done item whose stage rows are exactly `spans`, all closed."""
    item = items_svc.create_item(db, project_id="core", title=title)
    item.kind = kind
    item.status = "done"
    db.commit()
    db.execute(delete(FlowStage).where(FlowStage.item_id == item.id))
    for stage, a, b in spans:
        db.add(FlowStage(project_id="core", item_id=item.id, stage=stage, started_at=a,
                         ended_at=b))
    if bounced:
        db.add(Event(actor_type="system", surface="rest", action="bounce", target_id=item.id,
                     project_id="core", ts=b))
    db.commit()
    return item


def _seed(db):
    """Three items merged in the period (ready to merged 4 h, 6 h, 11 h), one bounced."""
    a = _merged(db, "flow api a", [(fs.READY, _h(0), _h(1)), (fs.BUILDING, _h(1), _h(3)),
                                   (fs.WAITING_FOR_REVIEW, _h(3), _h(4))])
    b = _merged(db, "flow api b", [(fs.READY, _h(10), _h(11)), (fs.BUILDING, _h(11), _h(14)),
                                   (fs.REVIEWING, _h(14), _h(16))], kind="fix")
    c = _merged(db, "flow api c", [(fs.READY, _h(20), _h(21)), (fs.BUILDING, _h(21), _h(23)),
                                   (fs.WAITING_FOR_REWORK, _h(23), _h(29)),
                                   (fs.WAITING_TO_MERGE, _h(29), _h(31))], bounced=True)
    db.add(FlowCiJob(project_id="core", item_id=c.id, head_commit="abc", run_key="r1",
                     job_key="1", name="backend", queued_at=_h(23), started_at=_h(24),
                     completed_at=_h(27)))
    db.commit()
    return a, b, c


def test_the_page_shows_headline_stage_bar_ci_findings_and_slowest(client, auth, db):
    a, b, c = _seed(db)
    r = client.get("/api/flow", params=Q, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["headline"] == {"items_merged": 3, "median_hours": 6.0, "p90_hours": 11.0,
                                "no_bounce_share": 0.667}
    assert body["item_count"] == 3
    # The bar's parts add up to its total, and CI (3 h) is not in it.
    bar = body["stage_bar"]
    assert round(sum(s["hours"] for s in bar["stages"]), 2) == bar["total_hours"] == 18.0
    assert body["total"]["hours"] == 18.0
    assert body["ci"]["in_total"] is False and body["ci"]["overlaps"] == "review"
    assert "overlaps review" in body["ci"]["label"]
    assert body["ci"]["runs"] == 1
    # Three items: below the floor, so the findings are held back with the reason.
    assert body["findings"] is None and body["findings_held"]["item_count"] == 3
    assert [row["item"] for row in body["slowest"]] == [c.key, b.key, a.key]
    assert body["comparison"] is None
    assert body["coverage"]["start"] == START.isoformat()


def test_a_period_with_nothing_merged_has_no_median_not_zero(client, auth):
    r = client.get("/api/flow", params=Q, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["headline"] == {"items_merged": 0, "median_hours": None, "p90_hours": None,
                                    "no_bounce_share": None}


def test_a_project_with_no_forge_shows_ci_as_not_measured_not_zero(client, auth):
    ci = client.get("/api/flow", params=Q, headers=auth).json()["ci"]
    assert ci["measured"] is False and ci["reason"]
    assert ci["runs"] == 0 and ci["not_measured"] == 0
    assert ci["mean_elapsed_seconds"] is None
    assert ci["mean_job_runner_wait_seconds"] is None
    assert ci["mean_job_running_seconds"] is None


def test_compare_with_the_previous_period_shows_both_sides_difference_and_counts(client, auth, db):
    _seed(db)
    _merged(db, "flow api before", [(fs.READY, _h(-30), _h(-29)),
                                    (fs.BUILDING, _h(-29), _h(-27))])
    r = client.get("/api/flow", params={**Q, "compare": "previous"}, headers=auth)
    assert r.status_code == 200, r.text
    cmp = r.json()["comparison"]
    assert cmp["mode"] == "previous"
    assert cmp["baseline"]["start"] == (START - timedelta(days=7)).isoformat()
    assert cmp["baseline"]["end"] == START.isoformat()
    v = cmp["values"]
    assert v["item_count"] == {"current": 3, "baseline": 1, "difference": 2}
    assert v["items_merged"] == {"current": 3, "baseline": 1, "difference": 2}
    assert v["median_hours"] == {"current": 6.0, "baseline": 3.0, "difference": 3.0}
    assert v["no_bounce_share"]["baseline"] == 1.0
    assert v["total_hours"] == {"current": 18.0, "baseline": 2.0, "difference": 16.0}


def test_compare_with_a_release_is_the_same_length_before_it_and_carries_its_label(client, auth, db):
    _seed(db)
    at = START - timedelta(days=1)
    r = client.get("/api/flow", params={**Q, "compare": "release", "at": at.isoformat(),
                                        "label": "v1.4.0"}, headers=auth)
    assert r.status_code == 200, r.text
    cmp = r.json()["comparison"]
    assert cmp["label"] == "v1.4.0" and cmp["mode"] == "release"
    assert cmp["baseline"]["end"] == at.isoformat()
    assert cmp["baseline"]["start"] == (at - timedelta(days=7)).isoformat()
    # Nothing merged before: the difference is not a number, never a zero.
    assert cmp["values"]["median_hours"] == {"current": 6.0, "baseline": None, "difference": None}
    assert cmp["values"]["item_count"] == {"current": 3, "baseline": 0, "difference": 3}


def test_a_release_inside_the_period_splits_it_into_after_and_the_same_length_before(client, auth, db):
    _seed(db)
    at = START + timedelta(days=3)
    r = client.get("/api/flow", params={**Q, "compare": "release", "at": at.isoformat(),
                                        "label": "v1.5.0"}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["start"] == at.isoformat() and body["end"] == END.isoformat()
    cmp = body["comparison"]
    assert cmp["baseline"]["end"] == at.isoformat()
    assert cmp["baseline"]["start"] == (at - (END - at)).isoformat()
    assert "item_count" in cmp["values"] and cmp["baseline"]["item_count"] is not None


@pytest.mark.parametrize("params", [
    {"compare": "date"},                                          # no `at`
    {"compare": "date", "at": END.isoformat()},                   # nothing after it
    {"compare": "sometime"},
    {"kind": "epic"},
    {"start": END.isoformat(), "end": START.isoformat()},
    {"start": "yesterday"},
])
def test_a_malformed_read_is_refused(client, auth, params):
    r = client.get("/api/flow", params={**Q, **params}, headers=auth)
    assert r.status_code == 422, r.text


def test_the_kind_filter_narrows_every_part_ci_included(client, auth, db):
    a, b, c = _seed(db)
    r = client.get("/api/flow", params={**Q, "kind": "fix"}, headers=auth)
    body = r.json()
    assert body["headline"]["items_merged"] == 1 and body["item_count"] == 1
    assert [row["item"] for row in body["slowest"]] == [b.key]
    assert body["stage_bar"]["total_hours"] == 5.0
    assert body["ci"]["measured"] is False and body["ci"]["runs"] == 0
    assert body["filters"]["kind"] == "fix"
    assert body["available_filters"]["kinds"] == items_svc.KINDS


def test_the_prd_filter_takes_a_key(client, auth, db):
    from app.services import prds as prds_svc
    a, b, c = _seed(db)
    prd = prds_svc.create_prd(db, project_id="core", title="flow api prd")
    b.prd_id = prd.id
    db.commit()
    key = prd.key if hasattr(prd, "key") else prd["key"]
    body = client.get("/api/flow", params={**Q, "prd": key}, headers=auth).json()
    assert [row["item"] for row in body["slowest"]] == [b.key]
    assert key in body["available_filters"]["prds"]


def test_an_item_opens_to_its_own_timeline(client, auth, db):
    a, b, c = _seed(db)
    r = client.get(f"/api/flow/items/{c.key}", params={"project_id": "core"}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["item"] == c.key
    assert [s["stage"] for s in body["stage_bar"]["stages"]] == [
        fs.READY, fs.BUILDING, fs.WAITING_FOR_REWORK, fs.WAITING_TO_MERGE]
    assert body["stage_bar"]["ready_to_merged_hours"] == 11.0
    assert body["ci"]["in_total"] is False and len(body["ci"]["runs"]) == 1
    missing = client.get("/api/flow/items/GRPH-999999", params={"project_id": "core"}, headers=auth)
    assert missing.status_code == 404


def _stranger(client):
    body = {"name": "Flow Stranger", "email": "flow-stranger@example.com", "handle": "flowstranger",
            "password": "c0rrect-horse-battery", "accept_license": True}
    assert client.post("/api/auth/register", json=body).status_code in (200, 201)
    tok = client.post("/api/auth/login", json={"email": body["email"],
                                               "password": body["password"]}).json()["access_token"]
    return {"Authorization": f"Bearer {tok}"}


def test_a_reader_without_access_gets_no_timings(client, db):
    a, b, c = _seed(db)
    who = _stranger(client)
    r = client.get("/api/flow", params=Q, headers=who)
    assert r.status_code == 404 and "hours" not in r.text
    r = client.get(f"/api/flow/items/{c.key}", params={"project_id": "core"}, headers=who)
    assert r.status_code == 404
    assert client.get("/api/flow", params=Q).status_code == 401


def test_percentile_is_nearest_rank():
    assert flow_svc.percentile([], 0.9) is None
    assert flow_svc.percentile([5.0], 0.9) == 5.0
    assert flow_svc.percentile([float(i) for i in range(1, 11)], 0.9) == 9.0
    assert flow_svc.percentile([float(i) for i in range(1, 12)], 0.9) == 10.0


def test_an_unreadable_pr_is_left_out_of_merge_wait_and_counted_on_the_page(client, auth, db):
    """GRPH-3035: a merge wait whose PR the box could not read is not hours of waiting."""
    from app.models import CiPullNote
    a, b, c = _seed(db)
    stuck = _merged(db, "flow api stuck", [(fs.BUILDING, _h(0), _h(1))])
    db.add(FlowStage(project_id="core", item_id=stuck.id, stage=fs.WAITING_TO_MERGE,
                     started_at=_h(1), ended_at=None))
    db.add(CiPullNote(key=fs.merge_note_key(stuck.id),
                      body="the box could not read the pull request on GitHub: GitHub answered 404"))
    db.commit()
    body = client.get("/api/flow", params=Q, headers=auth).json()
    w2m = next(s for s in body["stage_bar"]["stages"] if s["stage"] == fs.WAITING_TO_MERGE)
    assert w2m["hours"] == 2.0   # c's two hours only
    assert body["merge_wait_left_out"]["count"] == 1
    assert body["merge_wait_left_out"]["items"] == [stuck.key]
    assert body["merge_wait_left_out"]["reasons"][0]["reason"].endswith("GitHub answered 404")
    assert body["headline"]["items_merged"] == 3


def test_nothing_left_out_reads_none(client, auth, db):
    _seed(db)
    assert client.get("/api/flow", params=Q, headers=auth).json()["merge_wait_left_out"] is None
