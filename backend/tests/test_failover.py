"""Failover, and saying which credential answered (PRD-25 S3, GRPH-509).

Four claims, and the ones that are easy to ship broken are the refusals.

**A 401 must NOT fail over.** A version that falls over on everything passes every
happy-path test here — it only diverges on the errors it should have left alone, and each
divergence is a second call to be told the same thing, billed.

**Unknown statuses are terminal.** Asserted with a made-up vendor code, because the default is
the decision: an unclassified error failing over is how one bug doubles every bill.

**Both failing must not flatten.** The primary occupies `message` so existing log and alert
paths see the failure the operator must act on; the fallback sits under its own key so nothing
downstream merges two failures into one string and loses which was which.

**`source`/`answered_by` must name the credential that answered.** A response that quietly came
from the fallback is a cost and quality change nobody consented to.

**The chain is the chosen model, then the default, then the fallback (GRPH-3326).** A model
that stops answering must not skip the deployment default the operator designated.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.errors import Unavailable
from app.models import Credential, DeploymentConfig, Project
from app.providers.base import RETRYABLE_STATUSES, provider_errors
from app.security import secrets
from app.services import platform as platform_svc
from app.services.failover import BothFailed, FailoverChat, FailoverExtractor, is_retryable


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


def _cred(db, cid, *, state="valid", model="m", kind="anthropic"):
    c = Credential(id=cid, kind=kind, model=model, label=cid, state=state,
                   api_key=secrets.encrypt("sk"))
    db.add(c)
    db.commit()
    return c


def _raising(exc):
    class Boom:
        def chat(self, **kw):
            raise exc

    return Boom()


def _answering(text="ok"):
    class Fine:
        def chat(self, **kw):
            return text

    return Fine()


class _Spy:
    """Answers or raises, and counts every call — so 'was not called' is a measurement."""

    def __init__(self, answer=None, exc=None):
        self.answer = answer
        self.exc = exc
        self.calls = 0

    def chat(self, **kw):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.answer


def _http_error(status: int, body: str = "upstream said no", *, api_key: str = ""):
    """A real provider error, produced the way production produces one — through
    `provider_errors`, so the status tagging under test is the tagging that ships."""
    request = httpx.Request("POST", "http://provider.test/v1/chat")
    if api_key:
        request.headers["Authorization"] = f"Bearer {api_key}"
    response = httpx.Response(status, request=request, text=body)
    try:
        with provider_errors("anthropic", endpoint="http://provider.test"):
            raise httpx.HTTPStatusError("boom", request=request, response=response)
    except Unavailable as e:
        return e
    raise AssertionError("provider_errors did not convert the error")


def test_provider_error_redacts_the_request_key_before_clipping_the_body():
    key = "custom-token-without-a-known-prefix"
    prefix = "invalid key ".rjust(180)
    error = _http_error(401, prefix + key, api_key=key)
    assert str(error).endswith(prefix + "[redacted:key]")


# ---- the taxonomy -------------------------------------------------------------------------


#: Named explicitly, NOT derived from `RETRYABLE_STATUSES`. The first version of this test
#: parametrized over the constant it was testing and asserted each member was retryable —
#: which `_tagged` guarantees by construction, so it could not fail. Widening the set just
#: produced more passing cases; the test count going UP under a sabotage is what exposed it.
MUST_FAIL_OVER = (429, 500, 502, 503, 504)


@pytest.mark.parametrize("status", MUST_FAIL_OVER)
def test_these_statuses_are_worth_a_second_credential(status):
    """Throttling and upstream faults are about the provider's moment, not the credential."""
    assert is_retryable(_http_error(status)) is True


def test_the_retryable_set_still_contains_what_this_file_requires():
    """Pins the constant against the list above, so narrowing the set fails HERE rather than
    silently reducing what the parametrized test covers."""
    missing = [s for s in MUST_FAIL_OVER if s not in RETRYABLE_STATUSES]
    assert not missing, f"{missing} dropped out of RETRYABLE_STATUSES"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_credential_and_request_failures_are_terminal(status):
    """"A bad credential does not become true by waiting" — and it does not become true by
    being asked somewhere else either."""
    assert is_retryable(_http_error(status)) is False


def test_an_unknown_vendor_status_is_terminal(db):
    """THE DEFAULT, asserted with a status nobody has classified. Failing over on an
    unclassified error is how one bug becomes a doubled bill on every call."""
    assert is_retryable(_http_error(418)) is False


def test_an_error_carrying_no_verdict_at_all_is_terminal():
    """An exception from somewhere that never went through `provider_errors` has no opinion
    about retrying, and absence of a verdict is not permission to spend money."""
    assert is_retryable(RuntimeError("something else entirely")) is False


def test_a_timeout_is_retryable():
    """Not a status at all. `provider_errors` tags it directly, and its own hint already says
    "this one IS worth retrying"."""
    request = httpx.Request("POST", "http://provider.test/v1/chat")
    try:
        with provider_errors("anthropic", endpoint="http://provider.test"):
            raise httpx.TimeoutException("slow", request=request)
    except Unavailable as e:
        assert is_retryable(e) is True


# ---- the failover itself -------------------------------------------------------------------


def test_a_429_fails_over_and_names_the_fallback():
    chat = FailoverChat(primary=_raising(_http_error(429)), primary_id="cred_a",
                        fallback=_answering("from the fallback"), fallback_id="cred_b")

    answer = chat.chat(system="s", context="c", question="q")

    assert answer == "from the fallback"
    assert chat.answered_by == "cred_b" and chat.failed_over is True


def test_a_401_does_not_fail_over_and_the_error_survives_intact(db):
    """The original exception is re-raised, not wrapped and not reworded: a caller that
    already handles `Unavailable` must keep handling it the same way."""
    original = _http_error(401)
    fallback = _answering("should never be reached")
    chat = FailoverChat(primary=_raising(original), primary_id="cred_a",
                        fallback=fallback, fallback_id="cred_b")

    with pytest.raises(Unavailable) as caught:
        chat.chat(system="s", context="c", question="q")

    assert caught.value is original, "the error was wrapped or replaced"
    assert chat.failed_over is False and chat.answered_by == ""


def test_a_successful_primary_names_itself():
    """The counterpart. If `answered_by` were only set on failover it would carry no
    information on the ordinary path."""
    chat = FailoverChat(primary=_answering(), primary_id="cred_a",
                        fallback=_answering(), fallback_id="cred_b")

    chat.chat(system="s", context="c", question="q")

    assert chat.answered_by == "cred_a" and chat.failed_over is False


def test_with_no_fallback_configured_the_error_surfaces_unchanged():
    """Failover is opt-in. A deployment that has not configured one must behave exactly as it
    did before this slice existed."""
    original = _http_error(429)
    chat = FailoverChat(primary=_raising(original), primary_id="cred_a")

    with pytest.raises(Unavailable) as caught:
        chat.chat(system="s", context="c", question="q")

    assert caught.value is original


# ---- both failing --------------------------------------------------------------------------


def test_both_failing_leads_with_the_primary_and_does_not_flatten():
    """The shape IS the guarantee. Concatenating into one string is what a downstream logger
    would do, and then nobody can tell which credential produced which half."""
    primary, fallback = _http_error(429), _http_error(503)
    chat = FailoverChat(primary=_raising(primary), primary_id="cred_a",
                        fallback=_raising(fallback), fallback_id="cred_b")

    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    err = caught.value.as_error()
    assert err["code"] == "provider_failed"
    assert err["credential_id"] == "cred_a"
    assert err["message"] == str(primary), "the primary must occupy the ordinary message field"
    assert err["also_failed"] == [{"credential_id": "cred_b", "message": str(fallback)}]
    assert str(fallback) not in err["message"], (
        "the two failures were concatenated — a downstream logger can no longer tell them apart"
    )


def test_a_terminal_failure_after_a_retryable_one_keeps_both_in_order():
    """A terminal failure still stops the chain, but it must not erase the earlier failure."""
    first, second = _http_error(429), _http_error(401)
    fallback = _Spy(answer="should not be reached")
    chat = FailoverChat(primary=_raising(first), primary_id="cred_a",
                        default=_raising(second), default_id="cred_d",
                        fallback=fallback, fallback_id="cred_b",
                        primary_provider="xai", default_provider="qwen",
                        fallback_provider="deepseek")

    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    err = caught.value
    assert is_retryable(err) is False, "a terminal failure must stay terminal"
    assert fallback.calls == 0, "a terminal failure must stop the chain"
    assert err.failures_in_order() == [
        ("xai", first), ("qwen", second),
    ], "each provider must be named with its own error, in the order tried"


# ---- the message the review shows ---------------------------------------------------------


def test_the_message_names_each_provider_with_its_own_error_in_order():
    from app.services import prds as prd_svc

    first, second = _http_error(429), _http_error(401)
    chat = FailoverChat(primary=_raising(first), primary_id="cred_a",
                        fallback=_raising(second), fallback_id="cred_b",
                        primary_provider="xai", fallback_provider="qwen")

    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    message = prd_svc._describe_grader_failure("xai", caught.value)

    assert f"xai failed ({first})" in message
    assert f"qwen failed ({second})" in message
    assert message.index("xai") < message.index("qwen"), "providers must be in the order tried"


def test_a_single_provider_message_names_it_with_its_own_error():
    from app.services import prds as prd_svc

    original = _http_error(429)
    chat = FailoverChat(primary=_raising(original), primary_id="cred_a",
                        primary_provider="xai")

    with pytest.raises(Unavailable) as caught:
        chat.chat(system="s", context="c", question="q")

    assert prd_svc._describe_grader_failure("xai", caught.value) == (
        f"xai failed ({original})"
    )


def _grilled_prd(db, project_id="p1"):
    """A PRD with one recorded answer, so classify_grill has something to grade."""
    from app.models import Prd
    from app.services import prds as prd_svc

    prd = Prd(id="prd-failover", project_id=project_id, number=1, title="Spec",
              body="## D1\n\nwork")
    db.add(prd)
    db.commit()
    prd_svc.record_grill_turns(db, prd.id, [{"role": "user", "text": "an answer"}],
                               via="test", actor="test", project_id=project_id)
    db.commit()
    return prd


def test_no_failure_message_contains_an_api_key(db, project, monkeypatch):
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind="openai")
    own.api_key = secrets.encrypt("sk-super-secret-own")
    fallback = _cred(db, "cred_fb", model="m_fb", kind="anthropic")
    fallback.api_key = secrets.encrypt("sk-super-secret-fallback")
    db.add(DeploymentConfig(scope="", fallback_credential_id=fallback.id))
    project.credential_id = own.id
    db.commit()
    _fake_build(monkeypatch, {
        "m_own": _Spy(exc=_http_error(429, "sk-super-secret-own")),
        "m_fb": _Spy(exc=_http_error(401, "sk-super-secret-fallback")),
    })

    chat = platform_svc.resolve_chat(db, "p1").chat
    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    message = prd_svc._describe_grader_failure("openai", caught.value)
    assert "sk-super-secret-own" not in message
    assert "sk-super-secret-fallback" not in message
    assert "429" in message and "401" in message, message


def test_a_single_provider_failure_message_contains_no_api_key(db, project, monkeypatch):
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind="openai")
    own.api_key = secrets.encrypt("sk-super-secret-own")
    project.credential_id = own.id
    db.commit()
    _fake_build(monkeypatch, {
        "m_own": _Spy(exc=_http_error(401, "invalid key sk-super-secret-own")),
    })

    chat = platform_svc.resolve_chat(db, "p1").chat
    with pytest.raises(Unavailable) as caught:
        chat.chat(system="s", context="c", question="q")

    message = prd_svc._describe_grader_failure("openai", caught.value)
    assert "sk-super-secret-own" not in message
    assert "401" in message, message


def test_classify_grill_names_each_provider_with_its_own_error_in_order(
        db, project, monkeypatch):
    """The review surface is classify_grill, not the formatter alone. Bypassing
    `_describe_grader_failure` here must fail this test."""
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind="openai")
    fallback = _cred(db, "cred_fb", model="m_fb", kind="anthropic")
    db.add(DeploymentConfig(scope="", fallback_credential_id=fallback.id))
    project.credential_id = own.id
    db.commit()
    first, second = _http_error(429), _http_error(401)
    _fake_build(monkeypatch, {
        "m_own": _Spy(exc=first),
        "m_fb": _Spy(exc=second),
    })

    out = prd_svc.classify_grill(db, _grilled_prd(db))
    reason = out["ungraded_reason"]

    assert out["graded"] is False
    assert f"openai failed ({first})" in reason
    assert f"anthropic failed ({second})" in reason
    assert reason.index("openai") < reason.index("anthropic"), reason


def test_classify_grill_names_a_single_provider_with_its_own_error(
        db, project, monkeypatch):
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind="openai")
    project.credential_id = own.id
    db.commit()
    original = _http_error(429)
    _fake_build(monkeypatch, {"m_own": _Spy(exc=original)})

    out = prd_svc.classify_grill(db, _grilled_prd(db))
    reason = out["ungraded_reason"]

    assert out["graded"] is False
    assert f"openai failed ({original})" in reason


@pytest.mark.parametrize("provider, key", [
    ("openai", "sk-super-secret-own"),
    ("xai", "xai-AbCdEf0123456789xyzXYZ"),
    ("gemini", "AIzaSy0123456789abcdefghijklmnopqrstuv"),
    ("groq", "gsk_0123456789abcdefghijklmnopqrstuv"),
])
def test_classify_grill_does_not_publish_an_echoed_api_key(
        db, project, monkeypatch, provider, key):
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind=provider)
    own.api_key = secrets.encrypt(key)
    fallback = _cred(db, "cred_fb", model="m_fb", kind="qwen")
    fallback_key = "custom-token-without-a-known-prefix"
    fallback.api_key = secrets.encrypt(fallback_key)
    db.add(DeploymentConfig(scope="", fallback_credential_id=fallback.id))
    project.credential_id = own.id
    db.commit()
    _fake_build(monkeypatch, {
        "m_own": _Spy(exc=_http_error(429, f"Incorrect API key provided: {key}")),
        "m_fb": _Spy(exc=_http_error(401, f"invalid key {fallback_key}", api_key=fallback_key)),
    })

    reason = prd_svc.classify_grill(db, _grilled_prd(db))["ungraded_reason"]
    assert key not in reason
    assert fallback_key not in reason
    assert f"{provider} failed" in reason and "qwen failed" in reason
    assert "HTTP 429: Incorrect API key provided: [redacted:key]" in reason
    assert "HTTP 401: invalid key [redacted:key]" in reason


@pytest.mark.parametrize("provider, key", [
    ("openai", "sk-super-secret-own"),
    ("xai", "xai-AbCdEf0123456789xyzXYZ"),
    ("xai", "custom-token-without-a-known-prefix"),
])
def test_classify_grill_single_provider_does_not_publish_an_echoed_api_key(
        db, project, monkeypatch, provider, key):
    from app.services import prds as prd_svc

    own = _cred(db, "cred_own", model="m_own", kind=provider)
    own.api_key = secrets.encrypt(key)
    project.credential_id = own.id
    db.commit()
    _fake_build(monkeypatch, {
        "m_own": _Spy(exc=_http_error(401, f"invalid key {key}", api_key=key)),
    })

    reason = prd_svc.classify_grill(db, _grilled_prd(db))["ungraded_reason"]
    assert key not in reason
    assert f"{provider} failed" in reason
    assert "HTTP 401: invalid key [redacted:key]" in reason


# ---- resolution wires it up -----------------------------------------------------------------


def test_resolution_wraps_the_chat_when_a_fallback_is_configured(db, project):
    a, b = _cred(db, "cred_a"), _cred(db, "cred_b")
    db.add(DeploymentConfig(scope="", default_credential_id=a.id, fallback_credential_id=b.id))
    db.commit()

    resolved = platform_svc.resolve_chat(db, "p1")

    assert isinstance(resolved.chat, FailoverChat)
    assert resolved.chat.primary_id == "cred_a" and resolved.chat.fallback_id == "cred_b"


def test_resolution_does_not_wrap_when_no_fallback_is_set(db, project):
    """A deployment without a fallback gets exactly the object it got before S3."""
    a = _cred(db, "cred_a")
    db.add(DeploymentConfig(scope="", default_credential_id=a.id))
    db.commit()

    assert not isinstance(platform_svc.resolve_chat(db, "p1").chat, FailoverChat)


def test_the_fallback_is_never_the_credential_that_just_resolved(db, project):
    """Falling over to the credential that just failed spends a second call to be told the
    same thing."""
    a = _cred(db, "cred_a")
    db.add(DeploymentConfig(scope="", default_credential_id=a.id, fallback_credential_id=a.id))
    db.commit()

    assert not isinstance(platform_svc.resolve_chat(db, "p1").chat, FailoverChat)


def test_an_unreachable_fallback_is_skipped_not_probed(db, project):
    """Grill decision: no synchronous probe on the request path. An unbounded network call
    inside a user-facing request, to rescue a configuration the operator already broke, turns
    one slow upstream into two."""
    a = _cred(db, "cred_a")
    b = _cred(db, "cred_b", state="unreachable")
    db.add(DeploymentConfig(scope="", default_credential_id=a.id, fallback_credential_id=b.id))
    db.commit()

    assert not isinstance(platform_svc.resolve_chat(db, "p1").chat, FailoverChat)


def test_a_project_pointer_also_gets_the_deployment_fallback(db, project):
    """"Applies to whatever resolved, project pointer or default alike" — a project that
    overrode the default still deserves the deployment's safety net."""
    own, b = _cred(db, "cred_own"), _cred(db, "cred_b")
    db.add(DeploymentConfig(scope="", fallback_credential_id=b.id))
    project.credential_id = own.id
    db.commit()

    resolved = platform_svc.resolve_chat(db, "p1")

    assert isinstance(resolved.chat, FailoverChat)
    assert resolved.chat.primary_id == "cred_own"


# ---- an empty answer fails over ---------------------------------------------------------


def test_an_empty_answer_from_the_primary_fails_over(db, project):
    """`require_answer` tags `EmptyAnswer` retryable, and the failover reads that tag —
    so a provider that answers nothing hands the question to the second credential
    instead of handing "" to the caller. The live instance did the latter for a grill."""
    from app.providers.base import require_answer

    try:
        require_answer("   ", "openai-compat", model="grok-4.5", endpoint="https://api.x.ai/v1")
    except Unavailable as e:
        empty = e
    else:
        raise AssertionError("require_answer accepted a blank answer")

    assert is_retryable(empty) is True
    chat = FailoverChat(primary=_raising(empty), primary_id="cred_primary",
                        fallback=_answering("from the fallback"), fallback_id="cred_fallback")
    assert chat.chat(system="s", context="c", question="q") == "from the fallback"
    assert chat.answered_by == "cred_fallback"
    assert chat.failed_over is True


# ---- the chain: chosen model, default, fallback (GRPH-3326) --------------------------------


def test_a_retryable_primary_failure_is_answered_by_the_default_not_the_fallback():
    default, fallback = _Spy(answer="from the default"), _Spy(answer="from the fallback")
    chat = FailoverChat(primary=_raising(_http_error(429)), primary_id="cred_a",
                        default=default, default_id="cred_d",
                        fallback=fallback, fallback_id="cred_b")

    assert chat.chat(system="s", context="c", question="q") == "from the default"
    assert chat.answered_by == "cred_d" and chat.failed_over is True
    assert fallback.calls == 0, "the fallback was called while the default was healthy"


def test_the_fallback_answers_when_the_default_also_fails_retryably():
    fallback = _Spy(answer="from the fallback")
    chat = FailoverChat(primary=_raising(_http_error(429)), primary_id="cred_a",
                        default=_raising(_http_error(503)), default_id="cred_d",
                        fallback=fallback, fallback_id="cred_b")

    assert chat.chat(system="s", context="c", question="q") == "from the fallback"
    assert chat.answered_by == "cred_b" and chat.failed_over is True
    assert fallback.calls == 1


def test_every_credential_failing_leads_with_the_first_and_names_each_later_one():
    first, second, third = _http_error(429), _http_error(503), _http_error(500)
    chat = FailoverChat(primary=_raising(first), primary_id="cred_a",
                        default=_raising(second), default_id="cred_d",
                        fallback=_raising(third), fallback_id="cred_b")

    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    err = caught.value.as_error()
    assert err["credential_id"] == "cred_a"
    assert err["message"] == str(first), "the first credential's failure must lead"
    assert err["also_failed"] == [
        {"credential_id": "cred_d", "message": str(second)},
        {"credential_id": "cred_b", "message": str(third)},
    ], "each later credential keeps its own key, in the order tried"


def test_a_default_with_no_fallback_answers_a_retryable_failure():
    chat = FailoverChat(primary=_raising(_http_error(429)), primary_id="cred_a",
                        default=_answering("from the default"), default_id="cred_d")

    assert chat.chat(system="s", context="c", question="q") == "from the default"
    assert chat.answered_by == "cred_d" and chat.failed_over is True


def test_a_credential_appearing_twice_in_the_chain_is_called_once():
    primary = _Spy(exc=_http_error(429))
    dup, fallback = _Spy(answer="dup"), _Spy(answer="fb")
    chat = FailoverChat(primary=primary, primary_id="cred_a",
                        default=dup, default_id="cred_a",
                        fallback=fallback, fallback_id="cred_b")

    assert chat.chat(system="s", context="c", question="q") == "fb"
    assert (primary.calls, dup.calls, fallback.calls) == (1, 0, 1)


def test_the_fallback_is_not_called_again_when_it_is_the_default():
    primary, default = _Spy(exc=_http_error(429)), _Spy(exc=_http_error(503))
    chat = FailoverChat(primary=primary, primary_id="cred_a",
                        default=default, default_id="cred_d",
                        fallback=_Spy(answer="should not be reached"), fallback_id="cred_d")

    with pytest.raises(BothFailed):
        chat.chat(system="s", context="c", question="q")
    assert (primary.calls, default.calls) == (1, 1)


def test_a_terminal_primary_failure_tries_neither_default_nor_fallback():
    original = _http_error(401)
    default, fallback = _Spy(answer="d"), _Spy(answer="f")
    chat = FailoverChat(primary=_raising(original), primary_id="cred_a",
                        default=default, default_id="cred_d",
                        fallback=fallback, fallback_id="cred_b")

    with pytest.raises(Unavailable) as caught:
        chat.chat(system="s", context="c", question="q")

    assert caught.value is original, "the error was wrapped or replaced"
    assert (default.calls, fallback.calls) == (0, 0)
    assert chat.answered_by == "" and chat.failed_over is False


# ---- resolution wires the whole chain ------------------------------------------------------


def _fake_build(monkeypatch, by_model):
    """Route `providers.build_chat` to per-model fakes, so the wiring under test is the
    wiring that ships and only the adapters are substituted."""
    from app import providers

    def build(provider="stub", *, base_url="", api_key="", model="", project_id=""):
        return by_model[model]

    monkeypatch.setattr(providers, "build_chat", build)


def _chain_fixture(db, project, *, default_state="valid"):
    own = _cred(db, "cred_own", model="m_own")
    default = _cred(db, "cred_default", model="m_default", state=default_state)
    fb = _cred(db, "cred_fb", model="m_fb")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id,
                            fallback_credential_id=fb.id))
    project.credential_id = own.id
    db.commit()


def test_resolution_answers_a_project_failure_from_the_default(db, project, monkeypatch):
    _chain_fixture(db, project)
    fakes = {"m_own": _Spy(exc=_http_error(429)),
             "m_default": _Spy(answer="from the default"),
             "m_fb": _Spy(answer="from the fallback")}
    _fake_build(monkeypatch, fakes)

    resolved = platform_svc.resolve_chat(db, "p1")
    assert isinstance(resolved.chat, FailoverChat)
    assert (resolved.chat.primary_id, resolved.chat.default_id,
            resolved.chat.fallback_id) == ("cred_own", "cred_default", "cred_fb")

    assert resolved.chat.chat(system="s", context="c", question="q") == "from the default"
    assert resolved.chat.answered_by == "cred_default"
    assert resolved.chat.failed_over is True
    assert fakes["m_fb"].calls == 0, "the fallback was called while the default was healthy"


def test_terminal_default_error_after_a_retryable_project_failure_is_still_terminal(
        db, project, monkeypatch):
    """A terminal failure stops the chain and stays terminal, but the first failure is kept
    so the message can name both providers and their own errors."""
    _chain_fixture(db, project)
    original = _http_error(401)
    first = _http_error(429)
    fakes = {"m_own": _Spy(exc=first),
             "m_default": _Spy(exc=original),
             "m_fb": _Spy(answer="fallback")}
    _fake_build(monkeypatch, fakes)

    chat = platform_svc.resolve_chat(db, "p1").chat
    with pytest.raises(BothFailed) as caught:
        chat.chat(system="s", context="c", question="q")

    assert is_retryable(caught.value) is False, "a terminal failure became retryable"
    assert caught.value.primary is first
    assert caught.value.others == [("cred_default", original)]
    assert (fakes["m_own"].calls, fakes["m_default"].calls, fakes["m_fb"].calls) == (1, 1, 0)
    assert chat.answered_by == "" and chat.failed_over is False


def test_resolution_when_every_credential_fails_names_each_one(db, project, monkeypatch):
    _chain_fixture(db, project)
    first, second, third = _http_error(429), _http_error(503), _http_error(500)
    _fake_build(monkeypatch, {"m_own": _Spy(exc=first), "m_default": _Spy(exc=second),
                              "m_fb": _Spy(exc=third)})

    resolved = platform_svc.resolve_chat(db, "p1")
    with pytest.raises(BothFailed) as caught:
        resolved.chat.chat(system="s", context="c", question="q")

    err = caught.value.as_error()
    assert err["credential_id"] == "cred_own" and err["message"] == str(first)
    assert err["also_failed"] == [
        {"credential_id": "cred_default", "message": str(second)},
        {"credential_id": "cred_fb", "message": str(third)},
    ]


@pytest.mark.parametrize("default_id", [None, "cred_default"], ids=["missing", "unreachable"])
def test_a_usable_fallback_answers_without_a_project_or_usable_default(
        db, project, monkeypatch, default_id):
    _chain_fixture(db, project, default_state="unreachable")
    project.credential_id = None
    db.get(DeploymentConfig, "").default_credential_id = default_id
    db.commit()
    fakes = {"m_default": _Spy(answer="default"), "m_fb": _Spy(answer="fallback"),
             "": _Spy(answer="stub")}
    _fake_build(monkeypatch, fakes)

    resolved = platform_svc.resolve_chat(db, "p1")
    answer = resolved.chat.chat(system="s", context="c", question="q")

    assert (answer, fakes["m_default"].calls, fakes["m_fb"].calls, fakes[""].calls) == (
        "fallback", 0, 1, 0)
    assert resolved.credential_id == "cred_fb"
    assert resolved.fell_back_from == (default_id or "")


def test_an_unreachable_project_pointer_skips_an_unreachable_default(
        db, project, monkeypatch):
    """The same branch serves an unreachable project pointer. With a usable fallback,
    neither unusable credential is called."""
    _chain_fixture(db, project, default_state="unreachable")
    dead = _cred(db, "cred_dead", model="m_dead", state="unreachable")
    project.credential_id = dead.id
    db.commit()
    fakes = {"m_dead": _Spy(answer="project"),
             "m_default": _Spy(answer="default"),
             "m_fb": _Spy(answer="fallback")}
    _fake_build(monkeypatch, fakes)

    resolved = platform_svc.resolve_chat(db, "p1")
    answer = resolved.chat.chat(system="s", context="c", question="q")

    assert (answer, fakes["m_dead"].calls, fakes["m_default"].calls,
            fakes["m_fb"].calls) == ("fallback", 0, 0, 1)
    assert resolved.credential_id == "cred_fb"
    assert resolved.fell_back_from == "cred_dead"


def test_resolution_skips_an_unusable_default_without_a_call(db, project, monkeypatch):
    _chain_fixture(db, project, default_state="unreachable")
    fakes = {"m_own": _Spy(exc=_http_error(429)),
             "m_default": _Spy(answer="should not be reached"),
             "m_fb": _Spy(answer="from the fallback")}
    _fake_build(monkeypatch, fakes)

    resolved = platform_svc.resolve_chat(db, "p1")
    assert resolved.chat.default_id == "", "an unusable default was wired into the chain"
    assert resolved.chat.chat(system="s", context="c", question="q") == "from the fallback"
    assert resolved.chat.answered_by == "cred_fb"
    assert fakes["m_default"].calls == 0


def test_resolution_wraps_with_a_default_even_without_a_fallback(db, project):
    own, default = _cred(db, "cred_own"), _cred(db, "cred_default")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id))
    project.credential_id = own.id
    db.commit()

    resolved = platform_svc.resolve_chat(db, "p1")
    assert isinstance(resolved.chat, FailoverChat)
    assert resolved.chat.default_id == "cred_default"
    assert resolved.chat.fallback_id == ""


def test_the_default_is_not_a_second_rung_when_it_is_the_project_credential(db, project):
    a, b = _cred(db, "cred_a"), _cred(db, "cred_b")
    db.add(DeploymentConfig(scope="", default_credential_id=a.id, fallback_credential_id=b.id))
    project.credential_id = a.id
    db.commit()

    resolved = platform_svc.resolve_chat(db, "p1")
    assert isinstance(resolved.chat, FailoverChat)
    assert resolved.chat.primary_id == "cred_a"
    assert resolved.chat.default_id == "", "the primary was repeated as the default rung"
    assert resolved.chat.fallback_id == "cred_b"


# ---- the extractor walks the same chain (GRPH-3337) ----------------------------------------
#
# Lesson extraction resolves exactly like chat, so it must fail over exactly like chat. These
# mirror the chat chain tests above on the Extractor capability: the walk is shared, but the
# method invoked and the wiring that builds it are the extractor's own, and a fix that only
# wrapped chat would leave every one of these red.


class _ExtractSpy:
    """Answers or raises on extract(), and counts every call — 'was not called' is measured."""

    def __init__(self, answer=None, exc=None):
        self.answer = ["a lesson"] if answer is None else answer
        self.exc = exc
        self.calls = 0

    def extract(self, *, title, description):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.answer


def _extract_raising(exc):
    class Boom:
        def extract(self, *, title, description):
            raise exc

    return Boom()


def test_extractor_a_retryable_primary_failure_is_answered_by_the_default():
    default, fallback = _ExtractSpy(answer=["from the default"]), _ExtractSpy(answer=["from fb"])
    ex = FailoverExtractor(primary=_extract_raising(_http_error(429)), primary_id="cred_a",
                           default=default, default_id="cred_d",
                           fallback=fallback, fallback_id="cred_b")

    assert ex.extract(title="t", description="d") == ["from the default"]
    assert ex.answered_by == "cred_d" and ex.failed_over is True
    assert fallback.calls == 0, "the fallback was called while the default was healthy"


def test_extractor_the_fallback_answers_when_the_default_also_fails_retryably():
    fallback = _ExtractSpy(answer=["from the fallback"])
    ex = FailoverExtractor(primary=_extract_raising(_http_error(429)), primary_id="cred_a",
                           default=_extract_raising(_http_error(503)), default_id="cred_d",
                           fallback=fallback, fallback_id="cred_b")

    assert ex.extract(title="t", description="d") == ["from the fallback"]
    assert ex.answered_by == "cred_b" and ex.failed_over is True
    assert fallback.calls == 1


def test_extractor_a_terminal_primary_failure_tries_neither_default_nor_fallback():
    original = _http_error(401)
    default, fallback = _ExtractSpy(), _ExtractSpy()
    ex = FailoverExtractor(primary=_extract_raising(original), primary_id="cred_a",
                           default=default, default_id="cred_d",
                           fallback=fallback, fallback_id="cred_b")

    with pytest.raises(Unavailable) as caught:
        ex.extract(title="t", description="d")

    assert caught.value is original, "the error was wrapped or replaced"
    assert (default.calls, fallback.calls) == (0, 0)
    assert ex.answered_by == "" and ex.failed_over is False


def test_extractor_every_credential_failing_leads_with_the_first_and_names_each_later_one():
    first, second, third = _http_error(429), _http_error(503), _http_error(500)
    ex = FailoverExtractor(primary=_extract_raising(first), primary_id="cred_a",
                           default=_extract_raising(second), default_id="cred_d",
                           fallback=_extract_raising(third), fallback_id="cred_b")

    with pytest.raises(BothFailed) as caught:
        ex.extract(title="t", description="d")

    err = caught.value.as_error()
    assert err["credential_id"] == "cred_a"
    assert err["message"] == str(first), "the first credential's failure must lead"
    assert err["also_failed"] == [
        {"credential_id": "cred_d", "message": str(second)},
        {"credential_id": "cred_b", "message": str(third)},
    ]


def test_extractor_a_credential_appearing_twice_in_the_chain_is_called_once():
    primary = _ExtractSpy(exc=_http_error(429))
    dup, fallback = _ExtractSpy(answer=["dup"]), _ExtractSpy(answer=["fb"])
    ex = FailoverExtractor(primary=primary, primary_id="cred_a",
                           default=dup, default_id="cred_a",
                           fallback=fallback, fallback_id="cred_b")

    assert ex.extract(title="t", description="d") == ["fb"]
    assert (primary.calls, dup.calls, fallback.calls) == (1, 0, 1)


def test_extractor_with_no_default_or_fallback_the_error_surfaces_unchanged():
    original = _http_error(429)
    ex = FailoverExtractor(primary=_extract_raising(original), primary_id="cred_a")

    with pytest.raises(Unavailable) as caught:
        ex.extract(title="t", description="d")

    assert caught.value is original


def test_extractor_for_wraps_the_chain_when_a_default_and_fallback_are_configured(db, project):
    """The CALL site: extractor_for must build the same chain resolve_chat builds for chat.
    A pure FailoverExtractor with thorough unit tests and no wiring would pass everything
    above while extraction still failed on a dead project model."""
    own = _cred(db, "cred_own", model="m_own")
    default = _cred(db, "cred_default", model="m_default")
    fb = _cred(db, "cred_fb", model="m_fb")
    db.add(DeploymentConfig(scope="", default_credential_id=default.id,
                            fallback_credential_id=fb.id))
    project.credential_id = own.id
    db.commit()

    ex = platform_svc.extractor_for(db, "p1")

    assert isinstance(ex, FailoverExtractor)
    assert (ex.primary_id, ex.default_id, ex.fallback_id) == (
        "cred_own", "cred_default", "cred_fb")


def test_extractor_for_does_not_wrap_when_no_default_or_fallback_is_set(db, project):
    own = _cred(db, "cred_own", model="m_own")
    project.credential_id = own.id
    db.commit()

    assert not isinstance(platform_svc.extractor_for(db, "p1"), FailoverExtractor)


# ---- a real streaming adapter against a stub endpoint (GRPH-3341) --------------------------
#
# Every test above builds its error through `provider_errors` on a fully-read response, or
# substitutes the adapter — so the streaming HTTP-error path was never exercised end to end.
# On a streaming response the body is unread when `raise_for_status()` raises, `.text` raised
# ResponseNotRead before the verdict was attached, and a 429 from ollama escaped untagged and
# terminal. These drive the REAL OllamaChat against a local stub answering an error status.


def _ollama_stub(status: int, body: bytes = b"upstream said no"):
    """A stub endpoint answering every POST with `status`, counting hits so 'was not
    called' is a measurement. StubServer, not HTTPServer: server_close() must end the
    serve loop (GRPH-2333)."""
    from http.server import BaseHTTPRequestHandler

    from tests.stubserver import StubServer

    class Handler(BaseHTTPRequestHandler):
        hits = 0

        def do_POST(self):
            type(self).hits += 1
            n = int(self.headers.get("content-length") or 0)
            self.rfile.read(n)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    httpd = StubServer(("127.0.0.1", 0), Handler).start()
    return httpd, Handler


def _ollama_url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}"


def _ollama_answer(text: str) -> bytes:
    return (json.dumps({"message": {"content": text}, "done": True}) + "\n").encode()


def test_a_streaming_429_fails_over_to_the_default_then_the_fallback():
    from app.providers.ollama import OllamaChat

    primary_httpd, primary_h = _ollama_stub(429)
    default_httpd, default_h = _ollama_stub(503)
    fb_httpd, fb_h = _ollama_stub(200, _ollama_answer("from the fallback"))
    try:
        chain = FailoverChat(
            primary=OllamaChat(_ollama_url(primary_httpd), "m"), primary_id="cred_a",
            default=OllamaChat(_ollama_url(default_httpd), "m"), default_id="cred_d",
            fallback=OllamaChat(_ollama_url(fb_httpd), "m"), fallback_id="cred_b")

        assert chain.chat(system="s", context="c", question="q") == "from the fallback"
        assert chain.answered_by == "cred_b" and chain.failed_over is True
        assert (primary_h.hits, default_h.hits, fb_h.hits) == (1, 1, 1), (
            "the chain did not walk primary -> default -> fallback exactly once each"
        )
    finally:
        for httpd in (primary_httpd, default_httpd, fb_httpd):
            httpd.server_close()


def test_a_streaming_401_is_terminal_and_tries_nothing_else():
    from app.providers.ollama import OllamaChat

    primary_httpd, primary_h = _ollama_stub(401)
    default_httpd, default_h = _ollama_stub(200, _ollama_answer("should not be reached"))
    fb_httpd, fb_h = _ollama_stub(200, _ollama_answer("should not be reached"))
    try:
        chain = FailoverChat(
            primary=OllamaChat(_ollama_url(primary_httpd), "m"), primary_id="cred_a",
            default=OllamaChat(_ollama_url(default_httpd), "m"), default_id="cred_d",
            fallback=OllamaChat(_ollama_url(fb_httpd), "m"), fallback_id="cred_b")

        with pytest.raises(Unavailable) as caught:
            chain.chat(system="s", context="c", question="q")

        assert caught.value.status == 401
        assert caught.value.retryable is False
        assert (primary_h.hits, default_h.hits, fb_h.hits) == (1, 0, 0)
        assert chain.answered_by == "" and chain.failed_over is False
    finally:
        for httpd in (primary_httpd, default_httpd, fb_httpd):
            httpd.server_close()


def test_a_streaming_429_during_extraction_is_tagged_retryable():
    """The GRPH-3337 reproduction: an Ollama stub answering 429 produced
    `llm ollama … extract ERR ResponseNotRead` and no failover. The extractor rides the
    same streaming chat, so its error must carry the verdict too."""
    from app.providers.ollama import OllamaExtractor

    httpd, handler = _ollama_stub(429)
    try:
        ext = OllamaExtractor(_ollama_url(httpd), "m")
        with pytest.raises(Unavailable) as caught:
            ext.extract(title="t", description="d")

        assert is_retryable(caught.value) is True
        assert handler.hits == 1
    finally:
        httpd.server_close()
