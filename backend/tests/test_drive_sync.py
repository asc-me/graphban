"""AL-01: two-way PRD <-> markdown-folder sync (filesystem backend)."""
import json

import pytest

from app.db import SessionLocal
from app.models import Prd, SyncState
from app.services import drive_sync
from app.services import prds as prd_svc
from app.services import projects as projects_svc


def _project(client, auth):
    client.post("/api/projects", json={"name": "Sync"}, headers=auth)  # id: sync


def test_export_writes_files_with_front_matter(client, auth, tmp_path):
    _project(client, auth)
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title="Spec One", project_id="sync", body="# Spec One\n\n## Goals\n- ship\n")
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert prd.id in rep["exported"]
    files = list((tmp_path / "PRDs").glob("*.md"))
    assert len(files) == 1
    content = files[0].read_text()
    assert f"graphban_id: {prd.id}" in content and "## Goals" in content
    # Second sync with no changes is a no-op.
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1
    db.close()


def test_editing_the_file_updates_the_prd(client, auth, tmp_path):
    _project(client, auth)
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title="Editable", project_id="sync", body="# Editable\n\noriginal\n")
    drive_sync.sync(db, "sync", root_dir=tmp_path)  # export baseline
    fp = next((tmp_path / "PRDs").glob("*.md"))
    fp.write_text(fp.read_text().replace("original", "edited in the folder"))
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert prd.id in rep["updated_db"]
    db.expire_all()
    assert "edited in the folder" in db.get(Prd, prd.id).body  # pulled back into the DB
    db.close()


def test_new_file_imports_as_draft_prd_no_duplicate(client, auth, tmp_path):
    _project(client, auth)
    db = SessionLocal()
    d = tmp_path / "PRDs"
    d.mkdir(parents=True)
    (d / "manual-note.md").write_text("# Manual Idea\n\ndrafted in the folder\n")
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert len(rep["imported"]) == 1
    new_id = rep["imported"][0]
    p = db.get(Prd, new_id)
    assert p.title == "Manual Idea" and "drafted in the folder" in p.body
    # The file now carries the id, so a re-sync doesn't create a duplicate.
    assert f"graphban_id: {new_id}" in (d / "manual-note.md").read_text()
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["imported"] == []
    db.close()


def test_conflict_is_flagged_not_clobbered(client, auth, tmp_path):
    _project(client, auth)
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title="Contested", project_id="sync", body="# Contested\n\nbase\n")
    drive_sync.sync(db, "sync", root_dir=tmp_path)  # baseline
    # Change both sides differently since the last sync.
    prd_svc.update_prd(db, prd.id, body="# Contested\n\nDB edit\n")
    fp = next((tmp_path / "PRDs").glob("*.md"))
    fp.write_text(fp.read_text().replace("base", "folder edit"))
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert prd.id in rep["conflicts"]
    db.expire_all()
    assert "DB edit" in db.get(Prd, prd.id).body          # DB not clobbered
    assert "folder edit" in fp.read_text()                # file not clobbered
    db.close()


def test_sync_endpoint_requires_connection(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    from app.config import settings
    monkeypatch.setattr(settings, "sync_dir", str(tmp_path))

    assert client.post("/api/platform/gdrive/sync?project_id=sync", headers=auth).status_code == 400
    client.post("/api/platform/gdrive/connect?project_id=sync",
                json={"account": "me", "folder": "specs"}, headers=auth)
    r = client.post("/api/platform/gdrive/sync?project_id=sync", headers=auth)
    assert r.status_code == 200
    assert r.json()["prds_dir"].endswith("specs/PRDs")


# ---- GRPH-3153: files are named by the key the app shows, not by a retired id ----


def _legacy_prd(db, stored_id="AL-P14", title="Gates", body="# Gates\n\nbase\n"):
    """A PRD whose stored id is not its rendered key, as on a box older than project tags."""
    prd = prd_svc.create_prd(db, title=title, project_id="sync", body=body)
    prd.id = stored_id
    db.commit()
    assert prd.key != stored_id
    return prd


def _legacy_folder(db, tmp_path, prd, monkeypatch):
    """Sync as the previous version did: the file name and front matter use the stored id."""
    with monkeypatch.context() as m:
        m.setattr(drive_sync, "_safe_name", lambda p: f"{p.id} — {p.title}.md")
        m.setattr(drive_sync, "is_retired_name", lambda p, name: False)
        m.setattr(drive_sync, "render", lambda p: (
            f"---\ngraphban_id: {p.id}\ntitle: {p.title}\nstatus: {p.status}\n"
            f"version: {p.version}\n---\n{p.body}"))
        drive_sync.sync(db, "sync", root_dir=tmp_path)
    old = tmp_path / "PRDs" / f"{prd.id} — {prd.title}.md"
    assert _names(tmp_path) == [old.name]
    return old


def _names(tmp_path):
    return sorted(p.name for p in (tmp_path / "PRDs").iterdir())


def _entry(tmp_path, prd):
    docs = json.loads((tmp_path / "manifest.json").read_text())["documents"]
    return next(d for d in docs if d["id"] == prd.id)


def test_the_file_the_front_matter_and_the_manifest_carry_the_rendered_key(client, auth, tmp_path):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]
        text = (tmp_path / "PRDs" / f"{prd.key} — Gates.md").read_text()
        assert "graphban_id: AL-P14\n" in text and f"\nkey: {prd.key}\n" in text
        entry = _entry(tmp_path, prd)
        assert entry["id"] == "AL-P14" and entry["key"] == prd.key
        assert entry["path"] == f"PRDs/{prd.key} — Gates.md"


@pytest.mark.parametrize("stored_id", ["AL-P14", "PRD-2"])
def test_an_untouched_old_file_is_moved_to_the_rendered_key(client, auth, tmp_path, monkeypatch,
                                                            stored_id):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db, stored_id)
        _legacy_folder(db, tmp_path, prd, monkeypatch)
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert rep["export_status"] == "ok" and rep["updated_file"] == [stored_id]
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]
        assert _entry(tmp_path, prd)["path"] == f"PRDs/{prd.key} — Gates.md"
        again = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert again["in_sync"] == 1 and again["updated_file"] == []


def test_an_edit_in_the_old_file_is_taken_in_before_the_move(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)
        old.write_text(old.read_text().replace("base", "a person's edit"))
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert rep["updated_db"] == [prd.id]
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]
        assert "a person's edit" in (tmp_path / "PRDs" / f"{prd.key} — Gates.md").read_text()
        db.expire_all()
        assert "a person's edit" in db.query(Prd).filter_by(id="AL-P14").one().body
        assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1


def test_a_ledger_edit_leaves_one_file_under_the_rendered_key(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        _legacy_folder(db, tmp_path, prd, monkeypatch)
        prd_svc.update_prd(db, prd.id, body="# Gates\n\nledger edit\n")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]
        assert "ledger edit" in (tmp_path / "PRDs" / f"{prd.key} — Gates.md").read_text()


def test_an_old_file_in_conflict_stays_as_the_person_left_it(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)
        prd_svc.update_prd(db, prd.id, body="# Gates\n\nledger edit\n")
        old.write_text(old.read_text().replace("base", "a person's edit"))
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert rep["conflicts"] == [prd.id]
        assert _names(tmp_path) == [old.name] and "a person's edit" in old.read_text()


def test_an_old_file_with_no_recorded_sync_is_moved(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        _legacy_folder(db, tmp_path, prd, monkeypatch)
        db.query(SyncState).delete()
        db.commit()
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]


def test_an_unreadable_old_file_is_not_exported_beside(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)
        db.query(SyncState).delete()
        db.commit()
        old.write_bytes(b"\xff\xfe\x00bad")
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert [r["prd_id"] for r in rep["read_failures"]] == [prd.id]
        assert _names(tmp_path) == [old.name]


def test_a_tag_change_leaves_one_file_per_prd(client, auth, tmp_path):
    _project(client, auth)
    with SessionLocal() as db:
        prds = [prd_svc.create_prd(db, title=t, project_id="sync", body=f"# {t}\n")
                for t in ("One", "Two")]
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        before = _names(tmp_path)
        projects_svc.retag_project(db, "sync", "NEWT")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == sorted(f"NEWT-P{p.number} — {p.title}.md" for p in prds)
        assert not set(before) & set(_names(tmp_path))
        assert _entry(tmp_path, prds[0])["key"] == f"NEWT-P{prds[0].number}"


def test_a_name_a_person_chose_is_kept_across_a_tag_change(client, auth, tmp_path):
    _project(client, auth)
    with SessionLocal() as db:
        (tmp_path / "PRDs").mkdir()
        (tmp_path / "PRDs" / "manual-note.md").write_text("# Manual Idea\n\ntext\n")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        projects_svc.retag_project(db, "sync", "NEWT")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == ["manual-note.md"]


def test_a_file_a_person_renamed_is_written_in_place(client, auth, tmp_path):
    _project(client, auth)
    with SessionLocal() as db:
        prd = prd_svc.create_prd(db, title="One", project_id="sync", body="# One\n")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        next((tmp_path / "PRDs").iterdir()).rename(tmp_path / "PRDs" / "mine.md")
        prd_svc.update_prd(db, prd.id, body="# One\n\nledger edit\n")
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert _names(tmp_path) == ["mine.md"]
        assert "ledger edit" in (tmp_path / "PRDs" / "mine.md").read_text()


class _NoDelete(drive_sync.LocalFolderBackend):
    def delete(self, path):
        raise OSError("read-only")


def test_a_failed_delete_is_reported_and_the_next_run_finishes(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)
        rep = drive_sync.sync(db, "sync", backend=_NoDelete(tmp_path))
        assert rep["export_status"] == "failed" and old.name in rep["error"]
        assert _names(tmp_path) == sorted([old.name, f"{prd.key} — Gates.md"])
        assert drive_sync.sync(db, "sync", root_dir=tmp_path)["export_status"] == "ok"
        assert _names(tmp_path) == [f"{prd.key} — Gates.md"]


def test_an_edited_leftover_is_a_conflict_and_is_not_deleted(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)
        drive_sync.sync(db, "sync", backend=_NoDelete(tmp_path))
        old.write_text(old.read_text().replace("base", "a late edit"))
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert rep["conflicts"] == [prd.id]
        assert rep["conflict_details"][0]["file_name"] == old.name
        assert "a late edit" in old.read_text()
        assert _entry(tmp_path, prd)["path"] == f"PRDs/{prd.key} — Gates.md"


def test_an_edit_made_during_the_run_is_not_deleted(client, auth, tmp_path, monkeypatch):
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        old = _legacy_folder(db, tmp_path, prd, monkeypatch)

        class Racing(drive_sync.LocalFolderBackend):
            def put(self, path, data, if_hash=None):
                if path.startswith("PRDs/"):
                    old.write_text(old.read_text().replace("base", "typed just now"))
                return super().put(path, data, if_hash)

        drive_sync.sync(db, "sync", backend=Racing(tmp_path))
        assert "typed just now" in old.read_text()
