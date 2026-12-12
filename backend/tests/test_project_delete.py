"""DELETE /api/projects/{id} (GRPH-2421): a person deletes a project and what it holds."""
import pytest

SEED_PW = "graphban"


@pytest.fixture()
def walk(client, auth):
    r = client.post("/api/projects", json={"name": "Doomed"}, headers=auth)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = client.post("/api/items", json={"title": "step", "project_id": pid, "status": "next",
                                        "touchpoints": ["a.py"]}, headers=auth)
    assert r.status_code == 201, r.text
    return {"pid": pid, "item": r.json()["id"]}


def test_owner_deletes_project_and_its_items(client, auth, walk):
    r = client.delete(f"/api/projects/{walk['pid']}", headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True
    assert client.get(f"/api/projects/{walk['pid']}/counts", headers=auth).status_code in (403, 404)
    assert walk["pid"] not in [p["id"] for p in
                               client.get("/api/projects?include_archived=true", headers=auth).json()]
    assert client.get(f"/api/items/{walk['item']}", headers=auth).status_code == 404


def test_api_key_cannot_delete(client, auth, walk):
    r = client.post("/api/api-keys", json={"name": "agent", "scopes": ["read", "write"]}, headers=auth)
    key = r.json()["plaintext"]
    r = client.delete(f"/api/projects/{walk['pid']}", headers={"X-API-Key": key})
    assert r.status_code == 403
    assert client.get("/api/projects", headers=auth).status_code == 200
    assert walk["pid"] in [p["id"] for p in client.get("/api/projects", headers=auth).json()]


def test_unknown_project_is_404(client, auth):
    assert client.delete("/api/projects/nope", headers=auth).status_code == 404
