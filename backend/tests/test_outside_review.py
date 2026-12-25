import json

import pytest

from app.services import outside_review

PR = "https://github.com/acme/widgets/pull/7"


def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": name, "arguments": args}},
                    headers={"X-API-Key": key})
    return json.loads(r.json()["result"]["content"][0]["text"])


def test_request_review_files_one_item_in_review(client, auth, monkeypatch):
    monkeypatch.setattr(outside_review, "fetch_changed_files",
                        lambda db, pid, o, r, n: ["src/a.py", "tests/test_a.py"])
    client.post("/api/projects", json={"name": "Alpha"}, headers=auth)
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "alpha"},
                      headers=auth).json()["plaintext"]
    out = _mcp(client, key, "request_review",
               {"pr": PR, "acceptance": ["it adds a", "tests pass"]})
    assert out["status"] == "review"
    got = [i for i in client.get("/api/items?project_id=alpha", headers=auth).json()
           if i["id"] == out["id"]]
    assert len(got) == 1
    d = client.get(f"/api/items/{out['id']}", headers=auth).json()
    assert d["pr"]["url"] == PR and d["pr"]["files"] == ["src/a.py", "tests/test_a.py"]
    assert "- tests pass" in d["description"]


def test_bad_address_and_no_acceptance_refused():
    with pytest.raises(Exception):
        outside_review.parse_pr("https://example.com/x")
    with pytest.raises(Exception):
        outside_review.request_review(None, project_id="core", pr=PR, acceptance=[],
                                      fetch=lambda *a: [])
