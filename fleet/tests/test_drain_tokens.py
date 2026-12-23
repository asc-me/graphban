"""The drain host's ask for an installation token (GRPH-2632).

`Graphban.post_github_token` is the host half of `POST /api/fleet/github-token`. The
grant, cache and overlay live in `test_github_token.py`; this file pins the client
call the drain actually makes.
"""
from __future__ import annotations

import json

import httpx
import pytest

from gbfleet.client import GITHUB_TOKEN_PATH, Graphban, ObservationRefused


def _server(handler) -> Graphban:
    return Graphban(base_url="http://box", api_key="k",
                    transport=httpx.MockTransport(handler))


def test_post_github_token_posts_the_drain_credential_ask():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        seen["key"] = request.headers.get("X-API-Key")
        return httpx.Response(200, json={
            "token": "ghs_x", "expires_at": "2026-12-22T16:00:00Z",
            "repository": "acme/widgets", "kind": "app",
            "identity": "graphban-drains[bot]"})

    client = _server(handler)
    got = client.post_github_token(agent_id="GRPH-A1", drain="main", host="box-a",
                                   host_id="a" * 16)
    assert seen["path"] == GITHUB_TOKEN_PATH
    assert seen["key"] == "k"
    assert seen["body"]["agent_id"] == "GRPH-A1"
    assert seen["body"]["drain"] == "main"
    assert seen["body"]["host"] == "box-a"
    assert got["token"] == "ghs_x" and got["identity"] == "graphban-drains[bot]"


def test_a_422_from_the_box_is_observation_refused_with_the_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "no GitHub App is connected to this box"})

    client = _server(handler)
    with pytest.raises(ObservationRefused) as caught:
        client.post_github_token(agent_id="GRPH-A1", drain="main", host="box-a")
    assert caught.value.status == 422
    assert "no GitHub App is connected" in (caught.value.body or "")
