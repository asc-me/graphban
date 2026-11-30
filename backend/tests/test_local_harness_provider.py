"""The `local_harness` credential kind (GRPH-P106 Server provider, GRPH-2055).

The bridge is scripted as a real local HTTP server, not a mock: the claims are about what the
adapter does with the bridge's actual response shapes (a completion with and without usage, a
typed error), and a mock agreeing with the adapter's own assumptions would prove nothing.
"""
from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from sqlalchemy import select

from app import errors, providers
from app.db import SessionLocal
from app.models import Credential, LlmCallSpan, Project
from app.security import secrets
from app.services import platform as platform_svc


def _serve(script: list):
    """script: (status, payload) per request. Records (path, headers, body)."""

    class Handler(BaseHTTPRequestHandler):
        seen: list = []

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            type(self).seen.append((self.path, dict(self.headers), body))
            status, payload = script.pop(0) if script else (500, {})
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, Handler, f"http://127.0.0.1:{httpd.server_address[1]}/v1"


def _completion(text="graded", usage=None):
    out = {"object": "chat.completion", "model": "claude",
           "choices": [{"index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content": text}}]}
    if usage is not None:
        out["usage"] = usage
    return out


def _spans(project: str) -> list[LlmCallSpan]:
    db = SessionLocal()
    try:
        return [r for r in db.scalars(select(LlmCallSpan)).all() if r.project_id == project]
    finally:
        db.close()


# --------------------------------------------------------------- the adapter

def test_a_call_posts_once_with_the_harness_as_model_and_the_bridge_token(client):
    httpd, H, url = _serve([(200, _completion("pass", {"prompt_tokens": 12,
                                                       "completion_tokens": 3}))])
    tok = "lh-" + uuid.uuid4().hex[:10]
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="bridge-tok",
                                    model="claude", project_id=tok)
        assert chat.chat(system="grade it", context="ctx", question="q") == "pass"
    finally:
        httpd.server_close()
    path, headers, body = H.seen[0]
    assert path == "/v1/chat/completions" and len(H.seen) == 1
    assert headers["Authorization"] == "Bearer bridge-tok"
    assert body["model"] == "claude" and "stream" not in body
    assert body["messages"][0] == {"role": "system", "content": "grade it"}
    [r] = _spans(tok)
    # Usage the harness reported is recorded; a local subscription is no API spend.
    assert (r.provider, r.model, r.tokens_source) == ("local_harness", "claude", "reported")
    assert (r.input_tokens, r.output_tokens, r.cost_usd) == (12, 3, 0.0)


def test_no_usage_is_metered_unreported_never_zeros_or_an_estimate(client):
    """Sabotage: drop the SUBSCRIPTION_PROVIDERS branch in llm_meter._emit and this row is
    `estimated` with chars/4 counts — a fabricated number for a harness that said nothing."""
    httpd, _, url = _serve([(200, _completion("a long answer " * 20))])
    tok = "lh-" + uuid.uuid4().hex[:10]
    try:
        providers.build_chat("local_harness", base_url=url, api_key="t", model="grok",
                             project_id=tok).chat(system="s", context="", question="q")
    finally:
        httpd.server_close()
    [r] = _spans(tok)
    assert r.tokens_source == "unreported"
    assert r.input_tokens is None and r.output_tokens is None
    assert r.cost_usd == 0.0


def test_the_extractor_goes_through_the_bridge_too(client):
    httpd, _, url = _serve([(200, _completion("- one\n- two"))])
    try:
        ex = providers.build_extractor("local_harness", base_url=url, api_key="t", model="claude")
        assert ex.extract(title="t", description="d") == ["one", "two"]
    finally:
        httpd.server_close()


def test_a_usage_limit_is_reported_as_a_usage_limit_not_an_answer(client):
    httpd, _, url = _serve([(429, {"error": {"type": "usage_limit",
                                             "message": "5-hour limit reached"}})])
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        with pytest.raises(errors.Unavailable) as exc:
            chat.chat(system="s", context="", question="q")
    finally:
        httpd.server_close()
    assert exc.value.harness_error == "usage_limit" and exc.value.status == 429
    assert "usage limit" in str(exc.value)


def test_a_reply_with_no_text_answer_is_an_error_never_an_empty_answer(client):
    httpd, _, url = _serve([(200, {"choices": [{"message": {"content": None}}]})])
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        with pytest.raises(errors.Unavailable):
            chat.chat(system="s", context="", question="q")
    finally:
        httpd.server_close()


def test_a_stopped_bridge_is_unreachable_and_retryable_not_a_stub_verdict(client):
    httpd, _, url = _serve([])
    httpd.server_close()  # the bridge is down
    chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
    with pytest.raises(errors.Unavailable) as exc:
        chat.chat(system="s", context="", question="q")
    assert exc.value.retryable is True


def test_the_servers_wait_sits_above_the_bridges_timeout():
    from app.providers import local_harness

    assert local_harness.call_timeout() > local_harness.BRIDGE_TIMEOUT


# --------------------------------------------------------------- the offer gate

def _h(name, state="available"):
    return {"name": name, "installed": True, "version": "1.0", "state": state, "detail": ""}


def _report(client, auth, harnesses):
    return client.post("/api/machines/report", headers=auth, json={
        "machine_id": "m-lh", "label": "laptop", "os": "darwin", "project": "core",
        "lines": [{"status": "PASS", "name": "server"}], "harnesses": harnesses})


def _create(client, auth, model="claude", **extra):
    return client.post("/api/platform/credentials", headers=auth, json={
        "kind": "local_harness", "label": "harness", "api_key": "bridge-tok", "model": model,
        **extra})


def test_a_server_whose_machines_are_not_its_host_offers_no_harness_provider(
        client, auth, monkeypatch):
    """Acceptance. Sabotage: drop `check_harness_offered` from create_credential and the
    credential is created on a box whose only harness is on somebody's laptop."""
    from app.services import machines as machines_svc

    monkeypatch.setattr(machines_svc, "is_same_host", lambda request: False)
    _report(client, auth, [_h("claude"), _h("grok")])
    assert client.get("/api/machines/harnesses", headers=auth).json() == []
    for model in ("claude", "grok"):
        r = _create(client, auth, model)
        assert r.status_code == 422 and "not offered" in r.json()["detail"]
    # Nor does any static catalog list it: not Settings', not the assistant's.
    catalog = client.get("/api/platform/providers", headers=auth).json()["providers"]
    assert "local_harness" not in {p["id"] for p in catalog}
    picker = client.get("/api/assistant/providers", headers=auth).json()["providers"]
    assert "local_harness" not in {p["id"] for p in picker}


def test_an_available_same_host_harness_can_be_chosen_with_the_bridge_url(
        client, auth, monkeypatch):
    from app.services import machines as machines_svc

    monkeypatch.setattr(machines_svc, "is_same_host", lambda request: True)
    _report(client, auth, [_h("claude"), _h("grok", "not_signed_in")])
    r = _create(client, auth, "claude")
    assert r.status_code == 201, r.text
    db = SessionLocal()
    try:
        cred = db.get(Credential, r.json()["id"])
        assert cred.kind == "local_harness" and cred.model == "claude"
        assert cred.base_url == "http://host.docker.internal:18765/v1"
        assert secrets.decrypt(cred.api_key) == "bridge-tok"
    finally:
        db.close()
    # Installed but not signed in: shown, not choosable.
    r = _create(client, auth, "grok")
    assert r.status_code == 422 and "not_signed_in" in r.json()["detail"]
    # Codex is never a harness model (D6).
    assert _create(client, auth, "codex").status_code == 422
    # And an edit cannot route around the gate by switching the harness.
    r = client.patch(f"/api/platform/credentials/{cred.id}", headers=auth,
                     json={"model": "grok"})
    assert r.status_code == 422


# --------------------------------------------------------------- roles

@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def harness_project(db):
    p = Project(id="plh", name="PLH", tag="PLH")
    cred = Credential(id="cred_lh", kind="local_harness", org_id=None, model="claude",
                      base_url="http://host.docker.internal:18765/v1",
                      api_key=secrets.encrypt("bridge-tok"), label="h", state="pending_validation")
    other = Credential(id="cred_an", kind="anthropic", org_id=None, model="claude-x",
                       api_key=secrets.encrypt("sk"), label="a", state="valid")
    db.add_all([p, cred, other])
    db.commit()
    return p


def test_some_roles_point_at_the_harness_and_others_stay_on_another_provider(
        db, harness_project):
    harness_project.credential_id = "cred_an"
    db.commit()
    platform_svc.set_project_roles(db, "plh", {"grill.classify": {"credential_id": "cred_lh"},
                                               "memory.judge": {"credential_id": "cred_lh"}})
    for role in ("grill.classify", "memory.judge"):
        r = platform_svc.resolve_role(db, "plh", role)
        assert (r.provider_id, r.model, r.source) == ("local_harness", "claude", "role")
    assert platform_svc.resolve_role(db, "plh", "grill.converse").provider_id == "anthropic"


def test_the_assistant_role_is_never_offered_the_harness(db, harness_project):
    """D7. Sabotage: empty HARNESS_EXCLUDED_ROLES and the assistant accepts the pointer."""
    with pytest.raises(ValueError, match="never offered"):
        platform_svc.set_project_roles(db, "plh", {"assistant": {"credential_id": "cred_lh"}})
    # A pointer stored before the refusal existed resolves as unusable, not to the harness.
    harness_project.chat_roles = {"assistant": {"credential_id": "cred_lh"}}
    db.commit()
    r = platform_svc.resolve_role(db, "plh", "assistant")
    assert r.provider_id == "stub" and r.source == "role_unusable"
    # A thread defaulted from a harness-backed project does not run on the harness.
    provider, _chat = platform_svc.resolve_chat_for(db, "plh", "local_harness")
    assert provider == "stub"


# --------------------------------------------------------------- validation (GRPH-2064)

def _bridge(token="bridge-tok"):
    """A bridge's health half: token-gated `GET /health` at the ROOT, the bridge's own shapes."""

    class Handler(BaseHTTPRequestHandler):
        hits: list = []

        def do_GET(self):
            type(self).hits.append(self.path)
            if self.headers.get("Authorization") != f"Bearer {token}":
                status, payload = 401, {"error": {"type": "unauthorized",
                                                  "message": "missing or wrong bridge token"}}
            elif self.path == "/health":
                status, payload = 200, {"service": "gban-harness", "ok": True}
            else:
                status, payload = 404, {"error": {"type": "not_found", "message": self.path}}
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, Handler, f"http://127.0.0.1:{httpd.server_address[1]}/v1"


def test_the_probe_asks_the_bridges_token_gated_health_route():
    """Sabotage: drop the `harness` branch in probe.known_models and this is None."""
    from app.providers import probe

    httpd, H, url = _bridge()
    try:
        assert probe.known_models("local_harness", url, "bridge-tok") == frozenset(
            {"claude", "grok"})
        # A wrong token is our bridge refusing us: cannot be asked, never a catalog.
        assert probe.known_models("local_harness", url, "wrong") is None
        assert probe.known_models("local_harness", url, "") is None
    finally:
        httpd.server_close()
    assert H.hits[0] == "/health"  # the root, not /v1/health
    # A stopped bridge is "cannot be asked", never a refusal.
    assert probe.known_models("local_harness", url, "bridge-tok") is None


def test_a_harness_credential_whose_bridge_answers_is_valid_on_create(
        client, auth, monkeypatch):
    from app.services import machines as machines_svc

    monkeypatch.setattr(machines_svc, "is_same_host", lambda request: True)
    _report(client, auth, [_h("claude")])
    httpd, _, url = _bridge()
    try:
        r = _create(client, auth, "claude", base_url=url)
    finally:
        httpd.server_close()
    assert r.status_code == 201, r.text
    db = SessionLocal()
    try:
        assert db.get(Credential, r.json()["id"]).state == "valid"
    finally:
        db.close()


def test_the_retry_loop_does_not_strand_a_harness_whose_bridge_is_running(db, harness_project):
    """Acceptance. Before: `known_models` was None for this kind on every attempt, so after
    MAX_ATTEMPTS the row went `unreachable` and the project fell back to the stub."""
    from datetime import timedelta

    from app.services import credential_retry

    httpd, _, url = _bridge()
    cred = db.get(Credential, "cred_lh")
    cred.base_url = url
    harness_project.credential_id = "cred_lh"
    db.commit()
    now = credential_retry._now()
    try:
        for i in range(credential_retry.MAX_ATTEMPTS + 1):
            credential_retry.run_once(db, now + timedelta(hours=3 * i))
    finally:
        httpd.server_close()
    db.refresh(cred)
    assert cred.state == "valid"
    r = platform_svc.resolve_role(db, "plh", "grill.classify")
    assert (r.provider_id, r.model) == ("local_harness", "claude")


def test_test_connection_revalidates_an_unreachable_harness(db, harness_project):
    from app.services import credential_retry

    httpd, _, url = _bridge()
    cred = db.get(Credential, "cred_lh")
    cred.base_url, cred.state = url, "unreachable"
    cred.validation_attempts = credential_retry.MAX_ATTEMPTS
    db.commit()
    try:
        assert credential_retry.retry_now(db, "cred_lh", "") == "valid"
    finally:
        httpd.server_close()


def test_a_bridge_holding_a_different_token_is_not_valid(db, harness_project):
    from app.services import credential_retry

    httpd, _, url = _bridge(token="someone-elses")
    cred = db.get(Credential, "cred_lh")
    cred.base_url = url
    db.commit()
    try:
        credential_retry.run_once(db)
    finally:
        httpd.server_close()
    db.refresh(cred)
    assert cred.state == "pending_validation"


# --------------------------------------------------------------- a busy bridge (GRPH-2059)

_BUSY = (503, {"error": {"type": "busy", "message": "claude already holds 4 requests"}})


def test_a_busy_bridge_is_retried_and_the_answer_is_the_harnesss(client, monkeypatch):
    """Sabotage: drop the busy loop in LocalHarnessChat._post and the first 503 raises."""
    from app.providers import local_harness

    waits: list = []
    monkeypatch.setattr(local_harness, "_sleep", waits.append)
    httpd, H, url = _serve([_BUSY, _BUSY, (200, _completion("pass"))])
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        assert chat.chat(system="s", context="", question="q") == "pass"
    finally:
        httpd.server_close()
    assert len(H.seen) == 3 and len(waits) == 2


def test_a_bridge_that_stays_busy_is_a_retryable_unavailability_not_a_stub(client, monkeypatch):
    from app.providers import local_harness

    monkeypatch.setattr(local_harness, "_sleep", lambda _s: None)
    httpd, H, url = _serve([_BUSY] * local_harness.BUSY_ATTEMPTS)
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        with pytest.raises(errors.Unavailable) as exc:
            chat.chat(system="s", context="", question="q")
    finally:
        httpd.server_close()
    assert len(H.seen) == local_harness.BUSY_ATTEMPTS
    assert exc.value.harness_error == "busy"
    assert exc.value.status == 503 and exc.value.retryable is True
    assert "is busy" in str(exc.value)


def test_other_errors_are_not_retried_as_busy(client, monkeypatch):
    from app.providers import local_harness

    monkeypatch.setattr(local_harness, "_sleep", lambda _s: pytest.fail("slept"))
    httpd, H, url = _serve([(503, {"error": {"type": "harness_unavailable",
                                             "message": "'claude' is not on PATH"}})])
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        with pytest.raises(errors.Unavailable):
            chat.chat(system="s", context="", question="q")
    finally:
        httpd.server_close()
    assert len(H.seen) == 1
