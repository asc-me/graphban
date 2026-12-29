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


def test_lesson_extraction_with_a_project_credential_still_goes_to_the_stub(db, project):
    _scope_default_and_fallback(db)
    own = _credential(db, "cred_own", model="claude-own")
    platform_svc.set_project_credential(db, "p1", credential_id=own.id)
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


def test_embeddings_are_unchanged_but_the_decider_stops(db, project):
    """GRPH-3336 supersedes GRPH-3320's decider carve-out: Offline now stops the decider
    models too. Embeddings stay the deploy-time setting, exactly as before."""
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
    assert after_decider.decider is None
    assert after_decider.source == "offline"
    assert after_decider.credential_id == ""


# ---- the decider stops under Offline (GRPH-3336) -----------------------------------------


def _decider_default(db, cid="cred_dec", model="head-1"):
    decider = _credential(db, cid, kind="systemone", model=model)
    db.add(DeploymentConfig(scope="", decider_credential_id=decider.id))
    db.commit()
    return decider


def test_offline_stops_the_deployment_default_decider(db, project):
    _decider_default(db)
    assert platform_svc.resolve_decider(db, "p1").credential_id == "cred_dec"

    _choose_offline(db)

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.decider is None
    assert resolved.source == "offline"
    assert resolved.credential_id == ""


def test_offline_stops_a_project_decider_pointer(db, project):
    _decider_default(db)
    own = _credential(db, "cred_own_dec", kind="systemone", model="head-own")
    own.state = "valid"
    db.commit()
    platform_svc.set_project_decider(db, "p1", decider_credential_id=own.id)
    assert platform_svc.resolve_decider(db, "p1").credential_id == own.id

    _choose_offline(db)

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.decider is None and resolved.source == "offline"


def test_offline_stops_grill_classify_and_a_model_tier_decider(db, project):
    decider = _credential(db, "cred_dec", kind="systemone", model="head-1")
    platform_svc.set_project_decider_roles(db, "p1", {
        "grill.classify": {"credential_id": decider.id, "gate_passed": True,
                           "calibrated_head": "head-1"},
        "delegation.tier": {"credential_id": decider.id, "gate_passed": True,
                            "calibrated_head": "head-1"},
    })
    for role in ("grill.classify", "delegation.tier"):
        assert platform_svc.resolve_decider(db, "p1", role).credential_id == decider.id

    _choose_offline(db)

    for role in ("grill.classify", "delegation.tier"):
        resolved = platform_svc.resolve_decider(db, "p1", role)
        assert resolved.decider is None, f"{role} still resolved a model decider"
        assert resolved.source == "offline" and resolved.credential_id == ""


def test_a_bare_offline_flag_keeps_todays_decider(db, project):
    _decider_default(db)
    _bare_flag(db, project)

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.credential_id == "cred_dec"
    assert resolved.decider is not None


def test_turning_offline_off_restores_the_decider(db, project):
    _decider_default(db)
    _choose_offline(db)
    assert platform_svc.resolve_decider(db, "p1").decider is None

    chat = _credential(db, "cred_chat")
    platform_svc.set_project_credential(db, "p1", credential_id=chat.id)  # turns Offline off

    restored = platform_svc.resolve_decider(db, "p1")
    assert restored.credential_id == "cred_dec"
    assert restored.decider is not None


def test_tier_scorer_keeps_working_under_offline(db, project):
    from app.models import Item, TierScorer
    from app.providers.decide import noul
    from app.services import delegation as dsvc

    name = "tier-scorer-20261130-cafebabe"
    db.add(TierScorer(name=name, feature_names=["touchpoint_count"],
                      means={"touchpoint_count": 2.0}, scales={"touchpoint_count": 2.0},
                      coefficients={"touchpoint_count": 1.0}, intercept=0.5,
                      cheap_model="claude:haiku"))
    db.commit()
    cred = platform_svc.create_credential(db, "", kind="tier_scorer", model=name)
    platform_svc.set_project_decider_roles(db, "p1", {"delegation.tier": {
        "credential_id": cred.id, "thresholds": {"accept": 0.7, "reject": 0.3},
        "abstain_band": [0.3, 0.7], "gate_passed": True, "calibrated_head": name,
        "cheap_model": "claude:haiku"}})

    _choose_offline(db)

    resolved = platform_svc.resolve_decider(db, "p1", "delegation.tier")
    assert resolved.decider is not None
    assert resolved.provider_id == "tier_scorer"
    assert resolved.credential_id == cred.id
    # It actually scores: arithmetic inside the server, no text leaves.
    item = Item(id="i1", project_id="p1", number=1, title="t", status="next",
                touchpoints=["a/b.py", "c/d.py", "e/f.py", "g/h.py"])
    db.add(item)
    db.commit()
    state = dsvc._tier_state(db, item, scorer_cheap_model="claude:haiku")
    decision = resolved.decider.decide(state=state, questions=[noul("q", "x")])
    assert "q" in decision.answers


class _RecordingDecider:
    """The decider a model credential would build. Counts builds and calls, so a job that
    reaches a model under Offline is caught even if it never gets a usable answer."""

    model = "recording-head"

    def __init__(self):
        self.built = 0
        self.calls = 0

    def decide(self, *, state, questions):
        self.calls += 1
        from app.providers.decide import Answer, Decision
        answers = {}
        for q in questions:
            key = q.key if hasattr(q, "key") else q
            answers[key] = Answer(value=0.9, confidence=1.0)
        return Decision(answers=answers, model=self.model)


def _install_recording_decider(monkeypatch):
    from app import providers

    fake = _RecordingDecider()

    def build(kind, *a, **k):
        fake.built += 1
        return fake

    monkeypatch.setattr(providers, "build_decider", build)
    return fake


def test_offline_project_makes_no_decider_call(db, project, monkeypatch):
    """Sabotage the CALL, not just resolution: drive the memory judge, the grill classifier
    and the tier decider through their real entry points with a recording fake installed as
    the decider every model credential would build. Offline must call none of them."""
    from app.models import Item, MemoryShard, Prd
    from app.services import delegation as dsvc
    from app.services import memory as mem_svc
    from app.services import prds as prds_svc

    fake = _install_recording_decider(monkeypatch)
    decider = _decider_default(db, model="recording-head")
    platform_svc.set_project_decider_roles(db, "p1", {
        "memory.decide": {"credential_id": decider.id},
        "grill.classify": {"credential_id": decider.id, "gate_passed": True,
                           "calibrated_head": "recording-head"},
        "delegation.tier": {"credential_id": decider.id, "gate_passed": True,
                            "calibrated_head": "recording-head", "cheap_model": "claude:haiku",
                            "thresholds": {"accept": 0.7, "reject": 0.3},
                            "abstain_band": [0.3, 0.7]},
    })
    # Control: before Offline the pointer really resolves to the fake, so the wiring is live.
    assert platform_svc.resolve_decider(db, "p1").decider is fake
    fake.built = 0
    fake.calls = 0

    _choose_offline(db)

    shard = MemoryShard(id="sh1", project_id="p1", text="a durable fact worth keeping")
    prd = Prd(id="PRD-1", project_id="p1", number=1, title="T", body="b")
    item = Item(id="i1", project_id="p1", number=1, title="t", status="next",
                touchpoints=["a/b.py"])
    db.add_all([shard, prd, item])
    db.commit()
    monkeypatch.setattr(dsvc, "_cheap_models", lambda d, pid: {"claude:haiku"})

    verdict, cause = mem_svc.judge_verdict(db, shard)
    assert cause == "no_provider"  # the offline stub, not a decider
    assert prds_svc._decider_grill_verdicts(db, prd, ["a"]) is None
    assert dsvc.tier_for(None, db=db, item=item)["basis"] == "none"  # today's rule

    assert fake.calls == 0, "Offline called a decider model"
    assert fake.built == 0, "Offline even built a model decider"


# ---- setting a model while Offline is not silently ignored (GRPH-3336) -------------------


def test_setting_a_task_model_while_offline_is_refused(db, project):
    _choose_offline(db)
    cred = _credential(db, "cred_role")

    with pytest.raises(ValueError, match="Offline"):
        platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": cred.id}})

    assert (db.get(Project, "p1").chat_roles or {}) == {}


def test_setting_a_task_model_while_offline_is_refused_over_rest(client, auth, db):
    """The refusal reaches the API boundary as a 422 naming Offline, not a silent save."""
    pid = client.post("/api/projects", json={"name": "OfflineRoles"}, headers=auth).json()["id"]
    project = db.get(Project, pid)
    assert client.post(f"/api/projects/{pid}/setup/confirm",
                       json={"decision": "offline"}, headers=auth).status_code == 200
    cred = Credential(id="cred_rest_role", kind="anthropic", model="claude-x",
                      api_key=secrets.encrypt("sk-live"), label="role", org_id=project.org_id)
    db.add(cred)
    db.commit()

    r = client.put(f"/api/platform/credentials/roles?project_id={pid}",
                   json={"roles": {"memory.judge": {"credential_id": cred.id}}}, headers=auth)

    assert r.status_code == 422
    assert "Offline" in r.json()["detail"]
    assert (db.get(Project, pid).chat_roles or {}) == {}


def test_setting_a_decider_model_while_offline_is_refused(db, project):
    _choose_offline(db)
    decider = _credential(db, "cred_dec", kind="systemone", model="head-1")
    decider.state = "valid"
    db.commit()

    with pytest.raises(ValueError, match="Offline"):
        platform_svc.set_project_decider_roles(
            db, "p1", {"memory.decide": {"credential_id": decider.id}})
    with pytest.raises(ValueError, match="Offline"):
        platform_svc.set_project_decider(db, "p1", decider_credential_id=decider.id)

    assert (db.get(Project, "p1").decider_roles or {}) == {}
    assert db.get(Project, "p1").decider_credential_id is None


def test_changing_a_decider_head_while_offline_is_refused(db, project):
    """Same credential, new head is a new model: `_from_decider_credential` uses
    `head or cred.model`. Skipping on credential_id alone saved the change silently."""
    decider = _credential(db, "cred_dec", kind="systemone", model="head-1")
    decider.state = "valid"
    db.commit()
    platform_svc.set_project_decider_roles(
        db, "p1", {"memory.decide": {"credential_id": decider.id, "head": "head-1"}})
    _choose_offline(db)

    with pytest.raises(ValueError, match="Offline"):
        platform_svc.set_project_decider_roles(
            db, "p1", {"memory.decide": {"credential_id": decider.id, "head": "head-2"}})

    stored = db.get(Project, "p1").decider_roles["memory.decide"]
    assert stored["credential_id"] == decider.id
    assert stored["head"] == "head-1"


def test_changing_a_decider_head_while_offline_is_refused_over_rest(client, auth, db):
    """PUT /credentials/decider-roles uses the same setter; a changed head is a 422."""
    pid = client.post("/api/projects", json={"name": "OfflineHead"}, headers=auth).json()["id"]
    project = db.get(Project, pid)
    cred = Credential(id="cred_rest_head", kind="systemone", model="head-1",
                      api_key=secrets.encrypt("sk-live"), label="dec", org_id=project.org_id)
    cred.state = "valid"
    db.add(cred)
    db.commit()
    r = client.put(f"/api/platform/credentials/decider-roles?project_id={pid}",
                   json={"roles": {"memory.decide": {"credential_id": cred.id, "head": "head-1"}}},
                   headers=auth)
    assert r.status_code == 200
    assert client.post(f"/api/projects/{pid}/setup/confirm",
                       json={"decision": "offline"}, headers=auth).status_code == 200

    r = client.put(f"/api/platform/credentials/decider-roles?project_id={pid}",
                   json={"roles": {"memory.decide": {"credential_id": cred.id, "head": "head-2"}}},
                   headers=auth)

    assert r.status_code == 422
    assert "Offline" in r.json()["detail"]
    assert db.get(Project, pid).decider_roles["memory.decide"]["head"] == "head-1"


def test_an_unchanged_decider_pointer_with_head_while_offline_is_allowed(db, project):
    decider = _credential(db, "cred_dec", kind="systemone", model="head-1")
    decider.state = "valid"
    db.commit()
    platform_svc.set_project_decider_roles(
        db, "p1", {"memory.decide": {"credential_id": decider.id, "head": "head-1"}})
    _choose_offline(db)

    platform_svc.set_project_decider_roles(
        db, "p1", {"memory.decide": {"credential_id": decider.id, "head": "head-1"}})

    stored = db.get(Project, "p1").decider_roles["memory.decide"]
    assert stored["credential_id"] == decider.id
    assert stored["head"] == "head-1"


def test_an_unchanged_pointer_carried_while_offline_is_allowed(db, project):
    cred = _credential(db, "cred_role")
    platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": cred.id}})
    _choose_offline(db)

    # The Settings UI sends the full map; carrying the same pointer is not a new choice.
    platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": cred.id}})

    assert db.get(Project, "p1").chat_roles["memory.judge"]["credential_id"] == cred.id


def test_clearing_a_role_while_offline_is_allowed(db, project):
    cred = _credential(db, "cred_role")
    platform_svc.set_project_roles(db, "p1", {"memory.judge": {"credential_id": cred.id}})
    _choose_offline(db)

    platform_svc.set_project_roles(db, "p1", {})

    assert (db.get(Project, "p1").chat_roles or {}) == {}


def test_pointing_a_tier_scorer_while_offline_is_allowed(db, project):
    from app.models import TierScorer

    name = "tier-scorer-20261130-0badc0de"
    db.add(TierScorer(name=name, feature_names=["touchpoint_count"],
                      means={"touchpoint_count": 2.0}, scales={"touchpoint_count": 2.0},
                      coefficients={"touchpoint_count": 1.0}, intercept=0.5,
                      cheap_model="claude:haiku",
                      s0={"pass": True, "accept_threshold": 0.66, "reject_threshold": 0.21,
                          "abstain_band": [0.21, 0.66], "cheap_adapter_model": "claude:haiku"}))
    # A model decider pointer stored BEFORE Offline, carried by use_tier_scorer's full map.
    decider = _credential(db, "cred_dec", kind="systemone", model="head-1")
    platform_svc.set_project_decider_roles(
        db, "p1", {"memory.decide": {"credential_id": decider.id}})
    db.commit()

    _choose_offline(db)
    project = platform_svc.use_tier_scorer(db, "p1", name)

    assert project.decider_roles["delegation.tier"]["credential_id"]
    resolved = platform_svc.resolve_decider(db, "p1", "delegation.tier")
    assert resolved.provider_id == "tier_scorer" and resolved.decider is not None
