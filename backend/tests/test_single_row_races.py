"""GRPH-3233, GRPH-3235: two first reads of a row that does not exist yet both succeed and
leave one row.

Each test plays the losing side: the row is missing when the caller looks, and another
session has committed it by the time the caller inserts. That order is forced, not hoped for,
so it runs the same on both engines. The last test has real threads and is Postgres only.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal, engine
from app.models import (
    AutoUpdateConfig, BoxRuleSync, CapabilitySnapshot, CodeSyncState, DeploymentConfig,
    LogExportConfig, Organization, OrgRuleSuggestionDismissal, OrgRuleVersion, PlatformConfig,
    PlatformModelSighting, Project, RuleDecisionPull, RuleToggle, SyncLink, SyncStorageConfig,
)
from app.services import (
    auto_update, code_sync, harness, link_device, logexport, platform, registration, rules_org,
    sync_storage,
)


@pytest.fixture()
def db(client):
    s = SessionLocal()
    for model in (LogExportConfig, AutoUpdateConfig, SyncLink, SyncStorageConfig, PlatformConfig,
                  RuleDecisionPull, DeploymentConfig):
        for row in s.scalars(select(model)):
            s.delete(row)
    s.commit()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


def lose_the_race(db, monkeypatch, winner) -> list:
    """Commit `winner` from another session right after `db` first finds that row missing."""
    real, ran = db.get, []

    def get(entity, ident, **kw):
        found = real(entity, ident, **kw)
        if found is None and entity is type(winner) and not ran:
            ran.append(entity)
            with SessionLocal() as other:
                other.add(winner)
                other.commit()
        return found

    monkeypatch.setattr(db, "get", get)
    return ran


def count(model) -> int:
    with SessionLocal() as s:
        return s.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("svc, model, field, value", [
    (logexport, LogExportConfig, "endpoint", "http://winner:4318"),
    (auto_update, AutoUpdateConfig, "timezone", "Europe/Paris"),
    (sync_storage, SyncStorageConfig, "folder_path", "/winner"),
])
def test_a_lost_first_read_answers_the_winners_row(db, monkeypatch, svc, model, field, value):
    ran = lose_the_race(db, monkeypatch, model(id="deployment", **{field: value}))
    assert getattr(svc.get_config(db), field) == value
    assert ran and count(model) == 1


@pytest.mark.parametrize("svc, model", [
    (logexport, LogExportConfig), (auto_update, AutoUpdateConfig),
    (sync_storage, SyncStorageConfig)])
def test_a_lost_race_neither_commits_nor_drops_the_callers_work(db, monkeypatch, svc, model):
    project = db.scalars(select(Project).limit(1)).one()
    pid, before = project.id, project.name
    ran = lose_the_race(db, monkeypatch, model(id="deployment"))
    project.name = "caller's own edit"
    if engine.dialect.name == "postgresql":
        # Already sent, not only pending. SQLite has one writer, so there it would shut the
        # winner out and no race could be lost.
        db.flush()

    svc.get_config(db)

    assert ran
    with SessionLocal() as other:
        assert other.get(Project, pid).name == before, "the lost race committed the caller's work"
    db.commit()
    with SessionLocal() as other:
        assert other.get(Project, pid).name == "caller's own edit", "the lost race dropped it"


def test_a_projects_settings_read_first_by_two(db, monkeypatch):
    project = db.scalars(select(Project).limit(1)).one()
    pid, before = project.id, project.name
    ran = lose_the_race(db, monkeypatch, PlatformConfig(project_id=pid, llm_mode="local"))
    project.name = "caller's own edit"
    if engine.dialect.name == "postgresql":
        db.flush()

    assert platform.get_config(db, pid).llm_mode == "local"

    assert ran and count(PlatformConfig) == 1
    with SessionLocal() as other:
        assert other.get(Project, pid).name == before, "the lost race committed the caller's work"
    db.commit()
    with SessionLocal() as other:
        assert other.get(Project, pid).name == "caller's own edit", "the lost race dropped it"


def test_console_sign_in_when_the_link_row_appears_while_the_console_answers(db, monkeypatch):
    """`start` reads the link, asks the console, then stores the sign-in. The row is made in
    between, which is where a registration or a second sign-in lands."""
    project = db.scalars(select(Project).limit(1)).one()
    pid = project.id

    class Answer:
        status_code = 200

        def json(self):
            return {"device_code": "secret", "user_code": "ABCD-1234"}

    def post(url, body):
        with SessionLocal() as other:
            other.add(SyncLink(id="instance", instance_id="minted-first"))
            other.commit()
        return Answer()

    monkeypatch.setattr(link_device, "_post", post)
    project.name = "caller's own edit"

    out = link_device.start(db, requested_console="https://console.example")

    assert (out["status"], out["user_code"]) == ("started", "ABCD-1234")
    assert count(SyncLink) == 1
    with SessionLocal() as other:
        link = other.get(SyncLink, "instance")
        assert link.instance_id == "minted-first", "the winner's row was replaced"
        assert link_device.pending_code(other)["user_code"] == "ABCD-1234"
        assert other.get(Project, pid).name == "caller's own edit", "the lost race dropped it"


RULE_RECORD = {"org_id": "race-org", "org_name": "Race", "version": "v2",
               "toggles": [{"rule_id": "race-rule", "on": True, "locked": True}]}


@pytest.mark.parametrize("winner", [
    lambda: Organization(id="race-org", name="made first"),
    lambda: RuleDecisionPull(id="instance", org_id="race-org", applied_version="v1"),
], ids=["mirror-org", "pull-row"])
def test_first_rule_decision_pull_by_two(db, monkeypatch, winner):
    row = winner()
    if isinstance(row, RuleDecisionPull):
        # The org is there already, so nothing is written before the pull row is looked for.
        # SQLite has one writer: an open insert would shut the winner out.
        db.add(Organization(id="race-org", name="made first"))
        db.commit()
    ran = lose_the_race(db, monkeypatch, row)

    pull = rules_org.apply_decisions(db, RULE_RECORD)

    assert ran and (pull.org_id, pull.applied_version) == ("race-org", "v2")
    with SessionLocal() as other:
        assert other.get(RuleDecisionPull, "instance").applied_version == "v2"
        assert other.get(Organization, "race-org").name == "made first"
        toggles = other.scalars(select(RuleToggle).where(RuleToggle.org_id == "race-org")).all()
        assert [(t.rule_id, t.on, t.locked) for t in toggles] == [("race-rule", True, True)]
    assert count(RuleDecisionPull) == 1


def _dismiss(db):
    rules_org.dismiss(db, None, "race-org", "race-suggestion")


@pytest.mark.parametrize("winner, save, model, saved", [
    (lambda: DeploymentConfig(scope="", embed_credential_id=None),
     lambda db: platform.set_scope_decider_roles(db, "", {}),
     DeploymentConfig, lambda row: row.decider_roles == {}),
    (lambda: DeploymentConfig(scope="", decider_roles={"kept": 1}),
     lambda db: platform.set_scope_defaults(db, "", default_credential_id=None),
     DeploymentConfig, lambda row: row.decider_roles == {"kept": 1}),
    (lambda: OrgRuleVersion(org_id="race-org", version="stale"),
     lambda db: rules_org.note_published(db, "race-org"),
     OrgRuleVersion, lambda row: row.version not in ("", "stale")),
    (lambda: BoxRuleSync(key_id="race-key", org_id="race-org", applied_version="v1"),
     lambda db: rules_org.record_box_applied(db, SimpleNamespace(id="race-key"), "race-org", "v2"),
     BoxRuleSync, lambda row: row.applied_version == "v2" and row.applied_at is not None),
    (lambda: OrgRuleSuggestionDismissal(org_id="race-org", suggestion_id="race-suggestion",
                                        fingerprint="older evidence"),
     _dismiss, OrgRuleSuggestionDismissal, lambda row: row.fingerprint == "evidence now"),
], ids=["decider-roles", "scope-defaults", "published-version", "box-applied", "dismissal"])
def test_a_first_save_that_loses_lands_on_the_winners_row(db, monkeypatch, winner, save, model,
                                                          saved):
    """The other read-then-add writers in the same four services (GRPH-3235)."""
    db.add(Organization(id="race-org", name="Race"))
    db.commit()
    monkeypatch.setattr(rules_org, "_admin", lambda *a, **k: None)
    monkeypatch.setattr(rules_org, "_current", lambda *a, **k: [
        {"id": "race-suggestion", "fingerprint": "evidence now"}])
    ran = lose_the_race(db, monkeypatch, winner())

    save(db)

    assert ran and count(model) == 1
    with SessionLocal() as other:
        assert saved(other.scalars(select(model)).one())


def test_registration_id_is_the_winners(db, monkeypatch):
    ran = lose_the_race(db, monkeypatch, SyncLink(id="instance", instance_id="minted-first"))
    assert registration.deployment_id(db) == "minted-first"
    assert ran and count(SyncLink) == 1


def test_registration_id_minted_since_the_row_was_read_is_kept(db):
    """The row exists without an id, and another request mints one after this session read it."""
    db.add(SyncLink(id="instance", org="acme"))
    db.commit()
    link = db.get(SyncLink, "instance")
    assert not link.instance_id
    with SessionLocal() as other:
        first = registration.deployment_id(other)
        other.commit()
    assert registration.deployment_id(db) == first


def test_set_link_keeps_what_the_winner_wrote_elsewhere_on_the_row(db, monkeypatch):
    ran = lose_the_race(db, monkeypatch, SyncLink(id="instance", instance_id="minted-first"))
    link = code_sync.set_link(db, cloud_url="https://console.example/", api_key="k", org="acme")
    assert (link.cloud_url, link.instance_id) == ("https://console.example", "minted-first")
    assert ran and count(SyncLink) == 1


def test_a_first_code_graph_push_that_loses_still_saves_its_progress(db, monkeypatch):
    from app.models import CodeNode

    pid = db.scalar(select(Project.id).limit(1))
    for row in db.scalars(select(CodeSyncState)):
        db.delete(row)
    db.add(CodeNode(id="race-a", project_id=pid, path="race/a.py", kind="file", name="a", content_hash="h1"))
    db.commit()
    monkeypatch.setattr(code_sync, "_post", lambda *a, **k: {})
    ran = lose_the_race(db, monkeypatch, CodeSyncState(project_id=pid, manifest={}))
    code_sync.push(db, project_id=pid, headers={"X-API-Key": "k"}, cloud_url="https://c.example")
    assert ran
    with SessionLocal() as other:
        assert other.get(CodeSyncState, pid).manifest["race/a.py"] == "h1"


def test_telemetry_share_is_set_on_the_winners_row(db, monkeypatch):
    ran = lose_the_race(db, monkeypatch, SyncLink(id="instance", instance_id="minted-first"))
    assert harness.set_instance_share(db, True)["telemetry_share"] is True
    db.commit()
    assert ran and count(SyncLink) == 1


def test_first_snapshot_and_first_sighting(db, monkeypatch):
    stamp = harness._now().date().isoformat()
    ran = lose_the_race(db, monkeypatch, CapabilitySnapshot(snapshot_at=stamp, payload={}))
    assert harness.publish_snapshot(db)["snapshot_at"] == stamp
    db.commit()
    assert ran and count(CapabilitySnapshot) == 1

    ran = lose_the_race(db, monkeypatch, PlatformModelSighting(
        vendor="v", model_hash="h", instance_id="i", model_plain="m"))
    harness._record_sighting(db, "i", "v", "m", "h")
    db.commit()
    assert ran and count(PlatformModelSighting) == 1


@pytest.mark.skipif(engine.dialect.name != "postgresql",
                    reason="SQLite has one writer; two open inserts need Postgres")
@pytest.mark.parametrize("svc, model", [
    (logexport, LogExportConfig), (auto_update, AutoUpdateConfig),
    (sync_storage, SyncStorageConfig)])
def test_concurrent_first_reads_on_postgres(db, monkeypatch, svc, model):
    from app.db import LedgerSession

    n, real, local = 4, LedgerSession.get, threading.local()
    barrier = threading.Barrier(n)

    def get(self, entity, ident, **kw):
        found = real(self, entity, ident, **kw)
        if entity is model and not getattr(local, "met", False):
            local.met = True
            assert found is None
            barrier.wait(timeout=20)  # nobody inserts until everybody has found it missing
        return found

    monkeypatch.setattr(LedgerSession, "get", get)
    out: list = []

    def read():
        try:
            with SessionLocal() as s:
                out.append(svc.get_config(s).id)
        except Exception as e:  # noqa: BLE001 — the failure is what the test reports
            out.append(e)

    threads = [threading.Thread(target=read) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert out == ["deployment"] * n
    assert count(model) == 1


@pytest.mark.skipif(engine.dialect.name != "postgresql",
                    reason="SQLite has one writer; two open inserts need Postgres")
@pytest.mark.parametrize("model", [PlatformConfig, Organization], ids=["project", "rule-pull"])
def test_concurrent_first_project_settings_and_rule_pull_on_postgres(db, monkeypatch, model):
    from app.db import LedgerSession

    pid = db.scalar(select(Project.id).limit(1))
    db.rollback()
    n, real, local = 4, LedgerSession.get, threading.local()
    barrier = threading.Barrier(n)

    def get(self, entity, ident, **kw):
        found = real(self, entity, ident, **kw)
        if entity is model and not getattr(local, "met", False):
            local.met = True
            assert found is None
            barrier.wait(timeout=20)  # nobody inserts until everybody has found it missing
        return found

    monkeypatch.setattr(LedgerSession, "get", get)
    out: list = []

    def read():
        try:
            with SessionLocal() as s:
                if model is PlatformConfig:
                    out.append(platform.get_config(s, pid).project_id)
                else:
                    out.append(rules_org.apply_decisions(s, RULE_RECORD).applied_version)
        except Exception as e:  # noqa: BLE001 — the failure is what the test reports
            out.append(e)

    threads = [threading.Thread(target=read) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    if model is PlatformConfig:
        assert out == [pid] * n and count(PlatformConfig) == 1
        return
    assert out == ["v2"] * n
    assert count(RuleDecisionPull) == 1
    with SessionLocal() as other:
        # The mirror org's insert is where the pulls queue, so each later one updates the
        # toggle the first wrote instead of adding its own.
        assert len(other.scalars(
            select(RuleToggle).where(RuleToggle.org_id == "race-org")).all()) == 1
