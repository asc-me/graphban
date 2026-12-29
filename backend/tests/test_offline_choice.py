"""GRPH-3320: Offline, chosen under the new semantics, outranks every model pointer.

The owner's decision (recorded on the item): a project that chooses Offline from now on
uses no AI model — not the scope default, not the failover fallback, not a per-task pointer
set earlier. Choosing a credential later turns Offline off. Projects that carried the bare
`setup_decisions.offline = true` flag BEFORE this change keep the model they use today until
someone chooses Offline again — so the flag alone must never route them to the stub.

The load-bearing pair here: `test_a_new_offline_choice_outranks_default_and_fallback` (the
choice works) and `test_a_pre_change_bare_flag_keeps_todays_model` (the old flags do not).
A resolver that reads the bare flag passes the first and fails the second; one that ignores
Offline entirely does the opposite.
"""
from __future__ import annotations

import pytest

from app.models import Credential, DeploymentConfig, Project
from app.providers.stub import StubChat, StubExtractor
from app.security import secrets
from app.services import failover
from app.services import platform as platform_svc
from app.services import setup as setup_svc


@pytest.fixture()
def db(client):
    """Depends on `client`: the lifespan seeds on startup, so a session opened before it
    has no user to own a project (same reason as test_credentials_resolution)."""
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def project(db):
    p = Project(id="p1", name="P1", tag="P1")
    db.add(p)
    db.commit()
    return p


def _credential(db, cid, *, kind="anthropic", model="claude-x", key="sk-live"):
    c = Credential(id=cid, kind=kind, model=model, api_key=secrets.encrypt(key), label=cid)
    db.add(c)
    db.commit()
    return c


def _scope_default_and_fallback(db):
    default = _credential(db, "cred_default", model="claude-default")
    fallback = _credential(db, "cred_fallback", model="claude-fallback")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id,
                            fallback_credential_id=fallback.id))
    db.commit()
    return default, fallback


def _choose_offline(db, project_id="p1"):
    setup_svc.confirm(db, project_id, "offline")


def _bare_flag(db, project):
    """The pre-GRPH-3320 record: `offline` alone, no stamp, nothing ever cleared it."""
    project.setup_decisions = {"offline": True}
    db.commit()


# ---- the choice works ----------------------------------------------------------------------


def test_a_new_offline_choice_outranks_default_and_fallback(db, project):
    _scope_default_and_fallback(db)
    _choose_offline(db)

    resolved = platform_svc.resolve_chat(db, "p1")

    assert resolved.source == "offline"
    assert resolved.provider_id == "stub"
    assert resolved.credential_id == "", "Offline must not land on the default or fallback"
    assert isinstance(resolved.chat, StubChat)
    assert not isinstance(resolved.chat, failover.FailoverChat), (
        "no failover chain may be built for an Offline project — a failing model would "
        "route it onto the fallback (GRPH-3326)"
    )
    # The stub actually answers; nothing above it was consulted.
    assert isinstance(resolved.chat.chat(system="", context="", question="hi"), str)


def test_every_named_task_resolves_to_the_offline_stub(db, project):
    """Chat, the PRD judge, the grill and lesson extraction all resolve through these
    surfaces; if any of them reaches the default or the fallback, this fails."""
    _scope_default_and_fallback(db)
    _choose_offline(db)

    for role in platform_svc.CHAT_ROLES:
        resolved = platform_svc.resolve_role(db, "p1", role)
        assert resolved.source == "offline", f"{role} resolved via {resolved.source!r}"
        assert resolved.provider_id == "stub"
        assert resolved.credential_id == ""

    provider, chat = platform_svc.resolve_chat_for(db, "p1", "anthropic")
    assert provider == "stub" and isinstance(chat, StubChat)

    extractor = platform_svc.extractor_for(db, "p1")
    assert isinstance(extractor, StubExtractor)


def test_a_per_task_pointer_set_before_offline_is_not_called(db, project):
    cred = _credential(db, "cred_role", model="claude-judge")
    platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": cred.id}})
    _choose_offline(db)

    resolved = platform_svc.resolve_role(db, "p1", "memory.judge")

    assert resolved.source == "offline"
    assert resolved.credential_id == ""
    assert resolved.provider_id == "stub"


def test_an_assistant_threads_stored_pick_is_overridden(db, project):
    """A thread created before Offline stored its provider; sending after the choice must
    not keep calling it."""
    cfg = platform_svc.get_config(db, "p1")
    cfg.providers = {"anthropic": {"api_key": secrets.encrypt("sk-live"),
                                   "chat_model": "claude-x"}}
    db.commit()
    _choose_offline(db)

    provider, chat = platform_svc.resolve_chat_for(db, "p1", "anthropic")

    assert provider == "stub"
    assert isinstance(chat, StubChat)


def test_lesson_extraction_with_a_configured_blob_still_goes_to_the_stub(db, project):
    cfg = platform_svc.get_config(db, "p1")
    cfg.active_chat_provider = "anthropic"
    cfg.providers = {"anthropic": {"api_key": secrets.encrypt("sk-live"),
                                   "chat_model": "claude-x"}}
    db.commit()
    assert not isinstance(platform_svc.extractor_for(db, "p1"), StubExtractor)

    _choose_offline(db)

    assert isinstance(platform_svc.extractor_for(db, "p1"), StubExtractor)


# ---- choosing a credential turns it off ----------------------------------------------------


def test_choosing_a_credential_turns_offline_off(db, project):
    _scope_default_and_fallback(db)
    _choose_offline(db)
    cred = _credential(db, "cred_chosen", model="claude-chosen")

    platform_svc.set_project_credential(db, "p1", credential_id=cred.id)

    resolved = platform_svc.resolve_chat(db, "p1")
    assert resolved.source == "project"
    assert resolved.credential_id == "cred_chosen"
    decisions = db.get(Project, "p1").setup_decisions or {}
    assert "offline" not in decisions and "offline_chosen_at" not in decisions
    assert setup_svc.checklist(db, "p1")["offline"] is False


def test_clearing_the_pointer_back_to_inheritance_is_not_choosing_a_model(db, project):
    _choose_offline(db)
    cred = _credential(db, "cred_chosen")
    platform_svc.set_project_credential(db, "p1", credential_id=cred.id)
    _choose_offline(db)

    platform_svc.set_project_credential(db, "p1", credential_id=None)

    assert platform_svc.resolve_chat(db, "p1").source == "offline"


# ---- the old flags keep today's model ------------------------------------------------------


def test_a_pre_change_bare_flag_keeps_todays_model(db, project):
    """Both cases the acceptance names: its own credential when it has one, otherwise the
    scope default. Reading the bare flag would drop both onto the stub."""
    default, _ = _scope_default_and_fallback(db)
    _bare_flag(db, project)

    # Case 1: no pointer — the scope default answers, exactly as before the change.
    resolved = platform_svc.resolve_chat(db, "p1")
    assert resolved.source == "deployment"
    assert resolved.credential_id == default.id

    # Case 2: its own credential answers.
    own = _credential(db, "cred_own", model="claude-own")
    project.credential_id = own.id
    db.commit()
    resolved = platform_svc.resolve_chat(db, "p1")
    assert resolved.source == "project"
    assert resolved.credential_id == own.id

    # And the named tasks, the thread picker and the extractor are untouched too.
    assert platform_svc.resolve_role(db, "p1", "memory.judge").credential_id == own.id
    assert platform_svc.resolve_chat_for(db, "p1", "stub")[0] == "stub"


def test_rechoosing_offline_on_a_bare_flag_project_takes_effect(db, project):
    _scope_default_and_fallback(db)
    _bare_flag(db, project)
    assert platform_svc.resolve_chat(db, "p1").source == "deployment"

    _choose_offline(db)

    resolved = platform_svc.resolve_chat(db, "p1")
    assert resolved.source == "offline"
    assert resolved.credential_id == ""


# ---- what the UI reads ---------------------------------------------------------------------


def test_checklist_reports_offline_only_when_in_effect(db, project):
    _bare_flag(db, project)
    assert setup_svc.checklist(db, "p1")["offline"] is False

    _choose_offline(db)
    assert setup_svc.checklist(db, "p1")["offline"] is True

    cred = _credential(db, "cred_chosen")
    platform_svc.set_project_credential(db, "p1", credential_id=cred.id)
    assert setup_svc.checklist(db, "p1")["offline"] is False


def test_confirm_over_rest_stamps_the_choice_and_the_checklist_shows_it(client, auth, db):
    proj = client.post("/api/projects", json={"name": "OfflineRest"}, headers=auth).json()
    pid = proj["id"]
    r = client.post(f"/api/projects/{pid}/setup/confirm",
                    json={"decision": "offline"}, headers=auth)
    assert r.status_code == 200
    assert r.json()["offline"] is True
    assert platform_svc.resolve_chat(db, pid).source == "offline"


def test_resuming_a_saved_model_keeps_the_pointer_and_override(db, project):
    _scope_default_and_fallback(db)
    own = _credential(db, "cred_saved")
    platform_svc.set_project_credential(db, project.id, credential_id=own.id, model_override="custom")
    _choose_offline(db)
    setup_svc.confirm(db, project.id, "model")
    resolved = platform_svc.resolve_chat(db, project.id)
    assert (resolved.credential_id, resolved.model) == (own.id, "custom")


def test_missing_default_leaves_offline_and_the_saved_pointer_intact(db, project):
    own = _credential(db, "cred_saved")
    platform_svc.set_project_credential(db, project.id, credential_id=own.id)
    _choose_offline(db)
    with pytest.raises(ValueError, match="No deployment default"):
        setup_svc.confirm(db, project.id, "model", use_default=True)
    assert project.credential_id == own.id
    assert platform_svc.resolve_chat(db, project.id).source == "offline"


@pytest.mark.parametrize("existing_pointer", [False, True])
def test_confirm_model_clears_offline_so_the_scope_default_answers(client, auth, db, existing_pointer):
    """The explicit default choice replaces any project pointer in the same write as Offline."""
    proj = client.post("/api/projects", json={"name": "ModelClears"}, headers=auth).json()
    pid = proj["id"]
    project = db.get(Project, pid)
    scope = project.org_id or ""
    default = Credential(id="cred_qs_default", kind="anthropic", model="claude-default",
                         api_key=secrets.encrypt("sk-live"), label="default",
                         org_id=project.org_id)
    db.add(default)
    row = db.get(DeploymentConfig, scope)
    if row is None:
        db.add(DeploymentConfig(scope=scope, default_credential_id=default.id))
    else:
        row.default_credential_id = default.id
    db.commit()
    if existing_pointer:
        own = Credential(id="cred_qs_own", kind="anthropic", model="claude-own",
                         api_key=secrets.encrypt("sk-live"), label="own", org_id=project.org_id)
        db.add(own)
        db.commit()
        platform_svc.set_project_credential(db, pid, credential_id=own.id, model_override="custom")
        reading = client.get(f"/api/projects/{pid}/setup", headers=auth).json()["chat"]
        assert reading["model"] == platform_svc.resolve_chat(db, pid).model == "custom"
        assert reading["source"] == "project"
        own.state = "unreachable"
        db.commit()
        reading = client.get(f"/api/projects/{pid}/setup", headers=auth).json()["chat"]
        assert reading["model"] == platform_svc.resolve_chat(db, pid).model == default.model
        assert reading["source"] == "deployment"
        own.state = "valid"
        db.commit()

    stamped = client.post(f"/api/projects/{pid}/setup/confirm",
                          json={"decision": "offline"}, headers=auth)
    assert stamped.status_code == 200 and stamped.json()["offline"] is True
    assert stamped.json()["chat"] is None
    db.expire_all()
    assert platform_svc.resolve_chat(db, pid).source == "offline"

    cleared = client.post(f"/api/projects/{pid}/setup/confirm",
                          json={"decision": "model", "use_default": True}, headers=auth)
    assert cleared.status_code == 200
    assert cleared.json()["offline"] is False
    db.expire_all()
    resolved = platform_svc.resolve_chat(db, pid)
    assert resolved.source == "deployment"
    assert resolved.credential_id == default.id
    assert cleared.json()["chat"]["model"] == resolved.model == default.model
    assert db.get(Project, pid).credential_id is None
    assert not db.get(Project, pid).model_override
    decisions = db.get(Project, pid).setup_decisions or {}
    assert "offline" not in decisions and "offline_chosen_at" not in decisions

    # A second clear changes nothing, and a bare flag is not this decision.
    again = client.post(f"/api/projects/{pid}/setup/confirm",
                        json={"decision": "model"}, headers=auth)
    assert again.status_code == 200 and again.json()["offline"] is False


# ---- beside the failover order (GRPH-3326) -------------------------------------------------


def test_offline_stays_out_of_the_chain_an_unreachable_pointer_would_walk(db, project):
    """GRPH-3326 walks an unreachable project or per-task pointer down to the default, then
    the fallback. Offline is read before either pointer, so neither walk starts."""
    default, fallback = _scope_default_and_fallback(db)
    dead = _credential(db, "cred_dead", model="claude-dead")
    platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": dead.id}})
    project.credential_id = dead.id
    dead.state = "unreachable"
    db.commit()

    # Control: without Offline both walks land on the default, wrapped for failover.
    for resolved in (platform_svc.resolve_chat(db, "p1"),
                     platform_svc.resolve_role(db, "p1", "memory.judge")):
        assert resolved.credential_id == default.id
        assert resolved.fell_back_from == dead.id
        assert isinstance(resolved.chat, failover.FailoverChat)

    # `confirm`, not a credential write, so the dead pointers stay stored.
    _choose_offline(db)

    for resolved in (platform_svc.resolve_chat(db, "p1"),
                     platform_svc.resolve_role(db, "p1", "memory.judge")):
        assert resolved.source == "offline"
        assert resolved.credential_id == "" and resolved.fell_back_from == ""
        assert isinstance(resolved.chat, StubChat)
    assert platform_svc.chat_reading(db, "p1") is None


def test_the_reading_names_the_fallback_when_the_default_is_unusable(client, auth, db):
    """Settings and Quick start show the model that answers. With the default unreachable
    and a usable fallback marked, that is the fallback (GRPH-3326) — the reading and the
    resolver must agree, on a bare-flag project too."""
    pid = client.post("/api/projects", json={"name": "FallbackReading"}, headers=auth).json()["id"]
    project = db.get(Project, pid)
    default, fallback = _scope_default_and_fallback(db)
    default.state = "unreachable"
    _bare_flag(db, project)

    resolved = platform_svc.resolve_chat(db, pid)
    setup = client.get(f"/api/projects/{pid}/setup", headers=auth).json()
    assert setup["offline"] is False
    reading = setup["chat"]

    assert resolved.credential_id == fallback.id
    assert resolved.fell_back_from == default.id
    assert reading["id"] == fallback.id and reading["model"] == "claude-fallback"
    assert reading["source"] == resolved.source == "fallback"

    # No usable fallback: the unreachable default stays visible in both.
    fallback.state = "unreachable"
    db.commit()
    assert platform_svc.resolve_chat(db, pid).credential_id == default.id
    reading = client.get(f"/api/projects/{pid}/setup", headers=auth).json()["chat"]
    assert reading["id"] == default.id
    assert reading["source"] == "deployment"


# ---- what Offline does NOT cover -----------------------------------------------------------


def test_embeddings_and_the_decider_are_unchanged(db, project):
    from app.services import embedder as embedder_svc

    embed = _credential(db, "cred_embed", kind="ollama", model="nomic-embed-text", key="")
    decider = _credential(db, "cred_decider", kind="systemone", model="head-1")
    db.add(DeploymentConfig(scope="", embed_credential_id=embed.id,
                            decider_credential_id=decider.id))
    db.commit()

    before_embed = embedder_svc.resolve_embedder(db, "")
    before_decider = platform_svc.resolve_decider(db, "p1")
    assert before_decider.credential_id == "cred_decider"

    _choose_offline(db)

    after_embed = embedder_svc.resolve_embedder(db, "")
    after_decider = platform_svc.resolve_decider(db, "p1")
    assert type(after_embed) is type(before_embed)
    assert after_decider.credential_id == "cred_decider"
    assert after_decider.decider is not None
