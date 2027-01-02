"""The `local_harness` credential kind (GRPH-P106 Server provider, GRPH-2055).

The bridge is scripted as a real local HTTP server, not a mock: the claims are about what the
adapter does with the bridge's actual response shapes (a completion with and without usage, a
typed error), and a mock agreeing with the adapter's own assumptions would prove nothing.
"""
from __future__ import annotations

import ast
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from sqlalchemy import select

from app import errors, providers
from app.db import SessionLocal
from app.models import Credential, LlmCallSpan, Project
from app.security import secrets
from app.services import platform as platform_svc
from tests.stubserver import StubServer


class _Bridge(StubServer):
    """`StubServer` whose serve loop polls every 10 ms rather than 500 ms.

    `shutdown()` — which `server_close()` calls — waits for the loop's next poll, so at the
    default interval every test here spent half a second closing its bridge (GRPH-2968). The
    loop is still `serve_forever` on this server, which is what conftest's leak check reads."""

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        super().serve_forever(poll_interval)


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

    # StubServer: its `server_close()` also ends the serve loop (GRPH-2333).
    httpd = _Bridge(("127.0.0.1", 0), Handler).start()
    return httpd, Handler, f"http://127.0.0.1:{httpd.server_address[1]}/v1"


@pytest.fixture
def stopped_bridge():
    """(socket, url) of a bridge that is DOWN: a port bound but never listening, held for the
    whole test, so a connect is refused (ECONNREFUSED) deterministically.

    Not `_serve` + `server_close()`, and not bind-then-close: a freed port can be bound by a
    parallel worker's server (or polled by a leaked `serve_forever` thread on a reused fd),
    which accepts and drops the call — a ReadError, not a stopped bridge. A socket bound
    without SO_REUSEADDR keeps the port ours until the test ends."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    try:
        yield sock, f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
    finally:
        sock.close()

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


def test_a_stopped_bridge_is_unreachable_and_retryable_not_a_stub_verdict(client, stopped_bridge):
    _, url = stopped_bridge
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
    from app.providers import probe
    from app.services import machines as machines_svc

    monkeypatch.setattr(machines_svc, "is_same_host", lambda request: True)
    # The save probes the bridge at host.docker.internal, a name only Docker resolves. No
    # bridge runs here: "cannot be asked", without the lookup (GRPH-2387).
    monkeypatch.setattr(probe, "_local_harness", lambda base_url, api_key: None)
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


def test_a_harness_refused_role_stays_unusable_even_with_a_default(db, harness_project):
    """The D7 refusal is a configuration mistake, not an unresponsive model, so the
    GRPH-3326 default-then-fallback chain does not apply to it."""
    from app.models import DeploymentConfig

    db.add(DeploymentConfig(scope="", default_credential_id="cred_an"))
    harness_project.chat_roles = {"assistant": {"credential_id": "cred_lh"}}
    db.commit()
    r = platform_svc.resolve_role(db, "plh", "assistant")
    assert r.provider_id == "stub" and r.source == "role_unusable"


# --------------------------------------------------------------- validation (GRPH-2064)

class CliSourceUnreadable(Exception):
    """The bridge's source could not be read: neither agreement nor drift, a third answer."""


#: The bridge's source of truth for its wire constants (GRPH-2065). The backend restates them
#: in `probe.py` because it cannot import the CLI distribution; this reads them back out.
CLI_HARNESS = Path(__file__).resolve().parents[2] / "cli" / "src" / "gban" / "harness.py"


def _read_harness_wire(path: Path = CLI_HARNESS) -> dict:
    """`SERVICE`, `HEALTH_PATH` and the literal 200 answer the health route sends, from source.

    Read with `ast`, not imported: the backend environment does not carry the CLI package.
    Anything that cannot be read or resolved raises CliSourceUnreadable — never a default.
    """
    try:
        tree = ast.parse(path.read_text(), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise CliSourceUnreadable(f"{path}: {exc}") from exc
    consts = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)):
            consts[node.targets[0].id] = node.value.value
    for name in ("SERVICE", "HEALTH_PATH"):
        if not isinstance(consts.get(name), str):
            raise CliSourceUnreadable(f"{path}: no module-level string {name}")

    def value(v):
        if isinstance(v, ast.Constant):
            return v.value
        if isinstance(v, ast.Name) and v.id in consts:
            return consts[v.id]
        raise CliSourceUnreadable(f"{path}: health answer value {ast.dump(v)} is not a literal")

    answers = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.If) and any(
                isinstance(n, ast.Name) and n.id == "HEALTH_PATH" for n in ast.walk(node.test))):
            continue
        for stmt in node.body:
            for call in ast.walk(stmt):
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "_send" and len(call.args) == 2
                        and isinstance(call.args[0], ast.Constant) and call.args[0].value == 200
                        and isinstance(call.args[1], ast.Dict)):
                    d = call.args[1]
                    if any(not isinstance(k, ast.Constant) for k in d.keys):
                        raise CliSourceUnreadable(f"{path}: health answer has a computed key")
                    answers.append({k.value: value(v) for k, v in zip(d.keys, d.values)})
    if len(answers) != 1:
        raise CliSourceUnreadable(
            f"{path}: expected one 200 answer under `if ... HEALTH_PATH`, found {len(answers)}")
    return {"service": consts["SERVICE"], "health_path": consts["HEALTH_PATH"],
            "health_answer": answers[0]}


def _wire_or_fail(path: Path = CLI_HARNESS) -> dict:
    try:
        return _read_harness_wire(path)
    except CliSourceUnreadable as exc:
        # Not a skip and not a pass: a wheel install with no `cli/` tree cannot vouch for the
        # pin, and saying nothing would read as "agrees".
        pytest.fail(f"harness wire pin COULD NOT BE READ (not a pass): {exc}")


try:
    _WIRE = _read_harness_wire()
except CliSourceUnreadable as _exc:  # surfaced as a failure by the pin tests below
    _WIRE = {"service": None, "health_path": None, "health_answer": {}}
    _WIRE_ERROR = _exc
else:
    _WIRE_ERROR = None


def _bridge(token="bridge-tok"):
    """A bridge's health half: token-gated `GET HEALTH_PATH` at the ROOT, the bridge's own shapes."""
    if _WIRE_ERROR is not None:
        pytest.fail(f"harness wire pin COULD NOT BE READ (not a pass): {_WIRE_ERROR}")

    class Handler(BaseHTTPRequestHandler):
        hits: list = []

        def do_GET(self):
            type(self).hits.append(self.path)
            if self.headers.get("Authorization") != f"Bearer {token}":
                status, payload = 401, {"error": {"type": "unauthorized",
                                                  "message": "missing or wrong bridge token"}}
            elif self.path == _WIRE["health_path"]:
                status, payload = 200, dict(_WIRE["health_answer"])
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

    # StubServer: its `server_close()` also ends the serve loop (GRPH-2333).
    httpd = _Bridge(("127.0.0.1", 0), Handler).start()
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


# ------------------------------------------------- the restated wire constants (GRPH-2065)

def test_the_probes_restated_wire_constants_agree_with_the_bridges_source():
    """Sabotage: change either side's `SERVICE`/`HEALTH_PATH` and this fails."""
    from app.providers import probe

    wire = _wire_or_fail()
    assert probe.HARNESS_SERVICE == wire["service"]
    assert probe.HARNESS_HEALTH_PATH == wire["health_path"]


def test_the_probe_accepts_the_exact_answer_the_bridges_source_sends():
    """The bridge's own 200 answer, read from its source and served at its own path, is the
    one the probe accepts: a renamed key, or `ok` turned truthy-but-not-True, fails here."""
    from app.providers import probe

    wire = _wire_or_fail()
    assert wire["health_answer"] == {"service": wire["service"], "ok": True}
    httpd, H, url = _bridge()
    try:
        assert probe.known_models("local_harness", url, "bridge-tok") == frozenset(
            {"claude", "grok"})
    finally:
        httpd.server_close()
    assert H.hits == [wire["health_path"]]


def test_an_unreadable_bridge_source_is_never_read_as_agreement(tmp_path):
    """The absent-file arm: a wheel install has no `cli/` tree. That must raise, not return
    the restated values (which would agree with the probe by construction)."""
    with pytest.raises(CliSourceUnreadable):
        _read_harness_wire(tmp_path / "missing" / "harness.py")
    # A file that exists but no longer carries the shape is unreadable too, not a default.
    stub = tmp_path / "harness.py"
    stub.write_text('SERVICE = "gban-harness"\n')
    with pytest.raises(CliSourceUnreadable):
        _read_harness_wire(stub)
    # And the pin tests turn that into a FAILURE, distinct from a pass and from a skip.
    with pytest.raises(pytest.fail.Exception, match="COULD NOT BE READ"):
        _wire_or_fail(tmp_path / "missing" / "harness.py")


# --------------------------------------------------------------- grading (GRPH-2060)

def _graded_on_the_harness(db, harness_project, url: str):
    """A PLH PRD with one answer, its `grill.classify` role on the harness at `url`."""
    from app.models import Prd
    from app.services import prds as prd_svc

    db.get(Credential, "cred_lh").base_url = url
    db.commit()
    platform_svc.set_project_roles(db, "plh", {"grill.classify": {"credential_id": "cred_lh"}})
    prd = Prd(id=f"plh-{uuid.uuid4().hex[:6]}", project_id="plh", number=1, title="Spec",
              body="## D1\n\nwork")
    db.add(prd)
    db.commit()
    prd_svc.record_grill_turns(db, prd.id, [{"role": "user", "text": "an answer"}],
                               via="test", actor="test")
    db.commit()
    return prd


def test_with_the_bridge_stopped_grading_reports_unreachable_not_a_stub_verdict(
        db, harness_project, stopped_bridge):
    """Acceptance (Failure modes). Sabotage: grade with `_stub_classification` whenever
    `_classify_dimensions` returns None and a dimension is recorded `graded_by=stub`."""
    from app.models import GrillDimension
    from app.services import prds as prd_svc

    _, url = stopped_bridge
    prd = _graded_on_the_harness(db, harness_project, url)

    out = prd_svc.classify_grill(db, prd)

    assert out["graded"] is False
    assert "local_harness is unreachable" in out["ungraded_reason"], out["ungraded_reason"]
    assert "usage limit" not in out["ungraded_reason"]
    assert not db.scalars(select(GrillDimension).where(
        GrillDimension.prd_id == prd.id)).all(), "a stopped bridge produced a stub verdict"


def test_a_usage_limit_while_grading_reads_as_a_usage_limit_not_a_broken_bridge(
        db, harness_project):
    from app.services import prds as prd_svc

    httpd, _, url = _serve([(429, {"error": {"type": "usage_limit",
                                             "message": "5-hour limit reached"}})])
    try:
        prd = _graded_on_the_harness(db, harness_project, url)
        out = prd_svc.classify_grill(db, prd)
    finally:
        httpd.server_close()
    assert out["graded"] is False
    assert "local_harness hit its usage limit" in out["ungraded_reason"]
    assert "unreachable" not in out["ungraded_reason"]


def test_the_bridge_coming_up_is_the_next_call_succeeding_with_no_retry_state(
        client, stopped_bridge):
    """Unreachable until the bridge is up, then the next call answers: nothing to reset."""
    sock, url = stopped_bridge
    chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
    with pytest.raises(errors.Unavailable) as exc:
        chat.chat(system="s", context="", question="q")
    assert providers.failure_kind(exc.value) == providers.UNREACHABLE

    script = [(200, _completion("up now"))]

    class Up(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            status, payload = script.pop(0)
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_a):
            pass

    # The bridge comes up on the SAME port: the held socket starts listening — no window in
    # which another process could take the port.
    up = HTTPServer(sock.getsockname(), Up, bind_and_activate=False)
    up.socket.close()
    up.socket = sock
    up.server_activate()
    threading.Thread(target=up.serve_forever, kwargs={"poll_interval": 0.01},
                     daemon=True).start()
    try:
        assert chat.chat(system="s", context="", question="q") == "up now"
    finally:
        up.shutdown()
        up.server_close()


@pytest.mark.parametrize("kind,expected", [
    ("usage_limit", "usage_limit"), ("not_signed_in", "not_signed_in"),
    ("timeout", "timeout"), ("harness_error", "provider_error"), ("busy", "provider_error")])
def test_a_typed_bridge_error_is_classified_by_its_type_never_guessed(
        client, monkeypatch, kind, expected):
    from app.providers import local_harness

    # A `busy` 503 is retried (GRPH-2059) before it raises: serve it on every attempt.
    monkeypatch.setattr(local_harness, "_sleep", lambda _s: None)
    httpd, _, url = _serve([(503, {"error": {"type": kind, "message": "x"}})]
                           * local_harness.BUSY_ATTEMPTS)
    try:
        chat = providers.build_chat("local_harness", base_url=url, api_key="t", model="claude")
        with pytest.raises(errors.Unavailable) as exc:
            chat.chat(system="s", context="", question="q")
    finally:
        httpd.server_close()
    assert providers.failure_kind(exc.value) == expected


def test_an_untyped_429_is_never_called_a_usage_limit():
    import httpx

    resp = httpx.Response(429, request=httpx.Request("POST", "http://x"), text="slow down")
    err = errors.Unavailable("x returned HTTP 429")
    err.__cause__ = httpx.HTTPStatusError("429", request=resp.request, response=resp)
    assert providers.failure_kind(err) == providers.PROVIDER_ERROR
