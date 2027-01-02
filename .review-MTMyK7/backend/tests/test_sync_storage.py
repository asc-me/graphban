"""GRPH-1320: sync storage on Specs — folder path, blob directory, index; row sync states."""
import hashlib
import os

from app.config import settings
from app.db import SessionLocal
from app.models import Prd
from app.services import documents as docs_svc
from app.services import drive_sync
from app.services import prds as prd_svc

URL = "/api/platform/sync-storage"


def _project(client, auth):
    client.post("/api/projects", json={"name": "Sync"}, headers=auth)  # id: sync


def _prd(title, body, status=None):
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title=title, project_id="sync", body=body)
    if status:
        db.get(Prd, prd.id).status = status
        db.commit()
    pid = prd.id
    db.close()
    return pid


def _configure(client, auth, folder, blobs=None):
    body = {"folder_path": str(folder)}
    if blobs is not None:
        body["blob_dir"] = str(blobs)
    r = client.put(f"{URL}?project_id=sync", json=body, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def _rows(out):
    return {r["prd_id"]: r for r in out["rows"]}


def test_three_facts_and_rows_after_configuring(client, auth, tmp_path):
    _project(client, auth)
    pid = _prd("One", "# One\n\nbody\n")
    (tmp_path / "blobs").mkdir()
    out = _configure(client, auth, tmp_path, tmp_path / "blobs")
    assert out["folder"]["ok"] and out["folder"]["configured"]
    assert out["folder"]["path"] == str(tmp_path)
    assert out["folder"]["project_path"] == str(tmp_path / "sync")
    assert out["blob_dir"]["ok"] and out["blob_dir"]["path"] == str(tmp_path / "blobs")
    assert out["index"]["available"] is True and out["index"]["reason"] == ""
    assert _rows(out)[pid]["sync_state"] == "not_exported"
    # A GET is a read: nothing was written into the folder.
    assert not (tmp_path / "sync").exists()


def test_relative_path_is_refused(client, auth):
    _project(client, auth)
    r = client.put(f"{URL}?project_id=sync", json={"folder_path": "relative/dir"}, headers=auth)
    assert r.status_code == 422 and "absolute" in r.text


def test_unreadable_folder_is_a_failure_on_that_fact_and_keeps_rows(client, auth, tmp_path):
    _project(client, auth)
    pid = _prd("Kept", "# Kept\n\nbody\n")
    missing = tmp_path / "not-mounted"
    out = _configure(client, auth, missing)
    # Saved anyway, shown as a failure on the folder fact only.
    assert out["folder"]["path"] == str(missing)
    assert out["folder"]["ok"] is False and "does not exist" in out["folder"]["error"]
    assert out["index"]["available"] is True
    assert _rows(out)[pid]["sync_state"] == "unknown"
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()
    assert ran["run"] is None and ran["last_run"]["export_status"] == "not_run"
    assert str(missing) in ran["last_run"]["error"]
    assert _rows(ran)[pid]["title"] == "Kept"
    assert not missing.exists()


def _blob_fact(client, auth):
    r = client.get(f"{URL}?project_id=sync", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["blob_dir"]


def test_default_blob_directory_not_created_yet_is_not_a_failure(client, auth, tmp_path,
                                                                 monkeypatch):
    """GRPH-3155: a healthy box that has stored no file has no default blob directory."""
    monkeypatch.setattr(settings, "sync_dir", str(tmp_path))
    _project(client, auth)
    assert _blob_fact(client, auth) == {
        "path": str(tmp_path / "blobs"), "configured": False, "ok": True, "writable": True,
        "error": "", "created_on_first_store": True}
    assert not (tmp_path / "blobs").exists()  # the read created nothing

    # What the fact promises: the first stored file creates it, and the fact then says readable.
    db = SessionLocal()
    docs_svc.put_blob(db, project_id="sync", kind="canvas", data=b"first", mime="image/png",
                      set_id="S1", screen="home")
    db.close()
    fact = _blob_fact(client, auth)
    assert fact["ok"] is True and fact["created_on_first_store"] is False


def test_configured_blob_directory_that_is_missing_is_a_failure(client, auth, tmp_path,
                                                                monkeypatch):
    monkeypatch.setattr(settings, "sync_dir", str(tmp_path))
    _project(client, auth)
    # Its parent is writable, and it is even the default's own path: configured is what decides.
    fact = _configure(client, auth, tmp_path, tmp_path / "blobs")["blob_dir"]
    assert fact["configured"] is True and fact["ok"] is False
    assert fact["error"] == "does not exist on this box"
    assert fact["created_on_first_store"] is False


def test_default_blob_directory_the_box_cannot_create_is_a_failure(client, auth, tmp_path,
                                                                   monkeypatch):
    monkeypatch.setattr(settings, "sync_dir", str(tmp_path))
    _project(client, auth)
    real = os.access  # patched, not chmod: root passes every permission bit
    monkeypatch.setattr(os, "access", lambda p, mode, **kw: (
        not (str(p) == str(tmp_path) and mode & os.W_OK) and real(p, mode, **kw)))
    fact = _blob_fact(client, auth)
    assert fact["ok"] is False and fact["created_on_first_store"] is False
    assert fact["error"] == (
        f"does not exist on this box, and the box cannot create it in {tmp_path}")

    # A parent that is not there at all is the same failure.
    monkeypatch.setattr(settings, "sync_dir", str(tmp_path / "gone"))
    assert _blob_fact(client, auth)["ok"] is False


def test_run_exports_then_in_sync_and_approved_file_edit_is_a_conflict(client, auth, tmp_path):
    _project(client, auth)
    pid = _prd("Gov", "# Gov\n\noriginal\n")
    _configure(client, auth, tmp_path)
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()
    assert pid in ran["run"]["exported"] and ran["last_run"]["export_status"] == "ok"
    assert ran["last_run"]["at"].endswith("+00:00")  # an instant, not a local wall time
    assert _rows(ran)[pid]["sync_state"] == "in_sync"

    db = SessionLocal()
    db.get(Prd, pid).status = "approved"
    db.commit()
    db.close()
    fp = next((tmp_path / "sync" / "PRDs").glob("*.md"))
    fp.write_text(fp.read_text().replace("original", "folder edit"))

    out = client.get(f"{URL}?project_id=sync", headers=auth).json()
    assert _rows(out)[pid]["sync_state"] == "conflict"
    (c,) = out["report"]["conflict_details"]
    assert c["prd_id"] == pid and c["ledger_hash"] != c["file_hash"]
    assert "folder edit" not in str(out) and "original" not in str(c)

    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()
    assert ran["run"]["conflicts"] == [pid] and ran["run"]["updated_db"] == []
    db = SessionLocal()
    assert "original" in db.get(Prd, pid).body
    db.close()


def test_corrupt_file_is_a_read_failure_not_a_conflict_or_blank(client, auth, tmp_path):
    _project(client, auth)
    pid = _prd("Bytes", "# Bytes\n\nthe ledger body\n")
    _configure(client, auth, tmp_path)
    client.post(f"{URL}/run?project_id=sync", headers=auth)
    fp = next((tmp_path / "sync" / "PRDs").glob("*.md"))
    corrupt = b"\xff\xfe\x00garbage\x80"
    fp.write_bytes(corrupt)
    stray = tmp_path / "sync" / "PRDs" / "stray.md"
    stray.write_bytes(b"\xc3\x28 not utf-8")

    out = client.get(f"{URL}?project_id=sync", headers=auth).json()
    row = _rows(out)[pid]
    assert row["sync_state"] == "read_failed" and "UTF-8" in row["error"]
    assert out["report"]["conflicts"] == []
    names = {f["file_name"]: f for f in out["report"]["read_failures"]}
    assert names[fp.name]["prd_id"] == pid and names["stray.md"]["prd_id"] is None

    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()
    assert ran["run"]["conflicts"] == [] and ran["run"]["imported"] == []
    assert ran["run"]["exported"] == [] and ran["run"]["updated_file"] == []
    assert fp.read_bytes() == corrupt  # not exported over
    db = SessionLocal()
    assert db.get(Prd, pid).body == "# Bytes\n\nthe ledger body\n"  # not blanked
    assert db.query(Prd).filter(Prd.project_id == "sync").count() == 1  # stray not imported
    db.close()


def test_empty_body_whose_hash_matches_is_in_sync(client, auth, tmp_path):
    _project(client, auth)
    pid = _prd("Empty", "")
    _configure(client, auth, tmp_path)
    client.post(f"{URL}/run?project_id=sync", headers=auth)
    out = client.get(f"{URL}?project_id=sync", headers=auth).json()
    assert _rows(out)[pid]["sync_state"] == "in_sync"
    assert out["report"]["read_failures"] == [] and out["report"]["conflicts"] == []


def test_failed_export_does_not_roll_the_ledger_back(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    pid = _prd("Fail", "# Fail\n\nbody\n")
    _configure(client, auth, tmp_path)

    def broken(self, path, data, if_hash=None):
        raise OSError("drive offline")

    monkeypatch.setattr(drive_sync.LocalFolderBackend, "put", broken)
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()
    assert ran["run"]["export_status"] == "failed" and ran["run"]["conflicts"] == []
    assert ran["last_run"]["export_status"] == "failed"
    assert _rows(ran)[pid]["sync_state"] == "not_exported"
    db = SessionLocal()
    assert db.get(Prd, pid).body == "# Fail\n\nbody\n"
    db.close()


def test_blob_directory_is_where_bytes_are_stored(client, auth, tmp_path):
    _project(client, auth)
    blobs = tmp_path / "my-blobs"
    blobs.mkdir()
    _configure(client, auth, tmp_path, blobs)
    data = b"\x89PNG canvas bytes"
    db = SessionLocal()
    docs_svc.put_blob(db, project_id="sync", kind="canvas", data=data, mime="image/png",
                      set_id="S1", screen="home")
    key = hashlib.sha256(data).hexdigest()
    assert (blobs / key[:2] / key).read_bytes() == data
    db.close()


def test_hosted_box_refuses_paths(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    monkeypatch.setattr(settings, "hosted_mode", True)
    r = client.put(f"{URL}?project_id=sync", json={"folder_path": str(tmp_path)}, headers=auth)
    assert r.status_code in (400, 403, 404)  # authz answers first; then the hosted refusal
    monkeypatch.setattr(settings, "hosted_mode", False)
    out = client.get(f"{URL}?project_id=sync", headers=auth).json()
    assert out["folder"]["configured"] is False  # nothing was saved


def test_hosted_refusal_after_authz(client, auth, tmp_path, monkeypatch):
    from app.routers import platform as platform_router

    _project(client, auth)
    monkeypatch.setattr(platform_router.settings, "hosted_mode", False)
    monkeypatch.setattr(platform_router, "_require_self_hosted_box",
                        lambda: (_ for _ in ()).throw(platform_router.HTTPException(400, "self-hosted")))
    r = client.put(f"{URL}?project_id=sync", json={"folder_path": str(tmp_path)}, headers=auth)
    assert r.status_code == 400 and "self-hosted" in r.text


# ---- publish destination (GRPH-1761) -------------------------------------------------------

DEST = "/api/sync/destination"


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = {} if body is None else body

    def json(self):
        return self._body


def _login(client, email):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _org(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "hosted_mode", True)
    org = client.post("/api/orgs", json={"name": "Acme"}, headers=auth).json()
    return org


def _seat(org_id, user_id, role):
    from app.models import OrgMembership

    db = SessionLocal()
    db.add(OrgMembership(org_id=org_id, user_id=user_id, role=role))
    db.commit()
    db.close()


def _fact(client, auth, project_id="core"):
    r = client.get(f"{URL}?project_id={project_id}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["destination"]


def test_org_admin_saves_url_and_branch_and_a_linked_box_shows_them(client, auth, monkeypatch):
    org = _org(client, auth, monkeypatch)
    r = client.patch(f"/api/orgs/{org['id']}/destination",
                     json={"url": "github.com/acme/app", "branch": "policy"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "configured"
    assert r.json()["url"] == "github.com/acme/app" and r.json()["branch"] == "policy"

    monkeypatch.setattr(settings, "hosted_mode", False)
    assert client.post("/api/sync/link",
                       json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"},
                       headers=auth).status_code == 200

    def fetch(url, key):
        assert key == "gb_sk_x" and url.startswith("https://cloud.example")
        return _Resp(200, {"url": "github.com/acme/app", "branch": "policy"})

    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination", fetch)
    pulled = client.post(f"{DEST}/pull", headers=auth)
    assert pulled.status_code == 200, pulled.text
    body = pulled.json()
    assert body["url"] == "github.com/acme/app" and body["branch"] == "policy"
    assert body["source"] == "org" and body["state"] == "configured"
    shown = _fact(client, auth)
    assert shown["url"] == "github.com/acme/app" and shown["branch"] == "policy"


def test_member_and_viewer_can_read_and_cannot_save(client, auth, monkeypatch):
    org = _org(client, auth, monkeypatch)
    client.patch(f"/api/orgs/{org['id']}/destination",
                 json={"url": "github.com/acme/app", "branch": "policy"}, headers=auth)
    _seat(org["id"], "u2", "member")
    _seat(org["id"], "u4", "viewer")
    dana = _login(client, "dana@ascme-labs.com")
    kate = _login(client, "kate@ascme-labs.com")
    for headers in (dana, kate):
        seen = client.get(f"/api/orgs/{org['id']}/destination", headers=headers)
        assert seen.status_code == 200, seen.text
        assert seen.json()["url"] == "github.com/acme/app"
        refused = client.patch(f"/api/orgs/{org['id']}/destination",
                               json={"url": "github.com/other/app", "branch": "elsewhere"},
                               headers=headers)
        assert refused.status_code == 403, refused.text
    stored = client.get(f"/api/orgs/{org['id']}/destination", headers=auth).json()
    assert stored["url"] == "github.com/acme/app" and stored["branch"] == "policy"


def test_unlinked_admin_saves_a_path_and_a_second_project_reads_it(client, auth, tmp_path):
    other = client.post("/api/projects", json={"name": "Other Box"}, headers=auth).json()["id"]
    r = client.put(DEST, json={"path": str(tmp_path), "branch": "policy"}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "configured" and r.json()["source"] == "local"
    assert r.json()["path"] == str(tmp_path) and r.json()["branch"] == "policy"
    first = _fact(client, auth, "core")
    second = _fact(client, auth, other)
    assert first["path"] == second["path"] == str(tmp_path)
    assert first["branch"] == second["branch"] == "policy"


def test_empty_field_is_unconfigured_and_no_commit_is_attempted(client, auth, tmp_path, monkeypatch):
    import subprocess

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))
    r = client.put(DEST, json={"path": str(tmp_path), "branch": ""}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "unconfigured"
    from app.services import sync_storage
    db = SessionLocal()
    assert sync_storage.publish_target(db) is None
    db.close()
    assert calls == []


def test_linking_keeps_the_old_path_as_previous_and_publishes_the_remote(client, auth, tmp_path,
                                                                        monkeypatch):
    client.put(DEST, json={"path": str(tmp_path), "branch": "local"}, headers=auth)
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    # The link itself turned publishing off, before any pull.
    assert _fact(client, auth)["publishing"] is False

    def fetch(url, key):
        return _Resp(200, {"url": "github.com/acme/app", "branch": "policy"})

    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination", fetch)
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["previous"]["path"] == str(tmp_path)
    assert body["path"] == "" and body["url"] == "github.com/acme/app"
    assert body["publishing"] is False
    from app.services import sync_storage
    db = SessionLocal()
    target = sync_storage.publish_target(db)
    db.close()
    assert target == {"kind": "remote", "url": "github.com/acme/app", "branch": "policy"}
    assert str(tmp_path) not in target.values()


def test_unlinking_clears_the_org_pair_and_does_not_restore_the_path(client, auth, tmp_path,
                                                                    monkeypatch):
    client.put(DEST, json={"path": str(tmp_path), "branch": "local"}, headers=auth)
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(200, {"url": "github.com/acme/app", "branch": "policy"}))
    client.post(f"{DEST}/pull", headers=auth)
    assert client.delete("/api/sync/link", headers=auth).status_code == 200
    body = _fact(client, auth)
    assert body["url"] == "" and body["branch"] == ""
    assert body["state"] == "unconfigured"
    assert body["path"] == ""  # the previous path is not put back
    assert body["previous"]["path"] == str(tmp_path)
    assert body["publishing"] is False
    from app.services import sync_storage
    db = SessionLocal()
    assert sync_storage.publish_target(db) is None
    db.close()


def test_a_url_equal_to_a_project_code_remote_is_allowed_and_reported(client, auth, monkeypatch):
    from app.models import Project

    org = _org(client, auth, monkeypatch)
    db = SessionLocal()
    db.get(Project, "core").repo_url = "github.com/acme/app"
    db.get(Project, "core").org_id = org["id"]
    db.commit()
    db.close()
    saved = client.patch(f"/api/orgs/{org['id']}/destination",
                         json={"url": "github.com/acme/app", "branch": "policy"}, headers=auth)
    assert saved.status_code == 200, saved.text
    match = saved.json()["code_remote_match"]
    assert match["checked"] is True
    assert {"project_id": "core", "repo_url": "github.com/acme/app"} in match["projects"]

    monkeypatch.setattr(settings, "hosted_mode", False)
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(200, {"url": "github.com/acme/app", "branch": "policy"}))
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["code_remote_match"]["checked"] is True
    assert {"project_id": "core", "repo_url": "github.com/acme/app"} in body["code_remote_match"]["projects"]


def test_org_branch_change_turns_publishing_off_and_does_not_touch_git(client, auth, monkeypatch):
    import subprocess

    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    org = _org(client, auth, monkeypatch)
    client.patch(f"/api/orgs/{org['id']}/destination",
                 json={"url": "github.com/acme/app", "branch": "policy"}, headers=auth)
    monkeypatch.setattr(settings, "hosted_mode", False)
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    row.destination_source = "org"
    row.received_url = "github.com/acme/app"
    row.received_branch = "policy"
    row.publish_enabled = True
    db.commit()
    db.close()
    monkeypatch.setattr(settings, "hosted_mode", True)
    changed = client.patch(f"/api/orgs/{org['id']}/destination",
                           json={"branch": "policy-2026"}, headers=auth)
    assert changed.status_code == 200 and changed.json()["branch"] == "policy-2026"
    monkeypatch.setattr(settings, "hosted_mode", False)

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a))

    def fetch(url, key):
        from app.models import Organization
        s = SessionLocal()
        try:
            saved = s.get(Organization, org["id"])
            return _Resp(200, {"url": saved.publish_repo_url, "branch": saved.publish_branch})
        finally:
            s.close()

    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination", fetch)
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["branch"] == "policy-2026" and body["url"] == "github.com/acme/app"
    assert body["publishing"] is False
    assert calls == []


def test_a_pull_with_no_answer_leaves_the_destination_and_publishing(client, auth, monkeypatch):
    import httpx

    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    row.destination_source = "org"
    row.received_url = "github.com/acme/app"
    row.received_branch = "policy"
    row.publish_enabled = True
    db.commit()
    db.close()

    def fetch(url, key):
        raise httpx.ConnectError("timed out")

    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination", fetch)
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["url"] == "github.com/acme/app" and body["branch"] == "policy"
    assert body["publishing"] is True
    assert body["pull"]["state"] == "unknown" and "timed out" in body["pull"]["reason"]


def test_a_refused_pull_does_not_clear_the_destination(client, auth, monkeypatch):
    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    row.destination_source = "org"
    row.received_url = "github.com/acme/app"
    row.received_branch = "policy"
    row.publish_enabled = True
    db.commit()
    db.close()
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(404, {"detail": "missing"}))
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["url"] == "github.com/acme/app" and body["branch"] == "policy"
    assert body["publishing"] is True
    assert body["pull"]["state"] == "refused"


def test_the_same_pair_pulled_again_does_not_turn_publishing_off(client, auth, monkeypatch):
    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    row.destination_source = "org"
    row.received_url = "github.com/acme/app"
    row.received_branch = "policy"
    row.publish_enabled = True
    db.commit()
    db.close()
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(200, {"url": "github.com/acme/app", "branch": "policy"}))
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["publishing"] is True
    assert body["pull"]["state"] == "ok"


def test_a_non_admin_sees_the_destination_and_cannot_save(client, auth, tmp_path):
    # Kate is a project member, not a box admin (Dana is: the operator made her admin of core).
    client.put(DEST, json={"path": str(tmp_path), "branch": "policy"}, headers=auth)
    kate = _login(client, "kate@ascme-labs.com")
    seen = client.get(f"{URL}?project_id=core", headers=kate)
    assert seen.status_code == 200, seen.text
    assert seen.json()["destination"]["path"] == str(tmp_path)
    assert seen.json()["destination"]["editable"] is False
    refused = client.put(DEST, json={"path": "/tmp/elsewhere", "branch": "nope"}, headers=kate)
    assert refused.status_code == 403
    assert _fact(client, auth)["path"] == str(tmp_path)
    assert _fact(client, auth)["branch"] == "policy"


def test_a_linked_box_cannot_save_a_local_destination(client, auth, tmp_path):
    client.put(DEST, json={"path": str(tmp_path), "branch": "policy"}, headers=auth)
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    refused = client.put(DEST, json={"path": "/tmp/elsewhere", "branch": "nope"}, headers=auth)
    assert refused.status_code == 403
    assert "the org admin owns the destination" in refused.text
    assert refused.json()["rule_id"] == "sync.destination_owned_by_org"
    body = _fact(client, auth)
    assert body["path"] == str(tmp_path) and body["branch"] == "policy"
    assert body["editable"] is False


def test_cloud_destination_is_the_org_pair_for_a_sync_key(client, auth, monkeypatch):
    from app.models import Project

    org = _org(client, auth, monkeypatch)
    client.patch(f"/api/orgs/{org['id']}/destination",
                 json={"url": "github.com/acme/app", "branch": "policy"}, headers=auth)
    db = SessionLocal()
    db.get(Project, "core").org_id = org["id"]
    db.commit()
    db.close()
    monkeypatch.setattr(settings, "hosted_mode", False)
    key = client.post("/api/api-keys",
                      json={"name": "box", "scopes": ["sync"], "project_id": "core"},
                      headers=auth).json()["plaintext"]
    got = client.get(DEST, headers={"X-API-Key": key})
    assert got.status_code == 200, got.text
    assert got.json() == {"url": "github.com/acme/app", "branch": "policy"}


def test_a_server_error_is_unknown_and_leaves_the_pair(client, auth, monkeypatch):
    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    row.destination_source = "org"
    row.received_url = "github.com/acme/app"
    row.received_branch = "policy"
    row.publish_enabled = True
    db.commit()
    db.close()
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(503, {}))
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["url"] == "github.com/acme/app" and body["publishing"] is True
    assert body["pull"]["state"] == "unknown" and body["pull"]["reason"]


# ---- opt in (GRPH-1762) ---------------------------------------------------------------------

PUB = f"{URL}/publishing"
CRED = f"{URL}/credential"
SECRET = "ghp_s3cr3t-token-bytes-0123456789"


def _pushes(monkeypatch, outcome=None):
    calls = []

    def push(db):
        calls.append(1)
        return outcome if outcome is not None else {"result": "published", "reason": ""}

    monkeypatch.setattr("app.services.sync_storage._push_now", push)
    return calls


def _credential_file(tmp_path):
    f = tmp_path / "deploy-key"
    f.write_text(SECRET + "\n")
    return f


def _ready(client, auth, tmp_path, *, branch="policy"):
    """A local destination and a credential file, both saved by the box admin."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    r = client.put(DEST, json={"path": str(repo), "branch": branch}, headers=auth)
    assert r.status_code == 200, r.text
    cred = _credential_file(tmp_path)
    r = client.put(CRED, json={"path": str(cred)}, headers=auth)
    assert r.status_code == 200, r.text
    return cred


def _row():
    from app.models import SyncStorageConfig
    from app.services.sync_storage import SINGLETON_ID

    db = SessionLocal()
    row = db.get(SyncStorageConfig, SINGLETON_ID)
    out = {"publish_enabled": row.publish_enabled, "credential_mode": row.credential_mode,
           "credential_path": row.credential_path}
    db.close()
    return out


def test_a_new_deployment_has_publishing_off_and_no_commit_runs(client, auth, monkeypatch):
    import subprocess

    runs = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: runs.append(a))
    calls = _pushes(monkeypatch)
    fact = _fact(client, auth)
    assert fact["publishing"] is False
    assert fact["credential"] == {"set": False}
    assert calls == [] and runs == []


def test_box_admin_turns_it_on_and_one_push_of_the_earned_set_runs(client, auth, tmp_path,
                                                                    monkeypatch):
    cred = _ready(client, auth, tmp_path)
    calls = _pushes(monkeypatch)
    r = client.put(PUB, json={"enabled": True}, headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["publishing"] is True and body["credential"] == {"set": True}
    assert body["push"] == {"result": "published", "reason": ""}
    assert calls == [1]
    # Already on: turning it on again pushes nothing more.
    again = client.put(PUB, json={"enabled": True}, headers=auth)
    assert again.status_code == 200 and again.json()["push"] is None
    assert calls == [1]
    # The destination fact says only whether a credential is set. The path is shown to the
    # box admin in the publication fact alone (GRPH-1765); the bytes never are.
    shown = client.get(f"{URL}?project_id=core", headers=auth).json()
    assert SECRET not in str(shown)
    assert shown["publication"]["credential"].pop("path") == str(cred)
    assert str(cred) not in str(shown)


def test_the_git_credential_counts_as_set(client, auth, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    client.put(DEST, json={"path": str(repo), "branch": "policy"}, headers=auth)
    r = client.put(CRED, json={"path": ""}, headers=auth)
    assert r.status_code == 200 and r.json()["credential"] == {"set": True}
    calls = _pushes(monkeypatch)
    assert client.put(PUB, json={"enabled": True}, headers=auth).status_code == 200
    assert calls == [1]
    cleared = client.put(CRED, json={"path": None}, headers=auth)
    assert cleared.json()["credential"] == {"set": False}


def test_an_org_admin_cannot_turn_it_on(client, auth, tmp_path, monkeypatch):
    org = _org(client, auth, monkeypatch)
    monkeypatch.setattr(settings, "hosted_mode", False)
    _ready(client, auth, tmp_path)
    _seat(org["id"], "u4", "admin")  # Kate: an org admin, not an admin of this box
    kate = _login(client, "kate@ascme-labs.com")
    calls = _pushes(monkeypatch)
    seen = client.get(f"{URL}?project_id=core", headers=kate)
    assert seen.status_code == 200 and seen.json()["destination"]["publishing"] is False
    refused = client.put(PUB, json={"enabled": True}, headers=kate)
    assert refused.status_code == 403, refused.text
    assert refused.json()["rule_id"] == "sync.publishing_needs_box_admin"
    assert client.put(CRED, json={"path": ""}, headers=kate).status_code == 403
    assert _row()["publish_enabled"] is False and calls == []


def test_a_blank_branch_is_refused_and_named(client, auth, tmp_path, monkeypatch):
    _ready(client, auth, tmp_path, branch="")
    calls = _pushes(monkeypatch)
    r = client.put(PUB, json={"enabled": True}, headers=auth)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["field"] == "branch" and "branch" in r.json()["detail"]["message"]
    assert _row()["publish_enabled"] is False and calls == []


def test_no_credential_is_refused_and_named(client, auth, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    client.put(DEST, json={"path": str(repo), "branch": "policy"}, headers=auth)
    calls = _pushes(monkeypatch)
    r = client.put(PUB, json={"enabled": True}, headers=auth)
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["field"] == "credential"
    assert "credential" in r.json()["detail"]["message"]
    assert _row()["publish_enabled"] is False and calls == []


def test_a_publish_error_omits_the_credential_path_and_bytes(client, auth, tmp_path, monkeypatch):
    cred = _ready(client, auth, tmp_path)
    leak = f"fatal: could not read {cred}: key {SECRET} rejected by remote"
    _pushes(monkeypatch, {"result": "rejected", "reason": leak})
    body = client.put(PUB, json={"enabled": True}, headers=auth).json()
    assert body["push"]["result"] == "rejected"
    assert str(cred) not in body["push"]["reason"] and SECRET not in body["push"]["reason"]
    assert "rejected by remote" in body["push"]["reason"]

    def boom(db):
        raise RuntimeError(f"git push failed using {cred} ({SECRET})")

    client.put(PUB, json={"enabled": False}, headers=auth)
    monkeypatch.setattr("app.services.sync_storage._push_now", boom)
    raised = client.put(PUB, json={"enabled": True}, headers=auth)
    assert raised.status_code == 200, raised.text
    text = raised.text
    assert str(cred) not in text and SECRET not in text
    assert raised.json()["push"]["result"] == "failed"


def test_turning_publishing_on_with_nothing_earned_writes_no_commit(client, auth, tmp_path):
    cred = _ready(client, auth, tmp_path)
    body = client.put(PUB, json={"enabled": True}, headers=auth).json()
    assert body["push"]["result"] == "nothing_earned"
    assert SECRET not in str(body["push"]) and str(cred) not in str(body["push"])
    repo = tmp_path / "repo"
    assert not (repo / "HEAD").exists() and not (repo / ".git").exists()
    shown = client.get(f"{URL}?project_id=core", headers=auth).json()
    assert shown["publication"]["last"]["result"] == "nothing_earned"
    assert shown["publication"]["last_published"] is None
    assert SECRET not in shown["publication"]["last"]["reason"]


def test_an_org_branch_change_turns_it_off_and_keeps_the_credential(client, auth, tmp_path,
                                                                     monkeypatch):
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    pair = {"url": "github.com/acme/app", "branch": "policy"}
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(200, dict(pair)))
    assert client.post(f"{DEST}/pull", headers=auth).json()["state"] == "configured"
    cred = _credential_file(tmp_path)
    client.put(CRED, json={"path": str(cred)}, headers=auth)
    _pushes(monkeypatch)
    assert client.put(PUB, json={"enabled": True}, headers=auth).json()["publishing"] is True

    pair["branch"] = "policy-2026"
    body = client.post(f"{DEST}/pull", headers=auth).json()
    assert body["branch"] == "policy-2026" and body["publishing"] is False
    assert body["credential"] == {"set": True}
    row = _row()
    assert row["publish_enabled"] is False
    assert row["credential_mode"] == "file" and row["credential_path"] == str(cred)


# ---- publish facts (GRPH-1765) ----------------------------------------------------------------


def _pub(client, auth, project_id="core"):
    r = client.get(f"{URL}?project_id={project_id}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["publication"]


def _push_once(client, auth, monkeypatch, outcome):
    """Turn publishing off then on, so exactly one push runs and answers `outcome`."""
    client.put(PUB, json={"enabled": False}, headers=auth)
    calls = _pushes(monkeypatch, outcome)
    r = client.put(PUB, json={"enabled": True}, headers=auth)
    assert r.status_code == 200, r.text
    assert calls == [1]
    return _pub(client, auth)


def test_publication_unconfigured_names_the_empty_field_and_is_not_run(client, auth):
    pub = _pub(client, auth)
    assert pub["destination"]["state"] == "unconfigured"
    assert pub["destination"]["missing"] == "path"
    assert pub["last"]["result"] == "not_run"
    assert pub["last_published"] is None
    assert pub["publishing"]["on"] is False


def test_publication_names_a_blank_branch(client, auth, tmp_path):
    client.put(DEST, json={"path": str(tmp_path), "branch": ""}, headers=auth)
    assert _pub(client, auth)["destination"]["missing"] == "branch"


def test_not_run_from_an_absent_push_leaves_the_last_result_not_run(client, auth, tmp_path, monkeypatch):
    # `not_run` is "no push finished", including a deployment whose push module did not
    # load. It is not stored, so the panel keeps showing not_run rather than a result.
    _ready(client, auth, tmp_path)
    _pushes(monkeypatch, {"result": "not_run", "reason": "this deployment has no push yet"})
    client.put(PUB, json={"enabled": True}, headers=auth)
    pub = _pub(client, auth)
    assert pub["publishing"]["on"] is True
    assert pub["last"]["result"] == "not_run" and pub["last_published"] is None


def test_nothing_earned_is_not_a_published_commit(client, auth, tmp_path, monkeypatch):
    _ready(client, auth, tmp_path)
    pub = _push_once(client, auth, monkeypatch, {"result": "nothing_earned", "reason": ""})
    assert pub["last"]["result"] == "nothing_earned"
    assert pub["last_published"] is None


def test_a_successful_push_shows_remote_branch_and_commit(client, auth, tmp_path, monkeypatch):
    _ready(client, auth, tmp_path)
    pub = _push_once(client, auth, monkeypatch,
                     {"result": "published", "reason": "", "commit": "abc123"})
    assert pub["last"]["result"] == "published"
    assert pub["last_published"]["commit"] == "abc123"
    assert pub["last_published"]["remote"] == str(tmp_path / "repo")
    assert pub["last_published"]["branch"] == "policy"
    assert pub["last_published"]["at"]


def test_credential_failures_are_three_facts_and_keep_the_last_commit(client, auth, tmp_path,
                                                                      monkeypatch):
    cred = _ready(client, auth, tmp_path)
    _push_once(client, auth, monkeypatch, {"result": "published", "commit": "c0ffee"})
    seen = {}
    for word in ("no_credential", "rejected", "unknown"):
        pub = _push_once(client, auth, monkeypatch,
                         {"result": word, "reason": f"{word} via {cred}: {SECRET}"})
        seen[word] = pub["last"]["result"]
        assert str(cred) not in pub["last"]["reason"] and SECRET not in pub["last"]["reason"]
        assert pub["last"]["reason"].startswith(word)
        assert pub["last_published"]["commit"] == "c0ffee"
    assert seen == {"no_credential": "no_credential", "rejected": "rejected", "unknown": "unknown"}
    whole = client.get(f"{URL}?project_id=core", headers=auth).text
    assert SECRET not in whole


def test_rules_unknown_names_the_reason_and_keeps_the_previous_commit(client, auth, tmp_path,
                                                                     monkeypatch):
    _ready(client, auth, tmp_path)
    _push_once(client, auth, monkeypatch, {"result": "published", "commit": "1111"})
    pub = _push_once(client, auth, monkeypatch,
                     {"result": "rules_unknown", "reason": "the console answered 503"})
    assert pub["last"] == {**pub["last"], "result": "rules_unknown",
                           "reason": "the console answered 503"}
    assert pub["last_published"]["commit"] == "1111"


def test_a_rejected_push_keeps_the_previous_commit_and_the_baseline(client, auth, tmp_path,
                                                                    monkeypatch):
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title="Policy", project_id="core", body="## Goals\n\nApproved.\n")
    db.get(Prd, prd.id).status = "approved"
    db.commit()
    prd_svc.freeze_baseline(db, db.get(Prd, prd.id))
    before = prd_svc.baseline_of(db, prd.id).body
    pid = prd.id
    db.close()
    _ready(client, auth, tmp_path)
    _push_once(client, auth, monkeypatch, {"result": "published", "commit": "2222"})
    pub = _push_once(client, auth, monkeypatch,
                     {"result": "remote_changed", "reason": "non-fast-forward on policy"})
    assert pub["last"]["result"] == "remote_changed"
    assert pub["last"]["reason"] == "non-fast-forward on policy"
    assert pub["last_published"]["commit"] == "2222"
    db = SessionLocal()
    assert prd_svc.baseline_of(db, pid).body == before
    db.close()


def test_a_push_that_raises_or_answers_an_unknown_word_is_unknown(client, auth, tmp_path,
                                                                  monkeypatch):
    _ready(client, auth, tmp_path)
    pub = _push_once(client, auth, monkeypatch, {"result": "exploded", "reason": "bad"})
    assert pub["last"]["result"] == "unknown" and "exploded" in pub["last"]["reason"]

    def boom(db):
        raise RuntimeError("render blew up")

    client.put(PUB, json={"enabled": False}, headers=auth)
    monkeypatch.setattr("app.services.sync_storage._push_now", boom)
    client.put(PUB, json={"enabled": True}, headers=auth)
    pub = _pub(client, auth)
    assert pub["last"]["result"] == "unknown" and "render blew up" in pub["last"]["reason"]


def test_the_credential_path_is_shown_to_the_box_admin_only(client, auth, tmp_path, monkeypatch):
    cred = _ready(client, auth, tmp_path)
    mine = _pub(client, auth)
    assert mine["credential"]["set"] is True and mine["credential"]["path"] == str(cred)
    assert mine["publishing"]["can_change"] is True
    kate = _login(client, "kate@ascme-labs.com")
    theirs = client.get(f"{URL}?project_id=core", headers=kate)
    assert theirs.status_code == 200
    assert str(cred) not in theirs.text
    fact = theirs.json()["publication"]
    assert fact["credential"]["set"] is True and "path" not in fact["credential"]
    assert fact["publishing"]["can_change"] is False
    assert fact["publishing"]["changed_by"] == "box_admin"


def test_the_previous_destination_after_a_url_change_and_an_unlink(client, auth, monkeypatch):
    client.post("/api/sync/link",
                json={"cloud_url": "https://cloud.example", "api_key": "gb_sk_x"}, headers=auth)
    pair = {"url": "github.com/acme/policy", "branch": "policy"}
    monkeypatch.setattr("app.services.sync_storage.fetch_org_destination",
                        lambda url, key: _Resp(200, dict(pair)))
    client.post(f"{DEST}/pull", headers=auth)
    assert _pub(client, auth)["destination"]["previous"] is None
    pair["url"] = "github.com/acme/policy-2"
    client.post(f"{DEST}/pull", headers=auth)
    prev = _pub(client, auth)["destination"]["previous"]
    assert prev["url"] == "github.com/acme/policy" and prev["branch"] == "policy"
    assert client.delete("/api/sync/link", headers=auth).status_code == 200
    prev = _pub(client, auth)["destination"]["previous"]
    assert prev["url"] == "github.com/acme/policy-2"


def test_the_credential_path_is_never_shown_on_the_console(client, auth, tmp_path, monkeypatch):
    from app.services import sync_storage

    cred = _ready(client, auth, tmp_path)
    db = SessionLocal()
    assert sync_storage.publication_fact(db, box_admin=True)["credential"]["path"] == str(cred)
    monkeypatch.setattr(settings, "hosted_mode", True)
    fact = sync_storage.publication_fact(db, box_admin=True)
    db.close()
    assert fact["credential"]["set"] is True
    assert str(cred) not in str(fact)


# ---- GRPH-3017: sync takes the configured adapter; reads only changed bodies; manifest last ----

import json  # noqa: E402

from app.models import SyncState  # noqa: E402
from app.services import sync_storage  # noqa: E402
from app.spec_store import PrefixedStore, SpecStore, content_hash  # noqa: E402


class MemoryStore(SpecStore):
    """In-memory adapter that counts calls; `fail_on_put=n` raises on the n-th put."""

    name = "memory"

    def __init__(self, fail_on_put: int | None = None):
        self.objects: dict[str, bytes] = {}
        self.gets: list[str] = []
        self.puts: list[str] = []
        self.fail_on_put = fail_on_put

    def list(self, prefix=""):
        return [{"path": p, "hash": content_hash(b), "size": len(b)}
                for p, b in sorted(self.objects.items()) if p.startswith(prefix)]

    def get(self, path):
        self.gets.append(path)
        return self.objects.get(path)

    def put(self, path, data, if_hash=None):
        self.puts.append(path)
        if self.fail_on_put is not None and len(self.puts) == self.fail_on_put:
            raise OSError("store went away")
        self.objects[path] = data
        return content_hash(data)

    def delete(self, path):
        self.objects.pop(path, None)


def _ledger():
    db = SessionLocal()
    prds = {p.id: (p.body, p.version, p.status) for p in prd_svc.list_prds(db, project_id="sync")}
    states = db.query(SyncState).count()
    db.close()
    return prds, states


def test_unset_spec_store_reads_a_previous_version_folder_as_in_sync(client, auth, tmp_path,
                                                                      monkeypatch):
    assert settings.spec_store == "local"
    _project(client, auth)
    for i in range(3):
        _prd(f"Old {i}", f"# Old {i}\n\nbody {i}\n")
    _configure(client, auth, tmp_path)
    db = SessionLocal()
    drive_sync.sync(db, "sync", root_dir=tmp_path / "sync")
    # The previous version recorded no object hash and wrote no manifest.
    for st in db.query(SyncState).all():
        st.object_hash = ""
    db.commit()
    db.close()
    (tmp_path / "sync" / "manifest.json").unlink()
    before = {p.name: p.read_bytes() for p in (tmp_path / "sync" / "PRDs").iterdir()}
    puts = []
    real_put = drive_sync.LocalFolderBackend.put
    monkeypatch.setattr(drive_sync.LocalFolderBackend, "put",
                        lambda self, path, data, if_hash=None: (puts.append(path),
                                                                real_put(self, path, data))[1])
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()["run"]
    assert ran["in_sync"] == 3 and ran["export_status"] == "ok"
    assert ran["exported"] == ran["updated_file"] == ran["updated_db"] == ran["imported"] == []
    assert [p for p in puts if p.startswith("PRDs/")] == []
    assert {p.name: p.read_bytes() for p in (tmp_path / "sync" / "PRDs").iterdir()} == before


def test_run_takes_the_configured_adapter(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    pid = _prd("Remote", "# Remote\n\nbody\n")
    _configure(client, auth, tmp_path)
    mem = MemoryStore()
    monkeypatch.setattr(sync_storage, "configured_store", lambda: mem)
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth).json()["run"]
    assert ran["exported"] == [pid]
    assert any(p.startswith("sync/PRDs/") for p in mem.objects)
    assert "sync/manifest.json" in mem.objects
    assert not (tmp_path / "sync").exists()  # nothing went to the local folder


def test_corrupt_manifest_is_replaced_from_the_ledger_and_not_read(client, auth):
    _project(client, auth)
    a = _prd("Alpha", "# Alpha\n\nbody\n")
    b = _prd("Beta", "# Beta\n\nbody\n")
    mem = MemoryStore()
    mem.objects["manifest.json"] = b'{"documents": [ {"id": "GHOST", not json'
    db = SessionLocal()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["export_status"] == "ok"
    assert "manifest.json" not in mem.gets
    manifest = json.loads(mem.objects["manifest.json"])
    docs = {d["id"]: d for d in manifest["documents"]}
    assert set(docs) == {a, b}
    for d in docs.values():
        assert d["kind"] == "prd" and d["path"] in mem.objects
        assert set(d) == {"id", "key", "kind", "title", "version", "content_hash", "path"}


def test_interrupted_run_keeps_what_it_wrote_and_the_next_run_writes_the_rest(client, auth):
    _project(client, auth)
    for i in range(4):
        _prd(f"Spec {i}", f"# Spec {i}\n\nbody {i}\n")
    ledger_before = _ledger()
    mem = MemoryStore(fail_on_put=3)
    db = SessionLocal()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    written = [p for p in mem.objects if p.startswith("PRDs/")]
    # 1. the two objects written before the failure are kept
    assert sorted(written) == sorted(mem.puts[:2]) and len(written) == 2
    # 2. no manifest lists an absent object: none was written
    assert "manifest.json" not in mem.objects
    # 3. reported failed with a written count of two
    assert rep["export_status"] == "failed" and rep["written"] == 2 and rep["error"]
    # 4. no ledger row changed (PRDs and sync state)
    assert _ledger() == ledger_before
    failed_path = mem.puts[2]
    first_written = set(mem.puts[:2])

    counting = MemoryStore()
    counting.objects = dict(mem.objects)
    db = SessionLocal()
    rep2 = drive_sync.sync(db, "sync", backend=counting)
    db.close()
    assert rep2["export_status"] == "ok"
    prd_puts = counting.puts[:-1]
    assert counting.puts[-1] == "manifest.json"
    assert not first_written & set(prd_puts)
    assert len(prd_puts) == 2 and failed_path in prd_puts
    manifest = json.loads(counting.objects["manifest.json"])
    assert len(manifest["documents"]) == 4
    assert all(d["path"] in counting.objects for d in manifest["documents"])


def test_a_second_run_with_nothing_changed_reads_no_body(client, auth):
    _project(client, auth)
    _prd("Once", "# Once\n\nbody\n")
    _prd("Twice", "# Twice\n\nbody\n")
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    mem.gets.clear()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["in_sync"] == 2 and mem.gets == []


def test_a_changed_object_is_read_and_imported(client, auth):
    _project(client, auth)
    pid = _prd("Draft", "# Draft\n\noriginal\n")
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    path = next(p for p in mem.objects if p.startswith("PRDs/"))
    mem.objects[path] = mem.objects[path].replace(b"original", b"edited in the store")
    mem.gets.clear()
    rep = drive_sync.sync(db, "sync", backend=mem)
    assert mem.gets == [path] and rep["updated_db"] == [pid]
    db.expire_all()
    assert "edited in the store" in db.get(Prd, pid).body
    mem.gets.clear()
    drive_sync.sync(db, "sync", backend=mem)  # the import recorded the new hash
    db.close()
    assert mem.gets == []


def test_prefixed_store_roots_a_project_in_a_shared_store():
    mem = MemoryStore()
    view = PrefixedStore(mem, "proj")
    view.put("PRDs/a.md", b"x")
    assert mem.objects == {"proj/PRDs/a.md": b"x"}
    assert [o["path"] for o in view.list("PRDs/")] == ["PRDs/a.md"]
    assert view.get("PRDs/a.md") == b"x" and view.exists("PRDs/a.md")
    view.delete("PRDs/a.md")
    assert mem.objects == {}


# ---- the store in use (GRPH-3018) ----------------------------------------------------------

def _s3_settings(monkeypatch, **over):
    from app.services import sync_storage

    values = {"spec_store": "s3", "s3_endpoint": "https://s3.example.test:9000",
              "s3_bucket": "specs-bucket", "s3_prefix": "box1",
              "s3_access_key_id": "AKIDSHOWNNOWHERE", "s3_secret_access_key": "sEcReT/shown+nowhere",
              **over}
    for k, v in values.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(sync_storage, "_s3_stores", {})
    # The status read lists the project's objects (GRPH-3017): answer it from a fake bucket,
    # so no name is looked up.
    import httpx

    from app import spec_store as _ss

    def empty_bucket(request):
        return httpx.Response(200, content=b'<?xml version="1.0"?><ListBucketResult>'
                                           b"<IsTruncated>false</IsTruncated></ListBucketResult>")

    real = _ss.S3Store.__init__

    def init(self, **kw):
        real(self, **{**kw, "transport": httpx.MockTransport(empty_bucket)})

    monkeypatch.setattr(_ss.S3Store, "__init__", init)
    return values


def test_the_payload_names_the_local_adapter_and_no_endpoint_or_bucket(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "spec_store", "local")
    _project(client, auth)
    out = client.get(f"{URL}?project_id=sync", headers=auth).json()
    assert out["store"] == {"adapter": "local"}


def test_the_payload_names_s3_with_its_endpoint_and_bucket_and_no_credential(
        client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    _prd("One", "# One\n\nbody\n")
    v = _s3_settings(monkeypatch)
    want = {"adapter": "s3", "endpoint": "https://s3.example.test:9000", "bucket": "specs-bucket"}
    # Every response that carries the panel payload: the read, the save and the run.
    replies = [
        client.get(f"{URL}?project_id=sync", headers=auth),
        client.put(f"{URL}?project_id=sync", json={"folder_path": str(tmp_path)}, headers=auth),
        client.post(f"{URL}/run?project_id=sync", headers=auth),
    ]
    for r in replies:
        assert r.status_code == 200, r.text
        assert r.json()["store"] == want
        for secret in (v["s3_access_key_id"], v["s3_secret_access_key"]):
            assert secret not in r.text


def test_a_credential_written_into_the_endpoint_is_not_shown(client, auth, monkeypatch):
    _project(client, auth)
    _s3_settings(monkeypatch,
                 s3_endpoint="https://urluser:urlpass@minio.test:9000/base/?X-Amz-Signature=sig1#frag2")
    r = client.get(f"{URL}?project_id=sync", headers=auth)
    assert r.json()["store"] == {"adapter": "s3", "endpoint": "https://minio.test:9000/base",
                                 "bucket": "specs-bucket"}
    for secret in ("urluser", "urlpass", "sig1", "frag2", "AKIDSHOWNNOWHERE",
                   "sEcReT/shown+nowhere"):
        assert secret not in r.text


def test_endpoint_shown_keeps_a_plain_endpoint_and_drops_userinfo_without_a_scheme():
    from app.services.sync_storage import _endpoint_shown

    assert _endpoint_shown("http://minio:9000/") == "http://minio:9000"
    assert _endpoint_shown("user:pass@minio:9000") == "minio:9000"
    assert _endpoint_shown("") == ""


def test_endpoint_shown_drops_a_password_that_holds_a_slash_question_mark_or_hash():
    """A secret key may hold `/`, `?` or `#` unencoded (AWS keys commonly hold `/`): the
    userinfo is cut at the last `@` before the path, query and fragment are (GRPH-3018 bounce)."""
    from app.services.sync_storage import _endpoint_shown

    assert _endpoint_shown("https://u:se/cret@host/base") == "https://host/base"
    assert _endpoint_shown("https://u:p?x@host") == "https://host"
    assert _endpoint_shown("https://u:se#cret@host") == "https://host"
    assert _endpoint_shown("https://AKID:a/b?c#d@minio.test:9000/base/?q=1#f") == \
        "https://minio.test:9000/base"
    # No scheme, and a `://` inside the password: still only the host is left.
    assert _endpoint_shown("u:se/cret@minio:9000") == "minio:9000"
    assert _endpoint_shown("u:p://x@minio:9000") == "minio:9000"
    assert _endpoint_shown("https://u:p://x@host") == "https://host"
    # An `@` in the path or query shows less, never the part before it.
    assert _endpoint_shown("https://host/base?sig=left@right") == "https://right"


def test_a_secret_with_a_slash_question_mark_or_hash_in_the_endpoint_is_not_shown(
        client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    for secret in ("sEcReT/probe+key", "sEcReT?probe+key", "sEcReT#probe+key",
                   "sE/cR?eT#probe+key"):
        _s3_settings(monkeypatch, s3_endpoint=f"https://AKIDPROBE:{secret}@minio.test:9000")
        replies = [
            client.get(f"{URL}?project_id=sync", headers=auth),
            client.put(f"{URL}?project_id=sync", json={"folder_path": str(tmp_path)},
                       headers=auth),
            client.post(f"{URL}/run?project_id=sync", headers=auth),
        ]
        for r in replies:
            assert r.status_code == 200, r.text
            assert r.json()["store"] == {"adapter": "s3", "endpoint": "https://minio.test:9000",
                                         "bucket": "specs-bucket"}
            # No piece of the userinfo either: a cut at the wrong mark leaves the front of it.
            for piece in ("AKIDPROBE", "sEcReT", "sE", "probe+key", "@"):
                assert piece not in r.json()["store"]["endpoint"]
            assert "AKIDPROBE" not in r.text and "probe+key" not in r.text


def test_a_store_error_names_the_endpoint_without_its_credential(client, auth, monkeypatch):
    # GRPH-3017: status and run read through the s3 store, and its error names the URL.
    import httpx

    from app import spec_store as _ss

    _project(client, auth)
    _prd("Remote", "# Remote\n\nbody\n")
    _s3_settings(monkeypatch, s3_endpoint="https://AKIDLEAK:pl41nsecret@minio.test:9000")

    def refuse(request):  # a connection failure: the store's error names the request URL
        raise httpx.ConnectError("connection refused", request=request)

    orig = _ss.S3Store.__dict__["__init__"]

    def init(self, **kw):
        orig(self, **kw)
        self._client = httpx.Client(transport=httpx.MockTransport(refuse))

    monkeypatch.setattr(_ss.S3Store, "__init__", init)
    got = client.get(f"{URL}?project_id=sync", headers=auth)
    ran = client.post(f"{URL}/run?project_id=sync", headers=auth)
    for r in (got, ran):
        assert r.status_code == 200, r.text
        assert "pl41nsecret" not in r.text and "AKIDLEAK" not in r.text
    assert got.json()["folder"]["ok"] is False and "minio.test:9000" in got.json()["folder"]["error"]
    assert ran.json()["last_run"]["export_status"] == "failed"


# ---- GRPH-3021: the stored layout — preamble, references, owned contracts, one manifest ----

from app.models import ProjectLink  # noqa: E402


def _link(link_id, frm, to, body):
    db = SessionLocal()
    db.add(ProjectLink(id=link_id, from_project_id=frm, to_project_id=to))
    db.flush()
    doc, _ = docs_svc.write_contract_version(
        db, project_id=to, set_id=link_id, body=body, created_by="user:u")
    doc_id = doc.id
    db.commit()
    db.close()
    return doc_id


def test_sync_writes_preamble_references_owned_contracts_and_the_manifest(client, auth):
    _project(client, auth)
    client.post("/api/projects", json={"name": "Other"}, headers=auth)  # id: other
    pid = _prd("Alpha", "# Alpha\n\nbody\n")
    db = SessionLocal()
    pre = docs_svc.put_document(db, project_id="sync", kind="preamble",
                                body="The preamble.\n", prd_id=None, created_by="user:u")
    docs_svc.put_reference(db, project_id="sync", title="Audit: Q4 / sync",
                           body="first take\n", created_by="user:u")
    ref = docs_svc.put_reference(db, project_id="sync", title="Audit: Q4 / sync",
                                 body="second take\n", created_by="user:u")
    db.close()
    owned = _link("pjl_owned", "other", "sync", "What sync promises other.\n")
    _link("pjl_theirs", "sync", "other", "What other promises sync.\n")

    mem = MemoryStore()
    db = SessionLocal()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["export_status"] == "ok"

    def body(path):
        return drive_sync.strip_front_matter(mem.objects[path].decode()).strip()

    assert body("preamble.md") == "The preamble."
    ref_paths = [p for p in mem.objects if p.startswith("references/")]
    assert ref_paths == ["references/Audit Q4  sync.md"]
    assert body(ref_paths[0]) == "second take"  # the newest version
    assert body("contracts/pjl_owned.md") == "What sync promises other."
    # A contract this project does not own is not written to its folder.
    assert "contracts/pjl_theirs.md" not in mem.objects
    assert [p for p in mem.objects if p.startswith("contracts/")] == ["contracts/pjl_owned.md"]

    assert mem.puts[-1] == "manifest.json"
    manifest = json.loads(mem.objects["manifest.json"])
    by_path = {d["path"]: d for d in manifest["documents"]}
    assert set(by_path) == {"preamble.md", ref_paths[0], "contracts/pjl_owned.md",
                            next(p for p in mem.objects if p.startswith("PRDs/"))}
    for d in manifest["documents"]:
        assert set(d) >= {"id", "kind", "title", "version", "content_hash", "path"}
        assert d["path"] in mem.objects
    assert by_path["preamble.md"]["id"] == pre["id"]
    assert by_path["preamble.md"]["kind"] == "preamble"
    assert by_path[ref_paths[0]]["id"] == ref["id"] and by_path[ref_paths[0]]["version"] == 2
    assert by_path[ref_paths[0]]["content_hash"] == ref["content_hash"]
    assert by_path["contracts/pjl_owned.md"]["id"] == owned
    assert by_path["contracts/pjl_owned.md"]["kind"] == "contract"
    prd_entry = next(d for d in manifest["documents"] if d["kind"] == "prd")
    assert prd_entry["id"] == pid

    # The other project's sync is the one that writes the contract it owns.
    other = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "other", backend=other)
    db.close()
    assert [p for p in other.objects if p.startswith("contracts/")] == ["contracts/pjl_theirs.md"]


def test_a_contract_on_a_removed_link_is_not_written(client, auth):
    from app.models import utcnow

    _project(client, auth)
    client.post("/api/projects", json={"name": "Other"}, headers=auth)
    _link("pjl_gone", "other", "sync", "Old promise.\n")
    db = SessionLocal()
    db.get(ProjectLink, "pjl_gone").removed_at = utcnow()
    db.commit()
    mem = MemoryStore()
    drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert not any(p.startswith("contracts/") for p in mem.objects)
    assert json.loads(mem.objects["manifest.json"])["documents"] == []


# ---- GRPH-3022: everything but PRDs/ is export-only ----

def _ref(title, body):
    db = SessionLocal()
    out = docs_svc.put_reference(db, project_id="sync", title=title, body=body,
                                 created_by="user:u")
    db.close()
    return out


def _ref_row(doc_id):
    from app.models import Document

    db = SessionLocal()
    row = db.get(Document, doc_id)
    out = (row.version, row.content_hash, docs_svc.body_text(row))
    db.close()
    return out


def _versions(title):
    from app.models import Document

    db = SessionLocal()
    n = db.query(Document).filter(Document.project_id == "sync",
                                  Document.title == title).count()
    db.close()
    return n


def _run(client, auth, export=None):
    kw = {"json": {"export": export}} if export is not None else {}
    r = client.post(f"{URL}/run?project_id=sync", headers=auth, **kw)
    assert r.status_code == 200, r.text
    return r.json()


def test_each_exported_file_names_its_id_kind_and_version(client, auth):
    _project(client, auth)
    ref = _ref("Notes", "the notes\n")
    db = SessionLocal()
    pre = docs_svc.put_document(db, project_id="sync", kind="preamble", body="P.\n",
                                prd_id=None, created_by="user:u")
    db.close()
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    db.close()
    for path, doc, kind in (("references/Notes.md", ref, "reference"),
                            ("preamble.md", pre, "preamble")):
        text = mem.objects[path].decode()
        assert text.startswith("---\n")
        fm = text.split("---\n")[1]
        assert f"graphban_id: {doc['id']}" in fm
        assert f"kind: {kind}" in fm
        assert f"version: {doc['version']}" in fm


def test_a_reference_edited_in_the_store_is_reported_not_imported_and_not_overwritten(
        client, auth, tmp_path):
    _project(client, auth)
    _configure(client, auth, tmp_path)
    ref = _ref("Audit", "what we found\n")
    out = _run(client, auth)
    assert out["run"]["export_status"] == "ok"
    assert out["run"]["store_changed"] == []
    f = tmp_path / "sync" / "references" / "Audit.md"
    assert "what we found" in f.read_text()
    before = _ref_row(ref["id"])

    edited = f.read_text().replace("what we found", "a person's edit in the store")
    f.write_text(edited)

    # The read-only preview already says so.
    preview = client.get(f"{URL}?project_id=sync", headers=auth).json()
    assert [c["path"] for c in preview["report"]["store_changed"]] == ["references/Audit.md"]

    out = _run(client, auth)
    # 1. The ledger row is unchanged, and no new version was made from the file.
    assert _ref_row(ref["id"]) == before
    assert _versions("Audit") == 1
    # 2. The file is unchanged.
    assert f.read_text() == edited
    # 3. The run reports it as changed in the store, not imported.
    changed = out["run"]["store_changed"]
    assert len(changed) == 1
    assert changed[0]["path"] == "references/Audit.md"
    assert changed[0]["id"] == ref["id"] and changed[0]["kind"] == "reference"
    assert changed[0]["state"] == "changed in the store, not imported"
    assert out["report"]["store_changed"][0]["path"] == "references/Audit.md"

    # A later run without a choice still leaves it alone.
    _run(client, auth)
    assert f.read_text() == edited

    # A person chooses to export again: the ledger's copy goes back over the file.
    out = _run(client, auth, export=["references/Audit.md"])
    assert out["run"]["store_changed"] == []
    assert "what we found" in f.read_text() and "a person's edit" not in f.read_text()
    assert _ref_row(ref["id"]) == before


def test_an_untouched_file_follows_a_new_version_of_its_document(client, auth):
    _project(client, auth)
    _ref("Audit", "first take\n")
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    db.close()
    second = _ref("Audit", "second take\n")
    db = SessionLocal()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["store_changed"] == []
    text = mem.objects["references/Audit.md"].decode()
    assert "second take" in text and f"graphban_id: {second['id']}" in text


def test_a_file_written_before_front_matter_is_still_ours(client, auth):
    # GRPH-3021 wrote the bare body: such a file is not a person's edit.
    _project(client, auth)
    _ref("Audit", "the body\n")
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    from app.models import Document
    row = db.query(Document).filter(Document.title == "Audit").one()
    mem.objects["references/Audit.md"] = docs_svc.body_text(row).encode()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["store_changed"] == []
    assert mem.objects["references/Audit.md"].decode().startswith("---\n")


def test_a_store_with_an_earlier_prds_folder_keeps_working(client, auth, tmp_path):
    # An earlier version kept only PRDs/ (no manifest, no other kinds): no step by the owner.
    _project(client, auth)
    _configure(client, auth, tmp_path)
    prds = tmp_path / "sync" / "PRDs"
    prds.mkdir(parents=True)
    (prds / "Older.md").write_text("# Older\n\nfrom an earlier version\n")
    _ref("Notes", "n\n")
    out = _run(client, auth)
    assert out["run"]["export_status"] == "ok"
    assert len(out["run"]["imported"]) == 1
    assert out["run"]["store_changed"] == []
    assert (tmp_path / "sync" / "references" / "Notes.md").exists()
    assert (tmp_path / "sync" / "manifest.json").exists()
    out = _run(client, auth)
    assert out["run"]["imported"] == [] and out["run"]["store_changed"] == []


def test_a_second_run_reads_and_writes_no_unchanged_document_of_any_kind(client, auth):
    # GRPH-3154: the second run with nothing changed reads no body and rewrites no file, for
    # the preamble, a reference document and an owned contract as for a PRD.
    _project(client, auth)
    client.post("/api/projects", json={"name": "Other"}, headers=auth)  # id: other
    _prd("Alpha", "# Alpha\n\nbody\n")
    db = SessionLocal()
    docs_svc.put_document(db, project_id="sync", kind="preamble", body="The preamble.\n",
                          prd_id=None, created_by="user:u")
    db.close()
    _ref("Audit", "what we found\n")
    _link("pjl_owned", "other", "sync", "What sync promises other.\n")
    mem = MemoryStore()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    files = {p for p in mem.objects if p != "manifest.json"}
    assert {"preamble.md", "references/Audit.md", "contracts/pjl_owned.md"} <= files
    assert any(p.startswith("PRDs/") for p in files)
    mem.gets.clear()
    mem.puts.clear()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert rep["export_status"] == "ok" and rep["store_changed"] == []
    assert mem.gets == []
    assert not files & set(mem.puts)


def test_a_file_the_listing_leaves_out_is_still_read_and_not_overwritten(client, auth):
    # GRPH-3154: a listing can leave out a file that is there (a person renamed it to another
    # case in a case-insensitive folder, or its directory cannot be listed). The path is still
    # asked for with `get`, so a person's edit is reported and kept, not written over.
    class Unlisting(MemoryStore):
        hidden = "references/Audit.md"

        def list(self, prefix=""):
            return [o for o in super().list(prefix) if o["path"] != self.hidden]

    _project(client, auth)
    ref = _ref("Audit", "what we found\n")
    mem = Unlisting()
    db = SessionLocal()
    drive_sync.sync(db, "sync", backend=mem)
    edited = mem.objects[mem.hidden].replace(b"what we found", b"a person's edit in the store")
    assert edited != mem.objects[mem.hidden]
    mem.objects[mem.hidden] = edited
    mem.gets.clear()
    mem.puts.clear()
    rep = drive_sync.sync(db, "sync", backend=mem)
    db.close()
    assert mem.hidden in mem.gets
    assert mem.hidden not in mem.puts
    assert mem.objects[mem.hidden] == edited
    assert rep["export_status"] == "ok"
    changed = rep["store_changed"]
    assert [(c["path"], c["id"], c["state"]) for c in changed] == [
        (mem.hidden, ref["id"], "changed in the store, not imported")]
