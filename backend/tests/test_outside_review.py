import json

import pytest

from app.services import outside_review

PR = "https://github.com/acme/widgets/pull/7"


def _call(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    return r.json()["result"]


def _mcp(client, key, name, args):
    res = _call(client, key, name, args)
    assert not res.get("isError"), res
    return json.loads(res["content"][0]["text"])


def _refusal(client, key, name, args) -> str:
    res = _call(client, key, name, args)
    assert res.get("isError") is True, res
    err = res["structuredContent"]["error"]
    return f"{err.get('message', '')} {err.get('hint', '')}"


@pytest.fixture()
def alpha(client, auth, monkeypatch):
    """Project alpha owns github.com/acme/widgets; GitHub is stubbed: two files, no fork."""
    monkeypatch.setattr(outside_review, "fetch_changed_files",
                        lambda db, pid, o, r, n: ["src/a.py", "tests/test_a.py"])
    monkeypatch.setattr(outside_review, "fetch_head_repo",
                        lambda db, pid, o, r, n: f"{o}/{r}")
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    assert client.patch("/api/projects/alpha", json={"repo_url": "https://github.com/acme/widgets"},
                        headers=auth).status_code == 200
    return client.post("/api/api-keys", json={"name": "k", "project_id": "alpha"},
                       headers=auth).json()["plaintext"]


def test_request_review_files_one_item_in_review(client, auth, alpha):
    out = _mcp(client, alpha, "request_review",
               {"pr": PR, "acceptance": ["it adds a", "tests pass"], "summary": "adds a"})
    assert out["status"] == "review" and out["created"] is True
    got = [i for i in client.get("/api/items?project_id=alpha", headers=auth).json()
           if i["id"] == out["id"]]
    assert len(got) == 1
    d = client.get(f"/api/items/{out['id']}", headers=auth).json()
    assert d["pr"]["url"] == PR and d["pr"]["files"] == ["src/a.py", "tests/test_a.py"]
    assert sorted(d["touchpoints"]) == ["src/a.py", "tests/test_a.py"]
    assert "- tests pass" in d["description"] and "adds a" in d["description"]


def test_second_call_for_the_same_pr_combines_points_on_one_item(client, auth, alpha):
    first = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    second = _mcp(client, alpha, "request_review",
                  {"pr": PR + "/", "acceptance": ["it adds a", "it logs b"]})
    assert second["id"] == first["id"] and second["created"] is False
    assert second["added"] == ["it adds a", "it logs b"][1:]
    d = client.get(f"/api/items/{first['id']}", headers=auth).json()
    assert d["pr"]["acceptance"] == ["it adds a", "it logs b"]
    from app.services.fleet import parse_acceptance
    assert parse_acceptance(d["description"])[0] == ["it adds a", "it logs b"]
    # A call naming fewer points removes none.
    _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it logs b"]})
    d = client.get(f"/api/items/{first['id']}", headers=auth).json()
    assert d["pr"]["acceptance"] == ["it adds a", "it logs b"]


def test_a_point_added_after_sign_off_returns_the_item_to_review(client, auth, alpha):
    from app.db import SessionLocal
    from app.models import Item

    out = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    s = SessionLocal()
    try:
        item = s.get(Item, out["id"])
        item.status, item.reviewed_by = "done", "GRPH-A1"
        s.commit()
    finally:
        s.close()
    # The same point again is not new: the sign-off stands.
    same = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    assert same["status"] == "done" and same["reopened"] is False
    again = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it logs b"]})
    assert again["id"] == out["id"] and again["status"] == "review" and again["reopened"] is True
    d = client.get(f"/api/items/{out['id']}", headers=auth).json()
    assert d["reviewed_by"] is None
    assert any("added after the sign-off" in (e.get("detail") or "") for e in d["evidence"])


@pytest.mark.parametrize("args", [{"pr": PR}, {"pr": PR, "acceptance": []},
                                  {"pr": PR, "acceptance": ["  "]}])
def test_no_acceptance_is_refused_with_the_expected_shape(client, alpha, args):
    text = _refusal(client, alpha, "request_review", args)
    assert "acceptance" in text and '"acceptance": [' in text and "/pull/<n>" in text


def test_a_pr_in_another_repository_is_refused_by_name(client, alpha):
    text = _refusal(client, alpha, "request_review",
                    {"pr": "https://github.com/other/thing/pull/3", "acceptance": ["x"]})
    assert "other/thing" in text and "not this project's repository" in text
    assert "github.com/acme/widgets" in text


def test_a_pr_from_a_fork_is_refused_by_name(client, alpha, monkeypatch):
    monkeypatch.setattr(outside_review, "fetch_head_repo",
                        lambda db, pid, o, r, n: "mallory/widgets")
    text = _refusal(client, alpha, "request_review", {"pr": PR, "acceptance": ["x"]})
    assert "acme/widgets#7" in text and "fork mallory/widgets" in text
    monkeypatch.setattr(outside_review, "fetch_head_repo", lambda db, pid, o, r, n: None)
    text = _refusal(client, alpha, "request_review", {"pr": PR, "acceptance": ["x"]})
    assert "fork that no longer exists" in text


def test_the_requesting_credential_cannot_sign_off(client, auth, alpha):
    out = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    from app.db import SessionLocal
    from app.models import Item

    s = SessionLocal()
    try:
        assert s.get(Item, out["id"]).built_by == "key:k"
    finally:
        s.close()
    text = _refusal(client, alpha, "sign_off", {
        "id": out["id"], "evidence": [{"kind": "test", "detail": "it adds a — test_a passed"}]})
    assert "cannot sign it off" in text or "self-review" in text


def test_the_reply_says_whether_a_reviewer_is_running(client, auth, alpha):
    out = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    assert out["reviewer"]["running"] is False
    assert "no reviewer is running" in out["reviewer"]["detail"]
    other = client.post("/api/api-keys", json={"name": "rev", "project_id": "alpha"},
                        headers=auth).json()["plaintext"]
    agent = _mcp(client, other, "register_agent", {"role_hint": "worker"})
    again = _mcp(client, alpha, "request_review", {"pr": PR, "acceptance": ["it adds a"]})
    assert again["reviewer"]["running"] is True and again["reviewer"]["agent"] == agent["agent_id"]


def test_bad_address_refused():
    with pytest.raises(Exception):
        outside_review.parse_pr("https://example.com/x")
