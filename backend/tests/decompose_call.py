"""Send a decompose and read its finished result, however slow the runner is (GRPH-3170).

`services/decompose.run` answers `{"pending": true, "proposals": []}` once
`INLINE_SECONDS` have passed. A test that reads that reply as the result fails later on a
section that "is missing", and the error never says the decompose had not finished.

A `pending` reply is followed by sending the same call again, which is the resume the reply
itself names: the resend joins the running job, files nothing twice, and collects the
result, so the next identical call in the test is a new decompose, as it is after an inline
reply. Reading the job with `GET .../decompose/jobs/{job}` did not collect it when this
helper was written: the job then answered the next identical call with the result it
already had, and a test that decomposed, filed, and decomposed again read the proposals
from before the filing (GRPH-3171). A finished job read through the GET is collected now
(GRPH-3172); the helper still resends, because that is the resume the reply names.
"""
import time

import pytest

#: How long the job may stay pending before the test fails and says so. Each resend waits
#: up to `INLINE_SECONDS` (45 s) itself, so the first call, this limit and the last resend
#: together stay under the 300 s per-test timeout and this message is the one reported.
PENDING_LIMIT_S = 180.0


def _structured(reply):
    """The decompose reply inside a JSON-RPC reply or its `result`, or the reply itself."""
    for key in ("result", "structuredContent"):
        if isinstance(reply, dict) and isinstance(reply.get(key), dict):
            reply = reply[key]
    return reply


def decompose_tool(send):
    """What `send()` returns once its decompose has finished.

    `send()` sends one decompose call and returns what the test reads: the REST reply, or
    for the `decompose_prd` tool the JSON-RPC reply, its `result`, or the
    `structuredContent`. A reply that is not `pending` (a result, or an error) is returned
    as it is.
    """
    out = send()
    deadline = time.monotonic() + PENDING_LIMIT_S
    while True:
        body = _structured(out)
        if not (isinstance(body, dict) and body.get("pending")):
            return out
        if time.monotonic() > deadline:
            pytest.fail(f"the decompose was still `pending` after {PENDING_LIMIT_S:g}s, "
                        f"so it has no result to check: {body}")
        time.sleep(0.05)
        out = send()


def decompose(client, auth, prd_id: str, *, create: bool = False,
              include_prose: bool = False) -> dict:
    """The finished reply of `POST /decompose`. A `pending` one is followed to its result."""
    query = [f"{name}=true" for name, on in (("create", create), ("include_prose", include_prose))
             if on]
    url = f"/api/prds/{prd_id}/decompose" + ("?" + "&".join(query) if query else "")

    def send():
        r = client.post(url, headers=auth)
        assert r.status_code == 200, r.text
        return r.json()
    return decompose_tool(send)


def decompose_mcp(client, key: str, arguments: dict) -> dict:
    """The `result` of a finished `decompose_prd` tools/call sent to `/api/mcp` as `key`."""
    def send():
        r = client.post("/api/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "decompose_prd", "arguments": arguments},
        }, headers={"X-API-Key": key})
        assert r.status_code == 200, r.text
        return r.json()["result"]
    return decompose_tool(send)
