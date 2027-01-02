"""Sync outbox: one row per changed entity, only for projects at `sync` (GRPH-1733)."""
from __future__ import annotations

import importlib.util
import pathlib
from datetime import datetime, timedelta, timezone

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

from app.db import SessionLocal
from app.models import Event, SyncOutbox, SyncProject
from app.services import events
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import project_sync_admin as project_admin
from app.services import project_sync_outbox as outbox
from app.services import waits

T0 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _mapping(db, level=outbox.SYNC_LEVEL_SYNC, project_id="core"):
    db.add(SyncProject(local_project_id=project_id, cloud_project_id="cloud", sync_level=level))
    db.commit()


def _record(db, **kw):
    kw.setdefault("actor_type", "user")
    kw.setdefault("surface", "rest")
    kw.setdefault("project_id", "core")
    kw.setdefault("target_type", "item")
    kw.setdefault("target_id", "GRPH-1")
    kw.setdefault("action", "update_item")
    return events.record(db, **kw)


def _rows(db, entity_id=None):
    db.expire_all()
    q = db.query(SyncOutbox)
    if entity_id is not None:
        q = q.filter(SyncOutbox.entity_id == entity_id)
    return q.all()


def test_alembic_head_is_the_proposal_migration():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend = pathlib.Path(__file__).parents[1]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    cfg.set_main_option("path_separator", "os")
    script = ScriptDirectory.from_config(cfg)
    # GRPH-3208: the head is DERIVED from the versions directory, so a new migration
    # does not edit this test. One head, the newest numbered file, every revision on
    # the one before it: two branches that both add the next number fail here.
    newest = max(p.name[:4] for p in (backend / "alembic" / "versions").glob("[0-9][0-9][0-9][0-9]_*.py"))
    assert script.get_heads() == [newest]
    for rev in script.walk_revisions():
        if rev.down_revision is not None:
            assert rev.down_revision == f"{int(rev.revision) - 1:04d}", rev.revision
    assert script.get_revision("0335").down_revision == "0334"  # GRPH-3186, scan_inventory
    assert script.get_revision("0334").down_revision == "0333"  # GRPH-2727, item reach acknowledgement
    assert script.get_revision("0333").down_revision == "0332"  # GRPH-3185, secrets_scan_state
    assert script.get_revision("0332").down_revision == "0331"  # GRPH-3182, publish_stack_health
    assert script.get_revision("0331").down_revision == "0330"  # GRPH-3159, scan sub-results
    assert script.get_revision("0329").down_revision == "0328"  # GRPH-3149, sync_state project
    assert script.get_revision("0326").down_revision == "0325"  # GRPH-3109, arbiter keys
    assert script.get_revision("0328").down_revision == "0327"  # GRPH-3111, ruling outcome
    assert script.get_revision("0325").down_revision == "0324"  # GRPH-3117, enrolments.launched
    assert script.get_revision("0324").down_revision == "0323"  # GRPH-3107, rulings
    assert script.get_revision("0323").down_revision == "0322"  # GRPH-3101, session host
    assert script.get_revision("0322").down_revision == "0321"  # GRPH-3052, project no-CI
    assert script.get_revision("0321").down_revision == "0320"  # GRPH-3087, review-seat keys
    assert script.get_revision("0320").down_revision == "0319"  # GRPH-3069, oauth clients
    assert script.get_revision("0319").down_revision == "0318"  # GRPH-3068, mcp_signin
    assert script.get_revision("0318").down_revision == "0317"  # GRPH-3007, stored citations
    assert script.get_revision("0317").down_revision == "0316"  # GRPH-2859, gitlab_service_accounts
    assert script.get_revision("0316").down_revision == "0315"  # GRPH-2981, attempt step timings
    assert script.get_revision("0315").down_revision == "0314"  # GRPH-3017, sync_state.object_hash
    assert script.get_revision("0314").down_revision == "0313"  # GRPH-2979, flow_ci_jobs
    assert script.get_revision("0313").down_revision == "0312"  # GRPH-2935, drain held sets
    assert script.get_revision("0312").down_revision == "0311"  # GRPH-2852, publish conflict
    assert script.get_revision("0311").down_revision == "0310"  # GRPH-2870, installation tokens
    assert script.get_revision("0310").down_revision == "0309"  # GRPH-2976, flow_stages
    assert script.get_revision("0309").down_revision == "0308"  # GRPH-2840, block pieces
    assert script.get_revision("0308").down_revision == "0307"  # GRPH-2864, origin_app_keys
    assert script.get_revision("0307").down_revision == "0306"  # GRPH-2914, prds.filed_from
    assert script.get_revision("0306").down_revision == "0305"  # GRPH-2846, installations catalog
    assert script.get_revision("0305").down_revision == "0304"  # GRPH-2845, installations
    assert script.get_revision("0304").down_revision == "0303"  # GRPH-2786, failure class
    assert script.get_revision("0302").down_revision == "0301"  # GRPH-2726, watcher opt-in org default
    assert script.get_revision("0301").down_revision == "0300"  # GRPH-2722, key adoption
    assert script.get_revision("0300").down_revision == "0299"  # GRPH-2720, key owners
    assert script.get_revision("0299").down_revision == "0298"  # GRPH-2719, sign-in sessions
    assert script.get_revision("0298").down_revision == "0297"  # GRPH-2715, attempt token source
    assert script.get_revision("0297").down_revision == "0296"  # GRPH-2632, drain installation tokens
    assert script.get_revision("0296").down_revision == "0295"  # GRPH-2656, archive posted bench scratch
    assert script.get_revision("0295").down_revision == "0294"  # GRPH-2689, project repositories
    assert script.get_revision("0294").down_revision == "0293"  # GRPH-2690, item repo
    assert script.get_revision("0293").down_revision == "0292"  # GRPH-2633, drain GitHub rate limits
    assert script.get_revision("0292").down_revision == "0291"  # GRPH-2631, the org's GitHub App
    assert script.get_revision("0291").down_revision == "0290"  # GRPH-2622, item backport
    assert script.get_revision("0290").down_revision == "0289"  # GRPH-2651, bench vendor terms
    assert script.get_revision("0289").down_revision == "0288"  # GRPH-2537, per-project spec ids
    assert script.get_revision("0288").down_revision == "0287"  # GRPH-2662, attempt served model
    assert script.get_revision("0287").down_revision == "0286"  # GRPH-2646, bench baseline provenance
    assert script.get_revision("0286").down_revision == "0285"  # GRPH-2627, drain cycles
    assert script.get_revision("0285").down_revision == "0284"  # GRPH-2598, drain host capabilities
    assert script.get_revision("0284").down_revision == "0283"  # GRPH-2624, box release channel
    assert script.get_revision("0283").down_revision == "0282"  # GRPH-2594, drain host scopes
    assert script.get_revision("0282").down_revision == "0281"  # GRPH-2612, drain reservation waits
    assert script.get_revision("0281").down_revision == "0280"  # GRPH-2596, displaced host seen
    assert script.get_revision("0280").down_revision == "0279"  # GRPH-2596, drain host proof
    assert script.get_revision("0279").down_revision == "0278"  # GRPH-2596, drain host id
    assert script.get_revision("0278").down_revision == "0277"  # GRPH-2580, item contract stamp
    assert script.get_revision("0277").down_revision == "0276"  # GRPH-2577, item filed_from
    assert script.get_revision("0276").down_revision == "0275"  # GRPH-2576, project link removal
    assert script.get_revision("0274").down_revision == "0273"  # GRPH-2532, not on console
    assert script.get_revision("0273").down_revision == "0272"  # GRPH-2531, spec held_hash
    assert script.get_revision("0272").down_revision == "0271"  # GRPH-2495, seat batch_of
    assert script.get_revision("0271").down_revision == "0270"  # GRPH-2447, attempt resume
    assert script.get_revision("0268").down_revision == "0267"  # GRPH-2400, drain scope spend cap
    assert script.get_revision("0269").down_revision == "0268"  # GRPH-2411, drain host leases
    assert script.get_revision("0267").down_revision == "0266"  # GRPH-2398, merger lease
    assert script.get_revision("0266").down_revision == "0265"  # GRPH-2406, watcher opt-in on approval
    assert script.get_revision("0265").down_revision == "0264"  # GRPH-2407, correction cites
    assert script.get_revision("0264").down_revision == "0263"  # GRPH-2394, drains
    assert script.get_revision("0263").down_revision == "0262"  # GRPH-2377, decompose_jobs
    assert script.get_revision("0262").down_revision == "0261"  # GRPH-2368, custom rule risk mark
    assert script.get_revision("0261").down_revision == "0260"  # GRPH-2369, bounce kind
    assert script.get_revision("0260").down_revision == "0259"  # GRPH-2342, project established_at
    assert script.get_revision("0259").down_revision == "0258"  # GRPH-2304, savings contribution
    assert script.get_revision("0257").down_revision == "0256"  # GRPH-2291, PRD watcher merge choice
    assert script.get_revision("0256").down_revision == "0255"  # GRPH-2287, PRD watcher opt-in
    assert script.get_revision("0255").down_revision == "0254"  # GRPH-2279, harness model inventory
    assert script.get_revision("0254").down_revision == "0253"  # GRPH-1764, publish rule pull
    assert script.get_revision("0253").down_revision == "0252"  # GRPH-1765, publish last result
    assert script.get_revision("0252").down_revision == "0251"  # GRPH-2256, suite task quick
    assert script.get_revision("0250").down_revision == "0249"  # GRPH-2214, runs
    assert script.get_revision("0249").down_revision == "0248"  # GRPH-2184, grill round
    assert script.get_revision("0248").down_revision == "0247"  # GRPH-2171, app topology coverage
    assert script.get_revision("0246").down_revision == "0245"  # GRPH-2107, license acceptance
    assert script.get_revision("0245").down_revision == "0244"  # GRPH-2089, bench requests
    assert script.get_revision("0243").down_revision == "0242"  # GRPH-2084, machine bridge token
    assert script.get_revision("0241").down_revision == "0240"  # GRPH-2016, tier basis
    assert script.get_revision("0240").down_revision == "0239"  # GRPH-2022, decider answers
    assert script.get_revision("0237").down_revision == "0236"  # GRPH-1990, PRD link suggestions
    assert script.get_revision("0235").down_revision == "0234"  # GRPH-1978, console choice
    assert script.get_revision("0234").down_revision == "0233"  # GRPH-1973, key PRD limit
    assert script.get_revision("0233").down_revision == "0232"  # GRPH-1961, blocker status
    assert script.get_revision("0232").down_revision == "0231"  # GRPH-1955, project archive
    assert script.get_revision("0231").down_revision == "0230"  # GRPH-1951, import runs
    assert script.get_revision("0230").down_revision == "0229"  # GRPH-1913, drain alerts
    assert script.get_revision("0229").down_revision == "0228"  # GRPH-1857, bench suites
    assert script.get_revision("0227").down_revision == "0226"  # GRPH-1822, CI pull notes
    assert script.get_revision("0226").down_revision == "0225"  # GRPH-1845, producer marker on code nodes
    assert script.get_revision("0225").down_revision == "0224"  # GRPH-1808, org dismissal of a rule proposal
    assert script.get_revision("0224").down_revision == "0223"  # GRPH-1762, publish credential
    assert script.get_revision("0223").down_revision == "0222"  # GRPH-1798, default fix line
    assert script.get_revision("0222").down_revision == "0221"  # GRPH-1787, org-scoped handles
    assert script.get_revision("0221").down_revision == "0220"  # GRPH-1746, project tile fill
    assert script.get_revision("0220").down_revision == "0219"  # GRPH-1777, rule observations
    assert script.get_revision("0219").down_revision == "0218"  # GRPH-1780, rule guidance
    assert script.get_revision("0218").down_revision == "0217"  # GRPH-1775, rule proposals
    assert script.get_revision("0217").down_revision == "0216"  # GRPH-1774, custom rules
    assert script.get_revision("0216").down_revision == "0215"  # GRPH-1738, sync pending purge
    assert script.get_revision("0215").down_revision == "0214"  # GRPH-1761, publish destination
    assert script.get_revision("0214").down_revision == "0213"  # GRPH-1692, external design artifact
    assert script.get_revision("0213").down_revision == "0212"  # GRPH-1768, manifest bigint
    assert script.get_revision("0212").down_revision == "0211"
    assert script.get_revision("0211").down_revision == "0210"


def test_existing_sync_project_rows_read_digests_and_comments():
    """A row written before 0211 keeps today's behaviour: digests, comments, no enabler."""
    path = pathlib.Path(__file__).parents[1] / "alembic" / "versions" / "0211_sync_outbox.py"
    spec = importlib.util.spec_from_file_location("mig_0211", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE sync_project ("
            "local_project_id VARCHAR PRIMARY KEY, cloud_project_id VARCHAR)"))
        conn.execute(text(
            "INSERT INTO sync_project (local_project_id, cloud_project_id) "
            "VALUES ('core', 'cloud-1')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.upgrade()
        row = conn.execute(text(
            "SELECT sync_level, cloud_permission, enabled_by, enabled_at "
            "FROM sync_project WHERE local_project_id = 'core'")).one()
        tables = {r[0] for r in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'table'")).all()}
    assert row[0] == "digests"
    assert row[1] == "comments"
    assert row[2] is None and row[3] is None
    assert {"sync_outbox", "sync_manifest"} <= tables

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mig.downgrade()
        tables = {r[0] for r in conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type = 'table'")).all()}
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(sync_project)")).all()}
    assert "sync_outbox" not in tables and "sync_manifest" not in tables
    assert "sync_level" not in cols and "cloud_permission" not in cols


def test_a_project_at_digests_or_with_no_row_writes_no_outbox_rows(db):
    _record(db, meta={"status": "in_progress"})
    assert _rows(db) == []

    _mapping(db, outbox.SYNC_LEVEL_DIGESTS)
    _record(db, meta={"status": "in_progress"})
    _record(db, action="create_prd", target_type="prd", target_id="GRPH-P1")
    assert _rows(db) == []


def test_five_hundred_status_changes_collapse_to_one_row_version_500(db):
    """Inserting a new row per change, instead of upserting, fails this count."""
    _mapping(db)
    _record(db, meta={"status": "in_progress"})
    first = _rows(db, "GRPH-1")[0].first_dirty_at
    for n in range(499):
        _record(db, meta={"status": "in_progress" if n % 2 == 0 else "next"})
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0].entity_type == "item"
    assert rows[0].entity_id == "GRPH-1"
    assert rows[0].version == 500
    assert rows[0].first_dirty_at == first
    assert rows[0].dirty_at >= first
    assert rows[0].change_class == outbox.CHANGE_STATUS
    assert rows[0].attempts == 0
    assert outbox.backlog_bytes(db) < outbox.CAP_BYTES
    assert outbox.backlog_bytes(db) == outbox._row_bytes(rows[0])


def test_a_later_lesser_change_does_not_hide_a_status_change(db):
    _mapping(db)
    _record(db, action="create_item", target_id="GRPH-2")
    _record(db, action="update_item", target_id="GRPH-2", meta={"evidence": [{"kind": "note"}]})
    row = _rows(db, "GRPH-2")[0]
    assert row.version == 2
    assert row.change_class == outbox.CHANGE_NEW

    _record(db, action="update_item", target_id="GRPH-2", meta={"status": "blocked"})
    row = _rows(db, "GRPH-2")[0]
    assert row.version == 3
    assert row.change_class == outbox.CHANGE_STATUS


def test_a_refusal_and_a_heartbeat_write_nothing(db):
    _mapping(db)
    _record(db, action="refusal", meta={"status": 403})
    _record(db, action="heartbeat")
    assert _rows(db) == []


def test_a_request_comment_is_its_own_new_entity(db):
    _mapping(db)
    _record(db, action="request_comment", target_type="request", target_id="GRPH-R1",
            meta={"comment_id": "rcom_1"})
    rows = _rows(db)
    assert len(rows) == 1
    assert (rows[0].entity_type, rows[0].entity_id, rows[0].change_class) == (
        "comment", "rcom_1", outbox.CHANGE_NEW)


def test_a_decision_wait_answer_dirties_the_item_as_a_status_change(db):
    _mapping(db)
    original = items_svc.create_item(db, project_id="core", title="feature", status="in_progress")
    wait = items_svc.create_item(
        db, project_id="core", title="which store?", status="blocked",
        question="Which store?", options=["redis", "postgres"])
    links_svc.create_link(db, a=original.id, b=wait.id, type_="dependency", project_id="core")
    # GRPH-3444: a dependency link queues both ends, for the triage pass to walk from.
    assert {r.entity_id for r in _rows(db)} == {original.key, wait.key}
    db.query(SyncOutbox).delete()
    db.commit()
    items_svc.update_item(db, original.id, status="blocked")
    assert _rows(db) == []  # those writes are not audit events

    waits.answer_wait(db, wait.id, choice="redis")
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0].entity_id == wait.key
    assert rows[0].change_class == outbox.CHANGE_STATUS
    assert rows[0].version == 1
    assert db.query(Event).filter(Event.action == "blocker.answer").count() == 1


def test_due_honours_debounce_max_delay_and_priority(db):
    _mapping(db)
    outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-1",
        change_class=outbox.CHANGE_STATUS, now=T0)
    db.commit()
    assert outbox.due(db, T0 + timedelta(seconds=4)) == []
    assert [r.entity_id for r in outbox.due(db, T0 + timedelta(seconds=5))] == ["GRPH-1"]

    # Still being edited at t=59s. Debounce has not elapsed; the 60s max delay has.
    outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-1",
        change_class=outbox.CHANGE_STATUS, now=T0 + timedelta(seconds=59))
    db.commit()
    assert outbox.due(db, T0 + timedelta(seconds=59)) == []
    assert [r.entity_id for r in outbox.due(db, T0 + timedelta(seconds=60))] == ["GRPH-1"]

    specs = [
        ("item", "GRPH-E", outbox.CHANGE_EDIT, T0),
        ("item", "GRPH-S", outbox.CHANGE_STATUS, T0),
        ("item", "GRPH-H", outbox.CHANGE_HISTORY, T0),
        ("prd", "GRPH-P9", outbox.CHANGE_NEW, T0),
        # Same class as GRPH-E, waiting longer, so it sorts ahead of that edit.
        ("item", "GRPH-E2", outbox.CHANGE_EDIT, T0 - timedelta(seconds=10)),
    ]
    for entity_type, entity_id, change_class, when in specs:
        outbox.capture(
            db, project_id="core", entity_type=entity_type, entity_id=entity_id,
            change_class=change_class, now=when)
    parked = outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-PARKED",
        change_class=outbox.CHANGE_STATUS, now=T0 - timedelta(minutes=5))
    parked.parked_reason = "422 contract"
    db.commit()

    assert [r.entity_id for r in outbox.due(db, T0 + timedelta(seconds=60))] == [
        "GRPH-1", "GRPH-S", "GRPH-P9", "GRPH-E2", "GRPH-E", "GRPH-H"]


def test_a_queued_spec_stays_out_of_the_replica_flush(db):
    """A spec row shares the outbox table and is not a replica entity. `due` is what the
    entity flush drains, and that flush raises on a type it does not know. `publish_specs`
    drains the spec row itself."""
    _mapping(db)
    outbox.queue_spec(db, project_id="core", doc_id="OX-P3", base_hash="abc", now=T0)
    outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-1",
        change_class=outbox.CHANGE_EDIT, now=T0)
    db.commit()
    assert outbox.queued_spec(db, "core", "OX-P3") is not None
    assert [r.entity_type for r in outbox.due(db, T0 + timedelta(seconds=60))] == ["item"]


def test_capture_does_not_clear_a_parked_reason(db):
    _mapping(db)
    row = outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-1",
        change_class=outbox.CHANGE_STATUS, now=T0)
    row.parked_reason = "429"
    row.parked_contract = "1"
    db.commit()
    again = outbox.capture(
        db, project_id="core", entity_type="item", entity_id="GRPH-1",
        change_class=outbox.CHANGE_EDIT, now=T0 + timedelta(seconds=10))
    db.commit()
    assert again.version == 2
    assert again.parked_reason == "429"
    assert again.parked_contract == "1"
    assert again.change_class == outbox.CHANGE_STATUS
    assert outbox.due(db, T0 + timedelta(hours=1)) == []


def test_an_empty_outbox_measures_zero_bytes(db):
    assert outbox.backlog_bytes(db) == 0


def test_the_module_does_no_network_io():
    source = pathlib.Path(outbox.__file__).read_text()
    for banned in ("httpx", "requests", "urllib", "socket"):
        assert banned not in source


def _capture(db, project_id="core", entity_id="GRPH-1"):
    row = outbox.capture(
        db, project_id=project_id, entity_type="item", entity_id=entity_id,
        change_class=outbox.CHANGE_STATUS, now=T0)
    assert row is not None
    db.commit()
    return row


def test_backlog_full_is_null_when_nobody_measured():
    """A missing measurement is not under the cap. Hard-coding false fails this."""
    assert outbox.backlog_full(None) is None
    assert outbox.backlog_full(0) is False
    assert outbox.backlog_full(outbox.CAP_BYTES - 1) is False
    assert outbox.backlog_full(outbox.CAP_BYTES) is True


def test_an_empty_measured_outbox_is_not_full_and_an_unscanned_id_is_unknown(db):
    view = project_admin.project_view(db, "core")
    assert view["backlog_bytes"] == 0
    assert view["backlog_full"] is False
    # An empty id does not scan. Reporting false here would say the table was checked.
    skipped = project_admin.project_view(db, "")
    assert skipped["backlog_full"] is None


def test_status_reports_backlog_full_when_the_table_reaches_the_cap(db, monkeypatch):
    """One project's own rows can sit under the cap while the table is over it.

    Hard-coding ``backlog_full`` to false in the status read fails the over-cap
    assertion. Comparing only this project's bytes fails it too.
    """
    _mapping(db, project_id="core")
    _mapping(db, project_id="web")
    _capture(db, "core", "GRPH-1")
    _capture(db, "web", "GRPH-9")
    core_bytes = outbox.project_queue(db, "core")["backlog_bytes"]
    table = outbox.backlog_bytes(db)
    assert table > core_bytes

    # Core alone is under the cap. The other project's row puts the table over it.
    monkeypatch.setattr(outbox, "CAP_BYTES", core_bytes + 1)
    assert table >= outbox.CAP_BYTES
    over = project_admin.project_view(db, "core")
    assert over["backlog_bytes"] == core_bytes
    assert over["backlog_bytes"] < outbox.CAP_BYTES
    assert over["backlog_full"] is True

    monkeypatch.setattr(outbox, "CAP_BYTES", table)
    assert project_admin.project_view(db, "web")["backlog_full"] is True

    monkeypatch.setattr(outbox, "CAP_BYTES", table + 1)
    assert project_admin.project_view(db, "core")["backlog_full"] is False
    assert project_admin.project_view(db, "web")["backlog_full"] is False


def test_projects_response_carries_backlog_full(client, auth, db, monkeypatch):
    """The route that already returns ``backlog_bytes`` also returns the flag.

    A mapping this read did not measure stays null, not false.
    """
    monkeypatch.setattr(
        "app.services.code_sync.console_projects",
        lambda _db: {"status": "ok", "projects": []},
    )
    _mapping(db)
    _capture(db, "core", "GRPH-1")
    table = outbox.backlog_bytes(db)
    monkeypatch.setattr(outbox, "CAP_BYTES", table)

    body = client.get("/api/sync/projects", headers=auth).json()
    row = next(r for r in body["local"] if r["project_id"] == "core")
    assert row["backlog_full"] is True
    mapped = next(r for r in body["mapping"] if r["local_project_id"] == "core")
    assert mapped["backlog_full"] is True

    monkeypatch.setattr(outbox, "CAP_BYTES", table + 1)
    body = client.get("/api/sync/projects", headers=auth).json()
    row = next(r for r in body["local"] if r["project_id"] == "core")
    assert row["backlog_full"] is False

    from app.routers.sync import _mapping_view
    unread = _mapping_view(db, local=[])
    assert unread and unread[0]["backlog_full"] is None
