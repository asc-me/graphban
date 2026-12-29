"""Per-task chat roles (GRPH-316, GRPH-3326).

Unset inherits the project pointer. A role that names an UNREACHABLE credential follows
the owner's rule: the scope default, then the marked fallback, reporting `fell_back_from`.
A role that names a credential which does not exist in scope is a configuration mistake
and stays stub/`role_unusable`.
"""
import httpx
import pytest

from app.errors import Unavailable
from app.models import Credential, DeploymentConfig, MemoryShard, Project
from app.providers.base import provider_errors
from app.security import secrets
from app.services import platform as platform_svc



@pytest.fixture()
def db(client):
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


def _credential(db, cid="cred_1", *, kind="anthropic", model="claude-x",
                state="valid", key="sk-live"):
    c = Credential(id=cid, kind=kind, org_id=None, model=model,
                   api_key=secrets.encrypt(key), label=cid, state=state)
    db.add(c)
    db.commit()
    return c


def test_unknown_role_is_refused(db, project):
    with pytest.raises(ValueError, match="unknown chat role"):
        platform_svc.resolve_role(db, "p1", "not.a.role")


def test_unset_role_inherits_the_project_pointer(db, project):
    cred = _credential(db, "cred_p", model="claude-project")
    project.credential_id = cred.id
    db.commit()
    inherited = platform_svc.resolve_chat(db, "p1")
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.credential_id == inherited.credential_id
    assert role.source == inherited.source


def test_a_role_override_uses_that_credential(db, project):
    project_cred = _credential(db, "cred_p", model="claude-project")
    judge_cred = _credential(db, "cred_j", kind="ollama", model="gpt-oss:20b")
    project.credential_id = project_cred.id
    db.commit()
    platform_svc.set_project_roles(db, "p1", {
        "memory.judge": {"credential_id": judge_cred.id},
    })
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    chat = platform_svc.resolve_chat(db, "p1")
    assert role.source == "role"
    assert role.credential_id == "cred_j"
    assert role.model == "gpt-oss:20b"
    assert chat.credential_id == "cred_p"


def test_an_unusable_role_credential_with_nowhere_to_fall_is_role_unusable(db, project):
    """No default and no fallback configured: an unreachable role credential has no chain
    to walk, so it stays `role_unusable` rather than silently using the project's model."""
    project_cred = _credential(db, "cred_p", model="claude-project")
    broken = _credential(db, "cred_dead", model="claude-dead", state="unreachable")
    project.credential_id = project_cred.id
    db.commit()
    platform_svc.set_project_roles(db, "p1", {
        "memory.judge": {"credential_id": broken.id},
    })
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.provider_id == "stub"
    assert role.source == "role_unusable"
    assert role.fell_back_from == "cred_dead"
    chat = platform_svc.resolve_chat(db, "p1")
    assert chat.credential_id == "cred_p"


def _retryable_error(status=503):
    """Produced the way production produces one — through `provider_errors`."""
    request = httpx.Request("POST", "http://provider.test/v1/chat")
    response = httpx.Response(status, request=request, text="upstream said no")
    try:
        with provider_errors("anthropic", endpoint="http://provider.test"):
            raise httpx.HTTPStatusError("boom", request=request, response=response)
    except Unavailable as e:
        return e
    raise AssertionError("provider_errors did not convert the error")


class _Spy:
    def __init__(self, answer=None, exc=None):
        self.answer = answer
        self.exc = exc
        self.calls = 0

    def chat(self, **kw):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.answer


def test_an_unreachable_role_credential_falls_to_the_default(db, project):
    """GRPH-3326 replaces the GRPH-316 stub choice for an UNREACHABLE model: the owner's
    rule covers roles too. The substitution is reported, never silent."""
    broken = _credential(db, "cred_dead", state="unreachable")
    default = _credential(db, "cred_default", model="claude-default")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id))
    db.commit()
    platform_svc.set_project_roles(db, "p1", {
        "memory.judge": {"credential_id": broken.id},
    })
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.credential_id == "cred_default"
    assert role.source == "deployment"
    assert role.fell_back_from == "cred_dead"


def test_the_role_chain_walks_default_then_fallback(db, project, monkeypatch):
    """Sabotage the CALL: a role that stopped at the default would never reach the
    fallback when the default also fails retryably."""
    from app import providers

    broken = _credential(db, "cred_dead", state="unreachable")
    default = _credential(db, "cred_default", model="claude-default")
    fb = _credential(db, "cred_fb", model="claude-fb")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id,
                            fallback_credential_id=fb.id))
    db.commit()
    platform_svc.set_project_roles(db, "p1", {
        "memory.judge": {"credential_id": broken.id},
    })
    fakes = {"claude-default": _Spy(exc=_retryable_error()),
             "claude-fb": _Spy(answer="from the fallback")}
    monkeypatch.setattr(providers, "build_chat",
                        lambda provider="stub", **kw: fakes[kw["model"]])

    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.fell_back_from == "cred_dead"
    assert role.chat.chat(system="s", context="c", question="q") == "from the fallback"
    assert role.chat.answered_by == "cred_fb"
    assert role.chat.failed_over is True
    assert fakes["claude-default"].calls == 1


def test_an_unreachable_role_credential_skips_an_unusable_default(db, project, monkeypatch):
    """Call counts, not only the resolved id: an unusable default must not be asked
    when a usable fallback exists."""
    from app import providers

    broken = _credential(db, "cred_dead", model="m_dead", state="unreachable")
    _credential(db, "cred_default", model="m_default", state="unreachable")
    _credential(db, "cred_fb", model="m_fb")
    db.add(DeploymentConfig(scope="", default_credential_id="cred_default",
                            fallback_credential_id="cred_fb"))
    db.commit()
    platform_svc.set_project_roles(db, "p1", {
        "memory.judge": {"credential_id": broken.id},
    })
    fakes = {"m_dead": _Spy(answer="role"),
             "m_default": _Spy(answer="default"),
             "m_fb": _Spy(answer="fallback")}
    monkeypatch.setattr(providers, "build_chat",
                        lambda provider="stub", **kw: fakes[kw["model"]])

    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    answer = role.chat.chat(system="s", context="c", question="q")

    assert (answer, fakes["m_dead"].calls, fakes["m_default"].calls,
            fakes["m_fb"].calls) == ("fallback", 0, 0, 1)
    assert role.credential_id == "cred_fb"
    assert role.fell_back_from == "cred_dead"


def test_a_role_credential_not_in_scope_stays_role_unusable(db, project):
    """A configuration mistake, not an unresponsive model — even with a healthy default
    configured, a pointer at a credential that does not exist in scope is not walked."""
    default = _credential(db, "cred_default")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id))
    db.commit()
    project.chat_roles = {"memory.judge": {"credential_id": "cred_ghost"}}
    db.commit()
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.provider_id == "stub"
    assert role.source == "role_unusable"
    assert role.fell_back_from == "cred_ghost"


def test_a_role_credential_from_another_org_stays_role_unusable(db, project):
    from app.models import Organization

    default = _credential(db, "cred_default")
    db.add(Organization(id="org_other", name="org_other"))
    db.commit()
    theirs = _credential(db, "cred_theirs")
    theirs.org_id = "org_other"
    db.add(DeploymentConfig(scope="", default_credential_id=default.id))
    db.commit()
    project.chat_roles = {"memory.judge": {"credential_id": theirs.id}}
    db.commit()
    role = platform_svc.resolve_role(db, "p1", "memory.judge")
    assert role.provider_id == "stub"
    assert role.source == "role_unusable"
    assert role.fell_back_from == "cred_theirs"


def test_review_judge_asks_the_memory_judge_role(db, monkeypatch):
    """Sabotage the CALL: a judge that still hits resolve_chat would ignore the role."""
    from app.services import memory as mem_svc
    from app.services import platform as plat

    called = {"role": None}
    real = plat.resolve_role

    def wrap(db, project_id, role):
        called["role"] = role
        return real(db, project_id, role)

    monkeypatch.setattr(plat, "resolve_role", wrap)
    shard = MemoryShard(id="s_role", project_id="core", text="always pin pg16")
    db.add(shard)
    db.commit()
    mem_svc.review_judge(db, shard)
    assert called["role"] == "memory.judge"


def test_put_roles_round_trips(client, auth):
    r = client.put("/api/platform/credentials/roles?project_id=core",
                   json={"roles": {}}, headers=auth)
    assert r.status_code == 200
    body = r.json()
    assert body["chat_roles"] == {}
    assert "memory.judge" in body["known_roles"]


def test_put_unknown_role_is_422(client, auth):
    r = client.put("/api/platform/credentials/roles?project_id=core",
                   json={"roles": {"not.a.role": {"model_override": "x"}}},
                   headers=auth)
    assert r.status_code == 422
