"""Auditor export: one row per merged change, in JSON and CSV (GRPH-P97 §4, GRPH-3125)."""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.models import Agent, ApiKey, CodeScan, FlowStage, Item, User
from app.services import audit_export as ax
from app.services import flow_stages
from app.services import items as items_svc
from app.services import keys as keys_svc

PROJ = "core"
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
PR = "https://github.com/acme/app/pull/{n}"


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _user(db, uid):
    db.add(User(id=uid, name=uid.title(), handle=uid, email=f"{uid}@x.test", password_hash="x"))
    db.commit()
    return uid


def _agent(db, uid, kid):
    db.add(ApiKey(id=kid, user_id=uid, name=kid, prefix=kid, hashed_key=f"h-{kid}"))
    db.commit()
    stored_id, number = keys_svc.mint(db, PROJ, "agent")
    db.add(Agent(id=stored_id, number=number, project_id=PROJ, api_key_id=kid))
    db.commit()
    return stored_id


def _merged(db, n, *, built_by=None, reviewed_by=None, merged_at=None, receipt=True,
            run_ref="https://ci.example/runs/1", commit=None):
    """A done item with a sign-off and CI attestation, merged at `merged_at` per GitHub."""
    commit = commit or f"{n:02d}" + "ab" * 19
    item = items_svc.create_item(db, project_id=PROJ, title=f"change {n}")
    item.built_by, item.reviewed_by = built_by, reviewed_by
    url = PR.format(n=n)
    rows = [
        {"kind": "attestation", "adapter": "ci.github", "commit": commit, "run_ref": run_ref,
         "predicates": [{"name": "suite_green", "passed": True}]},
        {"kind": "attestation", "adapter": items_svc.SIGN_OFF_ADAPTER, "commit": commit,
         "predicates": [{"name": "independent_review", "passed": True},
                        {"name": "reviewer_diversity", "passed": True,
                         "detail": "reviewer vendor anthropic; builder vendor openai"}]},
    ]
    if receipt:
        rows.append({"kind": "url", "url": url, "commit": commit,
                     "detail": f"merged by gbfleet: squash of #{n} landed as {commit[:12]}"})
    if merged_at is not None:
        rows.append({"kind": "note", "url": url,
                     "detail": flow_stages.forge_note(str(n), flow_stages.FORGE_MERGED,
                                                      merged_at)})
    item.github_url = url
    item.evidence = items_svc.append_evidence(item.evidence, rows)
    item.status = "done"
    db.commit()
    db.execute(delete(FlowStage).where(FlowStage.item_id == item.id))
    db.commit()
    db.refresh(item)
    return item


def _scan(db, sha, *, at=T0):
    db.add(CodeScan(id=f"cs_{sha[:8]}", project_id=PROJ, category="security",
                    scanner_id="bandit", path="backend/", scanned_sha=sha, scanned_at=at,
                    result="complete"))
    db.commit()


def _csv_rows(text):
    return list(csv.DictReader(line for line in io.StringIO(text) if not line.startswith("#")))


def test_a_merged_change_carries_item_pr_commit_people_independence_attestations_and_scans(db):
    alex, dana = _user(db, "alexa"), _user(db, "danab")
    builder, reviewer = _agent(db, alex, "kb"), _agent(db, dana, "kr")
    item = _merged(db, 1, built_by=builder, reviewed_by=reviewer, merged_at=T0 + timedelta(hours=2))
    commit = ax.merge_commit(item)
    _scan(db, commit)

    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert out["notice"] == ax.NOTICE
    (row,) = out["changes"]
    assert row["item"] == item.key
    assert row["pr"] == PR.format(n=1)
    assert row["merge_commit"] == commit
    assert row["merged_at"] == "2026-12-01T02:00:00Z"
    assert row["merged_at_source"] == ax.SOURCE_GITHUB
    assert row["builder"] == {"agent": builder, "user": {"user_id": alex, "name": "Alexa"}}
    assert row["reviewer"]["user"]["user_id"] == dana
    assert row["agent_independence"]["passed"] is True
    assert row["person_independence"]["result"] == "second_person"
    assert row["reviewer_diversity"]["passed"] is True
    assert {a["adapter"] for a in row["attestations"]} == {"ci.github",
                                                         items_svc.SIGN_OFF_ADAPTER}
    (scan,) = row["security_scans"]
    assert scan["scanner"] == "bandit" and scan["scanned_sha"] == commit


def test_merge_commit_reads_the_github_note_and_the_receipt_wins(db):
    item = _merged(db, 5, merged_at=T0, receipt=False)
    assert ax.merge_commit(item) == ""  # no known commit still reads as unknown
    url = PR.format(n=5)
    note = flow_stages.forge_note("5", flow_stages.FORGE_MERGED, T0, "ee" * 20)
    item.evidence = items_svc.append_evidence(
        [e for e in item.evidence if e.get("kind") != "note"],
        [{"kind": "note", "url": url, "detail": note}])
    assert ax.merge_commit(item) == "ee" * 20
    item.evidence = items_svc.append_evidence(item.evidence, [
        {"kind": "url", "url": url, "commit": "dd" * 20,
         "detail": "merged by gbfleet: squash of #5 landed as dddddddddddd"}])
    assert ax.merge_commit(item) == "dd" * 20


def test_every_rows_commit_and_run_references_resolve(db):
    """Every row's commit and run references resolve: each is one the item's stored record
    holds, and a reference the box never recorded is `data_missing`, never a blank."""
    b = _agent(db, _user(db, "bob"), "kbob")
    _merged(db, 1, built_by=b, merged_at=T0 + timedelta(hours=1))
    _merged(db, 2, built_by=b, merged_at=T0 + timedelta(hours=2), run_ref="")
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert len(out["changes"]) == 2
    by_key = {i.key: i for i in db.scalars(select(Item)).all()}
    for row in out["changes"]:
        item = by_key[row["item"]]
        refs = {str(e.get("commit")) for e in item.evidence if isinstance(e, dict)}
        runs = {str(e.get("run_ref")) for e in item.evidence if isinstance(e, dict)}
        assert row["merge_commit"] in refs
        for a in row["attestations"]:
            assert a["commit"] and a["commit"] in refs
            if isinstance(a["run_ref"], dict):
                assert a["run_ref"][ax.DATA_MISSING] is True and a["run_ref"]["reason"]
            else:
                assert a["run_ref"] in runs
        for s in row["security_scans"] if isinstance(row["security_scans"], list) else []:
            assert s["scanned_sha"] == row["merge_commit"]
    second = out["changes"][1]
    ci = next(a for a in second["attestations"] if a["adapter"] == "ci.github")
    assert ci["run_ref"] == ax.missing("the attestation recorded no run reference")


def test_no_scan_at_the_merged_head_is_data_missing_not_clean(db):
    item = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    _scan(db, "ff" * 20)  # a scan at another commit says nothing about this one
    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"]
    assert row["security_scans"] == ax.missing(
        f"no security scan was recorded at {ax.merge_commit(item)[:12]}")
    assert row["builder"]["agent"] == ax.missing("no builder recorded")


def test_an_item_merged_with_no_recorded_merge_time_is_listed_separately_not_dropped(db):
    """An item merged with no recorded merge time is listed as `merge_time_unknown` in a
    separate section of the export, not dropped."""
    timed = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    untimed = _merged(db, 2)  # merge receipt, but no forge note and no flow stage
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert [r["item"] for r in out["changes"]] == [timed.key]
    assert [r["item"] for r in out[ax.MERGE_TIME_UNKNOWN]] == [untimed.key]
    assert out[ax.MERGE_TIME_UNKNOWN][0]["merged_at"][ax.DATA_MISSING] is True
    # A range that holds no timed merge still lists it.
    later = ax.build(db, PROJ, T0 + timedelta(days=30), T0 + timedelta(days=31))
    assert later["changes"] == []
    assert [r["item"] for r in later[ax.MERGE_TIME_UNKNOWN]] == [untimed.key]
    rows = _csv_rows(ax.to_csv(out))
    assert [(r["section"], r["item"]) for r in rows] == [
        ("merged", timed.key), (ax.MERGE_TIME_UNKNOWN, untimed.key)]


def test_the_merge_wait_stage_end_places_a_drain_merge(db):
    item = _merged(db, 1)
    db.add(FlowStage(project_id=PROJ, item_id=item.id, stage=flow_stages.WAITING_TO_MERGE,
                     started_at=T0, ended_at=T0 + timedelta(hours=5)))
    db.commit()
    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"]
    assert row["merged_at"] == "2026-12-01T05:00:00Z"
    assert row["merged_at_source"] == ax.SOURCE_FLOW_STAGE


def test_only_merges_inside_the_range_and_unmerged_items_are_left_out(db):
    inside = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    _merged(db, 2, merged_at=T0 - timedelta(hours=1))
    _merged(db, 3, merged_at=T0 + timedelta(days=1))  # end is exclusive
    open_pr = items_svc.create_item(db, project_id=PROJ, title="done, PR still open")
    open_pr.github_url = PR.format(n=4)
    open_pr.status = "done"
    db.commit()
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert [r["item"] for r in out["changes"]] == [inside.key]
    assert out[ax.MERGE_TIME_UNKNOWN] == []


def test_csv_and_json_for_the_same_range_carry_the_same_changes(db):
    """CSV and JSON for the same range carry the same changes."""
    b = _agent(db, _user(db, "carol"), "kc")
    for n in range(1, 4):
        _merged(db, n, built_by=b, reviewed_by=b, merged_at=T0 + timedelta(hours=n))
    _merged(db, 9)
    export = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    rows = _csv_rows(ax.to_csv(export))
    assert [r["item"] for r in rows] == (
        [c["item"] for c in export["changes"]]
        + [c["item"] for c in export[ax.MERGE_TIME_UNKNOWN]])
    for r, c in zip(rows, export["changes"]):
        assert r["merge_commit"] == c["merge_commit"]
        assert r["pr"] == c["pr"]
        assert r["person_independence"] == c["person_independence"]["result"]
        assert r["agent_independence"] == "failed"  # self-reviewed
    assert rows[-1]["merged_at"].startswith(ax.DATA_MISSING)


def test_the_endpoint_serves_json_and_csv_and_refuses_a_bad_range(client, auth, db):
    item = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    q = "start=2026-12-01T00:00:00Z&end=2026-12-02T00:00:00Z"
    r = client.get(f"/api/projects/{PROJ}/audit-export?{q}", headers=auth)
    assert r.status_code == 200, r.text
    assert [c["item"] for c in r.json()["changes"]] == [item.key]
    r = client.get(f"/api/projects/{PROJ}/audit-export?{q}&format=csv", headers=auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert [row["item"] for row in _csv_rows(r.text)] == [item.key]
    bad = client.get(f"/api/projects/{PROJ}/audit-export?start=2026-12-02&end=2026-12-01",
                     headers=auth)
    assert bad.status_code == 422
    assert client.get(f"/api/projects/{PROJ}/audit-export?{q}").status_code == 401


def test_three_merges_one_self_reviewed_all_exported_and_the_self_reviewed_one_marked(db):
    """The export for a range includes every change merged in it; the self-reviewed one is
    marked (GRPH-3127)."""
    a, b = _agent(db, _user(db, "erin"), "ke"), _agent(db, _user(db, "finn"), "kf")
    one = _merged(db, 1, built_by=a, reviewed_by=b, merged_at=T0 + timedelta(hours=1))
    two = _merged(db, 2, built_by=a, reviewed_by=a, merged_at=T0 + timedelta(hours=2))
    three = _merged(db, 3, built_by=b, reviewed_by=a, merged_at=T0 + timedelta(hours=3))
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert [r["item"] for r in out["changes"]] == [one.key, two.key, three.key]
    assert [r["self_reviewed"] for r in out["changes"]] == [False, True, False]
    rows = _csv_rows(ax.to_csv(out))
    assert [r["self_reviewed"] for r in rows] == ["false", "true", "false"]
    unreviewed = _merged(db, 4, built_by=a, merged_at=T0 + timedelta(hours=4))
    row = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"][-1]
    assert row["item"] == unreviewed.key
    assert row["self_reviewed"][ax.DATA_MISSING] is True


def test_a_scan_recorded_after_its_change_merged_is_exported_with_after_merge(db):
    merged_at = T0 + timedelta(hours=2)
    item = _merged(db, 1, merged_at=merged_at)
    commit = ax.merge_commit(item)
    _scan(db, commit, at=T0 + timedelta(hours=1))
    db.add(CodeScan(id="cs_late", project_id=PROJ, category="security", scanner_id="semgrep",
                    path="backend/", scanned_sha=commit, scanned_at=T0 + timedelta(days=3),
                    result="complete"))
    db.commit()
    # The range holds the merge, not the late scan: the scan is still exported, with its
    # own time outside the range.
    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"]
    by_scanner = {s["scanner"]: s for s in row["security_scans"]}
    assert by_scanner["bandit"]["after_merge"] is False
    assert by_scanner["semgrep"]["after_merge"] is True
    assert by_scanner["semgrep"]["recorded_at"] == "2026-12-04T00:00:00Z"


def test_each_attestation_carries_its_recorded_time_or_says_it_has_none(db):
    """A receipt stored before GRPH-3142 carries no time, so it says its recorded time is
    `data_missing` and is never read as "before the merge". One stored since carries the
    server's time (tests/test_attestation_recorded_at.py)."""
    item = _merged(db, 1, merged_at=T0 + timedelta(hours=2))
    item.evidence = [{k: v for k, v in e.items() if k != "recorded_at"} for e in item.evidence]
    db.commit()
    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"]
    assert row["attestations"]
    for a in row["attestations"]:
        assert a["recorded_at"] == ax.missing("the attestation carries no recorded time")
        assert a["after_merge"] == ax.missing("the box recorded no time for this evidence")
    assert item.key == row["item"]


def test_a_stamped_receipt_is_ordered_against_the_merge():
    merged = T0 + timedelta(hours=2)
    assert ax.recorded_at({"recorded_at": "2026-12-06T00:00:00Z"}) == T0 + timedelta(days=5)
    assert ax.recorded_at({"at": (T0 + timedelta(hours=1)).isoformat()}) == T0 + timedelta(hours=1)
    assert ax.recorded_at({"at": "not a time"}) is None
    assert ax.after_merge(T0 + timedelta(days=5), merged) is True
    assert ax.after_merge(T0 + timedelta(hours=1), merged) is False
    assert ax.after_merge(merged, merged) is False
    assert ax.after_merge(None, merged)[ax.DATA_MISSING] is True
    assert ax.after_merge(T0, None)[ax.DATA_MISSING] is True


def test_evidence_of_an_untimed_merge_cannot_be_ordered_against_it(db):
    item = _merged(db, 1)
    _scan(db, ax.merge_commit(item))
    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))[ax.MERGE_TIME_UNKNOWN]
    (scan,) = row["security_scans"]
    assert scan["after_merge"] == ax.missing("the box recorded no merge time for this change")


def test_the_export_states_it_is_evidence_and_carries_no_verdict_total_or_percentage(db):
    _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    assert "not an attestation of compliance" in out["notice"]
    assert set(out) == {"project_id", "range", "notice", "changes", ax.MERGE_TIME_UNKNOWN}
    text = ax.to_csv(out)
    assert text.splitlines()[0] == f"# {ax.NOTICE}"
    for word in ("verdict\"", "total\"", "percent", "compliant\"", "score"):
        assert word not in str(out).replace("verdict, total or percentage", "")


# ---- evidence that is gone (GRPH-3129) ----------------------------------------------------

def _purge_attestations(db, item):
    """What a future retention policy would do: the item keeps its merge record, loses its
    attestations."""
    item.evidence = [e for e in item.evidence if e.get("kind") != "attestation"]
    db.commit()


def test_evidence_removed_from_a_change_marks_it_data_missing_and_the_row_stays(db):
    item = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    _purge_attestations(db, item)

    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    (row,) = out["changes"]
    assert row["item"] == item.key
    assert row["attestations"][ax.DATA_MISSING] is True
    assert "no attestation" in row["attestations"]["reason"]
    assert row["reviewer_diversity"][ax.DATA_MISSING] is True
    (line,) = _csv_rows(ax.to_csv(out))
    assert line["item"] == item.key
    assert line["attestations"].startswith(f"{ax.DATA_MISSING}: no attestation")


def test_a_scan_purged_for_another_period_does_not_touch_a_change_in_range(db):
    kept = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    gone = _merged(db, 2, merged_at=T0 - timedelta(days=30))
    _scan(db, ax.merge_commit(kept))
    _scan(db, ax.merge_commit(gone), at=T0 - timedelta(days=30))
    db.execute(delete(CodeScan).where(CodeScan.scanned_sha == ax.merge_commit(gone)))
    db.commit()

    (row,) = ax.build(db, PROJ, T0, T0 + timedelta(days=1))["changes"]
    assert row["item"] == kept.key
    (scan,) = row["security_scans"]
    assert scan["scanned_sha"] == ax.merge_commit(kept)
    (old,) = ax.build(db, PROJ, T0 - timedelta(days=31), T0)["changes"]
    assert old["item"] == gone.key
    assert old["security_scans"][ax.DATA_MISSING] is True


def test_an_unreadable_record_marks_its_field_and_never_fails_the_export(db, monkeypatch):
    bad = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    good = _merged(db, 2, merged_at=T0 + timedelta(hours=2))
    real = ax._attestations

    def broken(item, merged_at):
        if item.id == bad.id:
            raise KeyError("predicates")
        return real(item, merged_at)

    monkeypatch.setattr(ax, "_attestations", broken)
    out = ax.build(db, PROJ, T0, T0 + timedelta(days=1))
    first, second = out["changes"]
    assert first["item"] == bad.key
    assert first["attestations"] == ax.missing(
        "the attestation record could not be read (KeyError)")
    assert second["item"] == good.key and isinstance(second["attestations"], list)
    assert [r["item"] for r in _csv_rows(ax.to_csv(out))] == [bad.key, good.key]


# ---- who may download it, and what it shows of people (GRPH-3131) ------------------------

Q = "start=2026-12-01T00:00:00Z&end=2026-12-02T00:00:00Z"


def _seat(client, db, uid, role):
    """A user with a seat of `role` on PROJ, logged in."""
    from app.models import Membership
    from app.security.passwords import hash_password

    db.add(User(id=uid, name=uid.title(), handle=uid, email=f"{uid}@example.com",
                password_hash=hash_password("graphban")))
    db.add(Membership(user_id=uid, project_id=PROJ, role=role, access="write"))
    db.commit()
    r = client.post("/api/auth/login", json={"email": f"{uid}@example.com", "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_a_member_who_is_not_owner_or_admin_is_refused_by_the_route(client, db):
    _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    member = _seat(client, db, "membera", "member")
    for fmt in ("json", "csv"):
        r = client.get(f"/api/projects/{PROJ}/audit-export?{Q}&format={fmt}", headers=member)
        assert r.status_code == 403, r.text
        assert "owner or an admin" in r.text
        assert "change 1" not in r.text


def test_an_admin_may_download_it(client, db):
    item = _merged(db, 1, merged_at=T0 + timedelta(hours=1))
    admin = _seat(client, db, "admina", "admin")
    r = client.get(f"/api/projects/{PROJ}/audit-export?{Q}", headers=admin)
    assert r.status_code == 200, r.text
    assert [c["item"] for c in r.json()["changes"]] == [item.key]


def test_no_email_address_appears_in_either_file(client, auth, db):
    alex, dana = _user(db, "alexa"), _user(db, "danab")
    # A name that IS an email address falls back to the handle.
    db.get(User, dana).name = "danab@x.test"
    db.commit()
    builder, reviewer = _agent(db, alex, "kb"), _agent(db, dana, "kr")
    item = _merged(db, 1, built_by=builder, reviewed_by=reviewer,
                   merged_at=T0 + timedelta(hours=1))
    item.title = "fix login for alexa@x.test"
    db.commit()
    _merged(db, 2, built_by=builder, reviewed_by=reviewer)  # merge time unknown section

    js = client.get(f"/api/projects/{PROJ}/audit-export?{Q}", headers=auth)
    csv_ = client.get(f"/api/projects/{PROJ}/audit-export?{Q}&format=csv", headers=auth)
    assert js.status_code == csv_.status_code == 200
    for text in (js.text, csv_.text):
        assert "@x.test" not in text
        assert "@" not in text.replace("[email withheld]", "")
    row = js.json()["changes"][0]
    assert row["builder"]["user"]["name"] == "Alexa"
    assert row["reviewer"]["user"]["name"] == "danab"
    assert row["title"] == "fix login for [email withheld]"
    assert js.json()[ax.MERGE_TIME_UNKNOWN][0]["reviewer"]["user"]["name"] == "danab"
    rows = _csv_rows(csv_.text)
    assert rows[0]["builder_user"] == "Alexa" and rows[0]["reviewer_user"] == "danab"
