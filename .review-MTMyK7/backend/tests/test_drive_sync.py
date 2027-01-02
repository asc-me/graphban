"""AL-01: two-way PRD <-> markdown-folder sync (filesystem backend)."""
import importlib.util
import json
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, text

from app.db import SessionLocal, engine
from app.models import Prd, SyncState
from app.services import drive_sync, sync_storage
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
    assert drive_sync.parse_front_matter_id(content) == prd.id and "## Goals" in content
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
    assert drive_sync.parse_front_matter_id((d / "manual-note.md").read_text()) == new_id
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


class _RecordingFolder(drive_sync.LocalFolderBackend):
    """The folder adapter, recording each PRD path read and written."""

    def __init__(self, root):
        super().__init__(root)
        self.reads, self.writes = [], []

    def get(self, path):
        if path.startswith("PRDs/"):
            self.reads.append(path)
        return super().get(path)

    def put(self, path, data, if_hash=None):
        if path.startswith("PRDs/"):
            self.writes.append(path)
        return super().put(path, data, if_hash=if_hash)


def _front_matter(fp) -> dict:
    """The file's front matter as a YAML reader sees it."""
    content = fp.read_text(encoding="utf-8")
    m = drive_sync._FM_RE.match(content)
    assert m, content
    return yaml.safe_load(m.group(1))


def test_a_status_version_or_title_change_alone_rewrites_the_file(client, auth, tmp_path):
    """GRPH-3151: the body did not move, so the file read as in sync and kept the old values."""
    _project(client, auth)
    db = SessionLocal()
    body = "# Spec\n\n## Goals\n- ship\n"
    prd = prd_svc.create_prd(db, title="Old title", project_id="sync", body=body)
    drive_sync.sync(db, "sync", root_dir=tmp_path)
    fp = next((tmp_path / "PRDs").glob("*.md"))
    assert _front_matter(fp)["status"] == "draft"

    # One field at a time: each is enough on its own.
    for field, value in (("status", "closed"), ("version", "v2.0"), ("title", "New title")):
        setattr(prd, field, value)
        db.commit()
        assert [r["sync_state"] for r in sync_storage._scan(db, "sync", str(tmp_path))[0]] == [
            "ledger_changed"]
        store = _RecordingFolder(tmp_path)
        rep = drive_sync.sync(db, "sync", backend=store)
        assert rep["updated_file"] == [prd.id] and rep["in_sync"] == 0, field
        assert store.reads == [], "a stale front matter is seen from the listed hash"
        assert _front_matter(fp)[field] == value

    assert _front_matter(fp) == {"graphban_id": prd.id, "key": prd.key, "title": "New title",
                                 "status": "closed", "version": "v2.0"}
    assert drive_sync.strip_front_matter(fp.read_text()) == body
    assert list((tmp_path / "PRDs").glob("*.md")) == [fp]  # rewritten in place, not a second file
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1
    db.close()


def test_a_front_matter_refresh_does_not_overwrite_an_edited_body(client, auth, tmp_path):
    """GRPH-3151: with the title changed too, an edited body is imported for a draft and is a
    conflict for an approved PRD."""
    _project(client, auth)
    db = SessionLocal()
    draft = prd_svc.create_prd(db, title="Draft", project_id="sync", body="# Draft\n\nbase\n")
    approved = prd_svc.create_prd(db, title="Approved", project_id="sync",
                                  body="# Approved\n\nbase\n")
    drive_sync.sync(db, "sync", root_dir=tmp_path)
    files = {drive_sync.parse_front_matter_id(fp.read_text()): fp
             for fp in (tmp_path / "PRDs").glob("*.md")}
    for fp in files.values():
        fp.write_text(fp.read_text().replace("base", "folder edit"))
    edited = files[approved.id].read_bytes()
    draft.title = "Draft renamed"
    approved.title, approved.status, approved.version = "Approved renamed", "approved", "v1.0"
    db.commit()

    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert rep["updated_db"] == [draft.id] and rep["conflicts"] == [approved.id]
    assert rep["updated_file"] == []

    # The next run refreshes the imported file's front matter around the person's body, and the
    # conflict still stands.
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert rep["conflicts"] == [approved.id]
    db.expire_all()
    assert "folder edit" in db.get(Prd, draft.id).body
    assert "folder edit" in files[draft.id].read_text()
    assert _front_matter(files[draft.id])["title"] == "Draft renamed"
    assert "base" in db.get(Prd, approved.id).body
    assert files[approved.id].read_bytes() == edited
    db.close()


def test_a_sync_with_no_change_reads_and_writes_no_prd_file(client, auth, tmp_path):
    _project(client, auth)
    db = SessionLocal()
    for title, body in (("Plain", "# Plain\n\ntext\n"), ("Édité — blank edges", "\n\n# É\n\n\n"),
                        ("Empty", "")):
        prd_svc.create_prd(db, title=title, project_id="sync", body=body)
    drive_sync.sync(db, "sync", root_dir=tmp_path)
    store = _RecordingFolder(tmp_path)
    rep = drive_sync.sync(db, "sync", backend=store)
    assert rep["in_sync"] == 3 and rep["updated_file"] == []
    assert store.reads == [] and store.writes == []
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
        fm = _front_matter(tmp_path / "PRDs" / f"{prd.key} — Gates.md")
        assert fm["graphban_id"] == "AL-P14" and fm["key"] == prd.key
        entry = _entry(tmp_path, prd)
        assert entry["id"] == "AL-P14" and entry["key"] == prd.key
        assert entry["path"] == f"PRDs/{prd.key} — Gates.md"


def test_a_file_without_its_key_line_gets_it_at_the_next_sync(client, auth, tmp_path):
    """A file written before the `key` line existed is rewritten like any stale front matter."""
    _project(client, auth)
    with SessionLocal() as db:
        prd = _legacy_prd(db)
        drive_sync.sync(db, "sync", root_dir=tmp_path)
        fp = tmp_path / "PRDs" / f"{prd.key} — Gates.md"
        fp.write_text(fp.read_text().replace(f'key: "{prd.key}"\n', ""))
        assert "key" not in _front_matter(fp)
        rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
        assert rep["updated_file"] == [prd.id] and rep["conflicts"] == []
        assert _front_matter(fp)["key"] == prd.key
        assert _names(tmp_path) == [fp.name]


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


@pytest.mark.parametrize("title", [
    "Old name: with colon",
    'A "quoted" title and \'single\' quotes',
    "Issue #42 # not a comment",
    "- leading dash",
    "Spécification — naïve 日本語 ✓",
    "true",
    "123",
])
def test_front_matter_parses_as_yaml_with_the_exact_title(client, auth, tmp_path, title):
    """GRPH-3152: the exported block is YAML, and every field reads back as a string."""
    _project(client, auth)
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title=title, project_id="sync", body="# Body\n\ntext\n")
    prd.version = "1.0"  # bare, YAML would read this as a float
    db.commit()
    drive_sync.sync(db, "sync", root_dir=tmp_path)
    fp = next((tmp_path / "PRDs").glob("*.md"))
    fm = _front_matter(fp)
    assert fm["title"] == title
    for key, want in (("graphban_id", prd.id), ("key", prd.key), ("status", prd.status),
                      ("version", str(prd.version))):
        assert isinstance(fm[key], str) and fm[key] == want
    assert drive_sync.parse_front_matter_id(fp.read_text(encoding="utf-8")) == prd.id
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1
    db.close()


def test_a_file_in_the_earlier_unquoted_format_is_the_same_prd(client, auth, tmp_path):
    """GRPH-3152: a file written before quoting still names its PRD: no import, no conflict.
    The next sync writes it again in the quoted format (GRPH-3151), and the one after is a no-op."""
    _project(client, auth)
    db = SessionLocal()
    prd = prd_svc.create_prd(db, title="Old name: with colon", project_id="sync",
                             body="# Old\n\nbody\n")
    drive_sync.sync(db, "sync", root_dir=tmp_path)
    fp = next((tmp_path / "PRDs").glob("*.md"))
    legacy = ("---\n"
              f"graphban_id: {prd.id}\n"
              f"title: {prd.title}\n"
              f"status: {prd.status}\n"
              f"version: {prd.version}\n"
              "---\n") + prd.body
    fp.write_text(legacy, encoding="utf-8")
    assert drive_sync.parse_front_matter_id(legacy) == prd.id
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert rep["imported"] == [] and rep["conflicts"] == []
    assert rep["updated_file"] == [prd.id]
    assert _front_matter(fp)["title"] == prd.title
    assert drive_sync.strip_front_matter(fp.read_text(encoding="utf-8")) == prd.body
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1
    assert len(list((tmp_path / "PRDs").glob("*.md"))) == 1
    assert db.query(Prd).filter(Prd.project_id == "sync").count() == 1
    db.close()


# ---- two projects that hold the same PRD id (GRPH-3149) ----

SHARED = "PRD-2"


def _two_projects(client, auth):
    """`alpha` and `beta`, each holding PRD-2, as a linked box can (GRPH-2537)."""
    for name in ("Alpha", "Beta"):
        client.post("/api/projects", json={"name": name}, headers=auth)
    db = SessionLocal()
    for pid in ("alpha", "beta"):
        title = f"{pid.capitalize()} doc"
        db.add(Prd(id=SHARED, project_id=pid, number=2, title=title,
                   body=f"# {title}\n\n{pid} text\n"))
    db.commit()
    return db


def _sync(db, tmp_path, pid):
    return drive_sync.sync(db, pid, root_dir=tmp_path / pid)


def _only_file(tmp_path, pid):
    [fp] = (tmp_path / pid / "PRDs").glob("*.md")
    return fp


def _set_body(db, pid, body):
    prd = db.get(Prd, (pid, SHARED))
    prd_svc.update_prd(db, SHARED, row=prd, body=body)


def test_two_projects_sharing_a_prd_id_each_write_their_own_title(client, auth, tmp_path):
    db = _two_projects(client, auth)
    for pid in ("alpha", "beta"):
        assert _sync(db, tmp_path, pid)["exported"] == [SHARED]
    for pid, key, title in (("alpha", "ALPH-P2", "Alpha doc"), ("beta", "BETA-P2", "Beta doc")):
        fp = _only_file(tmp_path, pid)
        assert fp.name == f"{key} — {title}.md"
        assert f"# {title}" in fp.read_text()
    rows = {(s.project_id, s.prd_id): s.file_name for s in db.query(SyncState).all()}
    assert rows == {("alpha", SHARED): "ALPH-P2 — Alpha doc.md",
                    ("beta", SHARED): "BETA-P2 — Beta doc.md"}
    db.close()


def test_an_app_edit_to_a_shared_prd_id_is_exported_not_a_conflict(client, auth, tmp_path):
    db = _two_projects(client, auth)
    _sync(db, tmp_path, "alpha")
    _sync(db, tmp_path, "beta")
    _set_body(db, "alpha", "# Alpha doc\n\nedited in the app\n")
    preview, _ = sync_storage._scan(db, "alpha", str(tmp_path / "alpha"))
    assert [r["sync_state"] for r in preview] == ["ledger_changed"]
    rep = _sync(db, tmp_path, "alpha")
    assert rep["conflicts"] == [] and rep["updated_file"] == [SHARED]
    assert "edited in the app" in _only_file(tmp_path, "alpha").read_text()
    rep = _sync(db, tmp_path, "beta")
    assert rep["in_sync"] == 1 and rep["conflicts"] == []
    assert "beta text" in _only_file(tmp_path, "beta").read_text()
    db.close()


def test_a_folder_edit_to_a_shared_prd_id_reaches_its_own_project(client, auth, tmp_path):
    db = _two_projects(client, auth)
    _sync(db, tmp_path, "alpha")
    _sync(db, tmp_path, "beta")
    fp = _only_file(tmp_path, "beta")
    fp.write_text(fp.read_text().replace("beta text", "edited in the folder"))
    assert _sync(db, tmp_path, "beta")["updated_db"] == [SHARED]
    db.expire_all()
    assert "edited in the folder" in db.get(Prd, ("beta", SHARED)).body
    assert "alpha text" in db.get(Prd, ("alpha", SHARED)).body
    db.close()


def test_deleting_a_project_keeps_the_other_projects_sync_history(client, auth, tmp_path):
    db = _two_projects(client, auth)
    _sync(db, tmp_path, "alpha")
    _sync(db, tmp_path, "beta")
    r = client.delete("/api/projects/alpha", headers=auth)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert [(s.project_id, s.prd_id) for s in db.query(SyncState).all()] == [("beta", SHARED)]
    db.close()


# ---- migration 0329, on whichever engine the suite runs ----

OLD_TABLES = (
    "CREATE TABLE projects (id VARCHAR PRIMARY KEY)",
    "CREATE TABLE prds (project_id VARCHAR, id VARCHAR, title VARCHAR, body TEXT,"
    " PRIMARY KEY (project_id, id))",
    "CREATE TABLE prd_versions (id INTEGER PRIMARY KEY, project_id VARCHAR, prd_id VARCHAR,"
    " body TEXT)",
    "CREATE TABLE sync_state (prd_id VARCHAR PRIMARY KEY, file_name VARCHAR, last_hash VARCHAR,"
    " object_hash VARCHAR NOT NULL DEFAULT '', updated_at {ts})",
)


@pytest.fixture()
def migration():
    """(connection, run) over the tables 0329 reads, at their 0328 shape. `run(name)` calls the
    migration's `upgrade` or `downgrade`. SQLite: a database in memory. Postgres: a schema of
    its own, never the suite's tables. Everything is rolled back."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).parents[1] / "alembic/versions/0329_sync_state_project.py"
    spec = importlib.util.spec_from_file_location("migration_0329", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    is_pg = engine.dialect.name == "postgresql"
    eng = engine if is_pg else create_engine("sqlite://")
    with eng.connect() as conn:
        trans = conn.begin()
        if is_pg:
            conn.execute(text("CREATE SCHEMA mig_0329"))
            conn.execute(text("SET LOCAL search_path TO mig_0329"))
        for ddl in OLD_TABLES:
            conn.execute(text(ddl.format(ts="TIMESTAMPTZ" if is_pg else "DATETIME")))
        conn.execute(text("INSERT INTO projects VALUES ('alpha'), ('beta')"))

        def run(name):
            with Operations.context(MigrationContext.configure(conn)):
                getattr(module, name)()

        try:
            yield conn, run
        finally:
            trans.rollback()
    if not is_pg:
        eng.dispose()


def _old_prd(conn, project, prd_id, title, body):
    conn.execute(text("INSERT INTO prds VALUES (:p, :i, :t, :b)"),
                 {"p": project, "i": prd_id, "t": title, "b": body})


def _old_state(conn, prd_id, file_name, body):
    conn.execute(text("INSERT INTO sync_state (prd_id, file_name, last_hash, object_hash,"
                      " updated_at) VALUES (:i, :f, :h, 'obj', '2026-12-26 10:00:00')"),
                 {"i": prd_id, "f": file_name, "h": drive_sync._hash(body)})


def _new_states(conn):
    return {(r.project_id, r.prd_id): (r.file_name, r.last_hash, r.object_hash)
            for r in conn.execute(text("SELECT * FROM sync_state"))}


def test_migration_gives_each_row_to_the_project_that_wrote_it(migration):
    conn, run = migration
    # One project holds the id.
    _old_prd(conn, "alpha", "PRD-1", "Solo", "now")
    _old_state(conn, "PRD-1", "any name.md", "then")
    # Two do, and the row's hash is beta's body although the file is named for alpha: beta's
    # sync ran last over alpha's row.
    _old_prd(conn, "alpha", "PRD-2", "Alpha doc", "a")
    _old_prd(conn, "beta", "PRD-2", "Beta doc", "b\n")
    _old_state(conn, "PRD-2", "PRD-2 — Alpha doc.md", "b")
    # Beta's body moved on after its sync; a version still holds what was synced.
    _old_prd(conn, "alpha", "PRD-3", "Same", "a")
    _old_prd(conn, "beta", "PRD-3", "Same", "b2")
    conn.execute(text("INSERT INTO prd_versions VALUES (1, 'beta', 'PRD-3', 'b1')"))
    _old_state(conn, "PRD-3", "PRD-3 — Same.md", "b1")
    # No body matches; the file name is alpha's title.
    _old_prd(conn, "alpha", "PRD-4", "Alpha: four", "a2")
    _old_prd(conn, "beta", "PRD-4", "Beta four", "b")
    _old_state(conn, "PRD-4", "PRD-4 — Alpha four.md", "a1")
    run("upgrade")
    h = drive_sync._hash
    assert _new_states(conn) == {
        ("alpha", "PRD-1"): ("any name.md", h("then"), "obj"),
        ("beta", "PRD-2"): ("PRD-2 — Alpha doc.md", h("b"), "obj"),
        ("beta", "PRD-3"): ("PRD-3 — Same.md", h("b1"), "obj"),
        ("alpha", "PRD-4"): ("PRD-4 — Alpha four.md", h("a1"), "obj"),
    }
    # The key is the pair: the other project can now hold its own row.
    conn.execute(text("INSERT INTO sync_state (project_id, prd_id, file_name, last_hash,"
                      " updated_at) VALUES ('alpha', 'PRD-2', 'f', 'h', '2026-12-26 10:00:00')"))
    # Back down: an id with one row keeps it, an id with two keeps neither.
    run("downgrade")
    assert set(conn.scalars(text("SELECT prd_id FROM sync_state"))) == {"PRD-1", "PRD-3", "PRD-4"}


def test_migration_drops_a_row_no_project_can_be_named_for(migration):
    conn, run = migration
    # Same title, same body: nothing tells the two apart.
    for pid in ("alpha", "beta"):
        _old_prd(conn, pid, "PRD-2", "Same", "same")
    _old_state(conn, "PRD-2", "PRD-2 — Same.md", "same")
    # Neither body and neither title.
    _old_prd(conn, "alpha", "PRD-3", "A", "a")
    _old_prd(conn, "beta", "PRD-3", "B", "b")
    _old_state(conn, "PRD-3", "PRD-3 — Old title.md", "gone")
    _old_state(conn, "PRD-9", "PRD-9 — No PRD.md", "gone")
    run("upgrade")
    assert _new_states(conn) == {}


def test_a_dropped_row_is_adopted_from_an_identical_file(client, auth, tmp_path):
    db = _two_projects(client, auth)
    _sync(db, tmp_path, "alpha")
    before = _only_file(tmp_path, "alpha").read_bytes()
    db.query(SyncState).delete()  # what 0329 leaves when it cannot name the project
    db.commit()
    rep = _sync(db, tmp_path, "alpha")
    assert rep["conflicts"] == [] and rep["exported"] == [] and rep["in_sync"] == 1
    assert _only_file(tmp_path, "alpha").read_bytes() == before
    st = db.get(SyncState, ("alpha", SHARED))
    assert st.file_name == "ALPH-P2 — Alpha doc.md" and st.last_hash
    db.close()


# ---- GRPH-3281 (P156): spec files in the store ----

_SPEC_BODY = ("## Flow\n```mermaid\n%% type: user-flow\nflowchart LR\n  A-->B\n```\n"
              "built\n\n## Rules\nmust hold\n")


def _spec_head(path):
    return path.read_text().split("---\n")[1]


def test_a_sync_writes_each_approved_spec_version_and_live_md_but_no_idea(client, auth, tmp_path):
    from app.services import documents as docs
    from app.services import items as items_svc
    from tests import attest
    from tests.prd_approve import approve

    _project(client, auth)
    db = SessionLocal()
    docs.put_document(db, project_id="sync", kind="system_spec", body=_SPEC_BODY,
                      title="Auth flow", slug="auth-flow", prd_id=None, created_by="user:u1")
    docs.accept_spec(db, project_id="sync", slug="auth-flow", accepted_by="user:u1",
                     at_commit="a" * 40, actor="user:u1")
    # A newer idea is saved after the live version: it is an idea, so it is not written.
    docs.put_document(db, project_id="sync", kind="system_spec",
                      body=_SPEC_BODY.replace("built", "changed"), title="Auth flow",
                      slug="auth-flow", prd_id=None, created_by="user:u1")
    # A second spec that is only an idea.
    docs.put_document(db, project_id="sync", kind="system_spec", body=_SPEC_BODY,
                      title="Other", slug="other", prd_id=None, created_by="user:u1")
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["export_status"] != "failed"
    names = sorted(p.name for p in (tmp_path / "specs").rglob("*.md"))
    assert names == ["1.0.md", "live.md"] and not (tmp_path / "specs" / "other").exists()
    for name in names:
        text = (tmp_path / "specs" / "auth-flow" / name).read_text()
        head = text.split("---\n")[1]
        assert "slug: auth-flow" in head and "version: 1.0" in head
        assert "state: live" in head and "base:" in head and "prd:" in head
        assert "built" in text
    listed = {d["path"] for d in json.loads((tmp_path / "manifest.json").read_text())["documents"]}
    assert {"specs/auth-flow/1.0.md", "specs/auth-flow/live.md"} <= listed
    assert not any(p.startswith("specs/other") for p in listed)
    # A second sync changes nothing and reports nothing a person edited.
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["store_changed"] == []

    # A PRD's draft of auth-flow is not written: no 1.1.md.
    prd = prd_svc.create_prd(db, title="Next change", project_id="sync",
                             body="# Next change\n\n## Goals\n- ship\n")
    docs.put_document(db, project_id="sync", kind="system_spec",
                      body=_SPEC_BODY.replace("built", "second"), title="Auth flow",
                      slug="auth-flow", prd_id=prd.id, created_by="user:u1", base="1.0")
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["export_status"] != "failed"
    spec_dir = tmp_path / "specs" / "auth-flow"
    assert not (spec_dir / "1.1.md").exists()
    assert sorted(p.name for p in spec_dir.glob("*.md")) == ["1.0.md", "live.md"]

    # Approving the PRD writes 2.0 as approved; live.md still holds 1.0.
    approve(db, prd)
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["export_status"] != "failed"
    head_20 = _spec_head(spec_dir / "2.0.md")
    assert "state: approved" in head_20 and 'base: "1.0"' in head_20
    assert prd.id in head_20
    live_head = _spec_head(spec_dir / "live.md")
    assert "version: 1.0" in live_head and "state: live" in live_head
    assert "built" in (spec_dir / "live.md").read_text()
    listed = {d["path"] for d in json.loads((tmp_path / "manifest.json").read_text())["documents"]}
    assert {"specs/auth-flow/1.0.md", "specs/auth-flow/2.0.md",
            "specs/auth-flow/live.md"} <= listed

    # Completing the PRD's items makes 2.0 live: 1.0.md is superseded, live.md is 2.0,
    # and the rewrite of files this box wrote is not reported as a person's edit.
    item = items_svc.create_item(db, title="ship it", project_id="sync", prd_id=prd.id)
    attest.complete(db, item.id)
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert "state: superseded" in _spec_head(spec_dir / "1.0.md")
    live_text = (spec_dir / "live.md").read_text()
    live_head = _spec_head(spec_dir / "live.md")
    assert "version: 2.0" in live_head and "state: live" in live_head
    assert "second" in live_text
    assert rep["store_changed"] == []

    # A person's edit of live.md is reported and kept, not imported.
    edited = live_text.replace("second", "a person's edit")
    assert edited != live_text
    (spec_dir / "live.md").write_text(edited)
    rep = drive_sync.sync(db, "sync", root_dir=tmp_path)
    assert (spec_dir / "live.md").read_text() == edited
    assert [(c["path"], c["state"]) for c in rep["store_changed"]] == [
        ("specs/auth-flow/live.md", "changed in the store, not imported")]
    db.close()
