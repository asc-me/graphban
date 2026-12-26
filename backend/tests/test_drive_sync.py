"""AL-01: two-way PRD <-> markdown-folder sync (filesystem backend)."""
import pytest
import yaml

from app.db import SessionLocal
from app.models import Prd
from app.services import drive_sync
from app.services import prds as prd_svc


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


def _front_matter(content: str) -> dict:
    m = drive_sync._FM_RE.match(content)
    assert m, content
    return yaml.safe_load(m.group(1))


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
    content = next((tmp_path / "PRDs").glob("*.md")).read_text(encoding="utf-8")
    fm = _front_matter(content)
    assert fm["title"] == title
    for key, want in (("graphban_id", prd.id), ("status", prd.status), ("version", str(prd.version))):
        assert isinstance(fm[key], str) and fm[key] == want
    assert drive_sync.parse_front_matter_id(content) == prd.id
    assert drive_sync.sync(db, "sync", root_dir=tmp_path)["in_sync"] == 1
    db.close()


def test_a_file_in_the_earlier_unquoted_format_is_the_same_prd(client, auth, tmp_path):
    """GRPH-3152: a file written before quoting still names its PRD: no import, no conflict."""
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
    assert rep["in_sync"] == 1
    assert len(list((tmp_path / "PRDs").glob("*.md"))) == 1
    assert db.query(Prd).filter(Prd.project_id == "sync").count() == 1
    db.close()
