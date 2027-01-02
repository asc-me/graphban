"""A misconfigured AI provider says so (follow-up to two lost debugging sessions).

Every provider failure used to reach the agent as::

    internal: internal error executing 'grill_prd'
    hint:     safe to retry once; if it persists, report it

which is worse than useless for a misconfiguration. Retrying a refused connection
never helps, and the hint sends the agent to file a bug rather than open Settings. It
cost two separate sessions before anyone saw the cause — first a model name that did
not exist on the endpoint, then, on a different project, a base URL of
`http://localhost:11434`, which inside the API container is the container itself.

The bar these tests set: the error must name what is wrong, and must NOT tell the
caller to retry something that cannot succeed.
"""
import httpx
import pytest

from app import errors
from app.providers.base import provider_errors
from app.services.platform import Resolved


def _raise(exc):
    with provider_errors("ollama", model="mistral-small3.1:24b", endpoint="http://ms-s1-ubt:11434"):
        raise exc


def _response(status: int, body: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://ms-s1-ubt:11434/api/chat")
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(status, text=body, request=request)
    )


# ---- the two failures that actually happened ----------------------------------------
def test_an_unreachable_endpoint_names_the_endpoint_and_the_container_trap(client):
    """The super-arc case. `localhost` inside the container is the container — the one
    piece of knowledge that turns a 20-minute hunt into a 20-second fix."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(httpx.ConnectError("Connection refused"))

    assert "ms-s1-ubt" in str(e.value)
    assert "localhost" in e.value.hint and "CONTAINER" in e.value.hint
    assert "will not help" in e.value.hint


def test_a_missing_model_names_the_model_and_how_to_get_it(client):
    """The first case: `qwen3-coder` configured, `qwen3-coder:30b` installed. Ollama
    answers 404 with the model name in the body."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(_response(404, '{"error":"model mistral-small3.1:24b not found"}'))

    assert "mistral-small3.1:24b" in str(e.value)
    assert "ollama pull" in e.value.hint
    assert "will not help" in e.value.hint


# ---- the distinction the old message erased ------------------------------------------
def test_a_timeout_is_the_one_case_worth_retrying(client):
    """Not everything is a misconfiguration. A cold model genuinely is worth another go,
    and the hint has to distinguish that from the cases that never will be."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(httpx.ReadTimeout("too slow"))

    assert "timed out" in str(e.value)
    assert "worth retrying" in e.value.hint


def test_other_http_statuses_point_at_credentials(client):
    with pytest.raises(errors.Unavailable) as e:
        _raise(_response(401, "invalid api key"))

    assert "401" in str(e.value)
    assert "credentials" in e.value.hint


def test_a_404_that_is_not_about_the_model_is_not_mislabelled(client):
    """A wrong path should not be reported as a missing model — that would send someone
    pulling a model they already have."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(_response(404, "404 page not found"))

    assert "ollama pull" not in (e.value.hint or "")


# ---- streaming responses: the body is unread when the status raises (GRPH-3341) --------
def _streaming_error(status: int, body: bytes = b"", *, closed: bool = False) -> httpx.HTTPStatusError:
    """An HTTPStatusError on a STREAMING response, as ollama's `httpx.stream` leaves it:
    `raise_for_status()` fires before any of the body is read. `closed=True` is what
    `provider_errors` actually sees — the `httpx.stream` context closes the response on
    its way out, before the outer `provider_errors` context handles the error."""
    request = httpx.Request("POST", "http://ms-s1-ubt:11434/api/chat")

    class _Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield body

    response = httpx.Response(status, stream=_Stream(), request=request)
    if closed:
        response.close()
    return httpx.HTTPStatusError("boom", request=request, response=response)


def test_an_unread_streaming_error_is_tagged_not_responsenotread(client):
    """Reading `.text` on an unread streaming response raises ResponseNotRead BEFORE the
    verdict is attached; the untagged escape reads as terminal and a 429 never fails over.
    With the stream still open the snippet is read, not lost."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(_streaming_error(429, b"slow down"))

    assert e.value.status == 429
    assert e.value.retryable is True
    assert "429" in str(e.value)
    assert "slow down" in str(e.value)


def test_a_closed_streaming_error_is_tagged_without_a_snippet(client):
    """The production shape: the stream is closed before `provider_errors` sees the error.
    No snippet is available then — that may cost the message detail, never the verdict."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(_streaming_error(503, b"upstream busy", closed=True))

    assert e.value.status == 503
    assert e.value.retryable is True
    assert "503" in str(e.value)


def test_a_terminal_streaming_status_stays_terminal(client):
    with pytest.raises(errors.Unavailable) as e:
        _raise(_streaming_error(401, b"bad key", closed=True))

    assert e.value.status == 401
    assert e.value.retryable is False


def test_a_streaming_404_naming_the_model_still_says_pull_it(client):
    """The 404-model branch reads the same body; on an open stream it must still see the
    model name rather than raising on the unread content."""
    with pytest.raises(errors.Unavailable) as e:
        _raise(_streaming_error(404, b'{"error":"model mistral-small3.1:24b not found"}'))

    assert "ollama pull" in e.value.hint
    assert e.value.retryable is False


def test_success_passes_through_untouched(client):
    with provider_errors("ollama", model="m", endpoint="http://x"):
        result = "fine"
    assert result == "fine"


# ---- and the agent-facing surface ----------------------------------------------------
def test_the_mcp_error_is_unavailable_not_internal(client, auth, monkeypatch):
    """What the agent actually sees. `unavailable` tells it to stop and look at config;
    `internal` + "safe to retry once" told it to bang on the door again."""
    import json

    from app.services import prds as prd_svc

    prd = client.post("/api/prds", json={"title": "P", "project_id": "core"},
                      headers=auth).json()["id"]

    class _Dead:
        model = "mistral-small3.1:24b"
        base_url = "http://ms-s1-ubt:11434"

        def chat(self, **kw):
            with provider_errors("ollama", model=self.model, endpoint=self.base_url):
                raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat", lambda db, pid: Resolved("ollama", _Dead()))
    key = client.post("/api/api-keys", json={"name": "a", "scopes": ["read"]},
                      headers=auth).json()["plaintext"]

    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "grill_prd", "arguments": {"prd_id": prd}}},
                    headers={"X-API-Key": key})
    err = r.json()["result"]["structuredContent"]["error"]
    assert err["code"] == "unavailable", err
    assert "ms-s1-ubt" in err["message"], err
    assert "safe to retry once" not in json.dumps(err)


def test_a_raw_transport_failure_inside_a_tool_is_unavailable_not_a_500(client, auth, monkeypatch):
    """The branch for an UNWRAPPED httpx error called `_fail` with a keyword it does not
    take, so the handler itself raised and the client got a 500 — which `gbfleet until`
    reads as "server unreachable" and stops spawning (2026-09-23, every propose_allocation).
    An unwrapped provider failure is `unavailable`, an answer, never a crash."""
    from app import mcp_server

    def boom(*a, **k):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(mcp_server.code_svc, "search_code", boom)
    key = client.post("/api/api-keys", json={"name": "a", "scopes": ["read"]},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "search_code", "arguments": {"query": "x"}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text[:200]
    err = r.json()["result"]["structuredContent"]["error"]
    assert err["code"] == "unavailable", err
    assert "ConnectError" in err["message"]
