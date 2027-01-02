"""What a person is told when Test connection fails (GRPH-3751)."""
from __future__ import annotations

import httpx
import pytest

from app.providers import probe

KEY = "sk-secret-key-123"


def _status(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://h/v1/models")
    return httpx.HTTPStatusError("boom " + KEY, request=req, response=httpx.Response(code, request=req))


CASES = [
    (_status(401), "openai", "key was refused"),
    (_status(403), "openai", "key was refused"),
    (_status(404), "openai", "address was not found"),
    (httpx.ConnectError("no route " + KEY), "openai", "could not be reached"),
    (httpx.ReadTimeout("slow"), "openai", "too long"),
    (_status(502), "openai", "provider's own error"),
]


@pytest.mark.parametrize("exc,kind,expect", CASES)
def test_each_failure_has_its_own_message(exc, kind, expect):
    msg = probe.explain_failure(exc, kind, "https://h/v1", KEY)
    assert expect in msg
    assert KEY not in msg


def test_ollama_404_says_not_an_ollama_server():
    msg = probe.explain_failure(_status(404), "ollama", "https://api.openscale.so/v1", KEY)
    assert "not an Ollama server" in msg
    assert "Custom (OpenAI-compat)" in msg


def test_missing_model_names_close_matches():
    msg = probe.missing_model_message(
        "openai", "DeepSeek-v4.1-flash", {"deepseek/deepseek-v4.1-flash", "other/zzz"})
    assert "deepseek/deepseek-v4.1-flash" in msg
    assert "other/zzz" not in msg


def test_missing_model_suggestion_scrubs_a_key_in_the_listed_name():
    listed = "DeepSeek-v4.1-flash-" + KEY
    msg = probe.missing_model_message(
        "ollama", "DeepSeek-v4.1-flash", {listed}, KEY)
    assert "does not have model" in msg
    assert KEY not in msg
    assert listed not in msg


def test_probe_returns_reason_and_never_logs_the_key(monkeypatch, caplog):
    def boom(*a, **k):
        raise _status(404)
    monkeypatch.setattr(probe, "_ollama", boom)
    with caplog.at_level("DEBUG", logger="graphban.providers.probe"):
        known, reason = probe.probe("ollama", "https://h/v1", KEY)
    assert known is None and "not an Ollama server" in reason
    assert KEY not in caplog.text and KEY not in reason


def test_probe_log_scrubs_a_key_in_the_base_url(monkeypatch, caplog):
    def boom(*a, **k):
        raise _status(404)
    monkeypatch.setattr(probe, "_ollama", boom)
    url = f"https://h/{KEY}/v1"
    with caplog.at_level("DEBUG", logger="graphban.providers.probe"):
        known, reason = probe.probe("ollama", url, KEY)
    assert known is None
    assert KEY not in caplog.text and KEY not in reason
    assert url not in caplog.text


def test_attempt_stores_the_reason_without_the_key(client, monkeypatch):
    from app.db import SessionLocal
    from app.models import Credential
    from app.security import secrets
    from app.services import credential_retry as cr

    def boom(*a, **k):
        raise _status(404)
    monkeypatch.setattr(probe, "_ollama", boom)
    db = SessionLocal()
    try:
        db.add(Credential(id="c_msg", kind="ollama", model="m", label="c", state=cr.PENDING,
                          api_key=secrets.encrypt(KEY), base_url="https://h/v1",
                          validation_attempts=1))
        db.commit()
        cr.attempt(db, "c_msg")
        c = db.get(Credential, "c_msg")
        assert "not an Ollama server" in c.last_error
        assert KEY not in c.last_error
    finally:
        db.close()


def test_attempt_stores_the_missing_model_suggestion_without_the_key(client, monkeypatch):
    """The bounce on eec353859: a listed name of model+KEY landed in last_error."""
    from app.db import SessionLocal
    from app.models import Credential
    from app.security import secrets
    from app.services import credential_retry as cr

    listed = "DeepSeek-v4.1-flash-" + KEY

    def listing(*a, **k):
        return {listed}
    monkeypatch.setattr(probe, "_ollama", listing)
    db = SessionLocal()
    try:
        db.add(Credential(id="c_sug", kind="ollama", model="DeepSeek-v4.1-flash",
                          label="c", state=cr.PENDING, api_key=secrets.encrypt(KEY),
                          base_url="https://h/v1", validation_attempts=1))
        db.commit()
        cr.attempt(db, "c_sug")
        c = db.get(Credential, "c_sug")
        assert "does not have model" in c.last_error
        assert KEY not in c.last_error
        assert listed not in c.last_error
    finally:
        db.close()
