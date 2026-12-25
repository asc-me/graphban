"""GRPH-3015: the storage port, `SpecStore`, and its local-folder adapter."""
from __future__ import annotations

import hashlib
import os

import pytest
from sqlalchemy import select

from app.models import Document, Project
from app.services import drive_sync
from app.spec_store import HashMismatch, LocalFolderStore, SpecStore, Unreadable, content_hash


@pytest.fixture()
def store(tmp_path):
    return LocalFolderStore(tmp_path)


def test_list_returns_path_hash_size_never_a_body(store):
    store.put("PRDs/a.md", b"alpha")
    store.put("PRDs/sub/b.md", b"bravo!")
    store.put("other/c.md", b"c")
    got = store.list("PRDs/")
    assert [o["path"] for o in got] == ["PRDs/a.md", "PRDs/sub/b.md"]
    assert got[0] == {"path": "PRDs/a.md", "hash": hashlib.sha256(b"alpha").hexdigest(), "size": 5}
    assert all(set(o) == {"path", "hash", "size"} for o in got)
    assert {o["path"] for o in store.list()} == {"PRDs/a.md", "PRDs/sub/b.md", "other/c.md"}
    assert store.list("missing/") == []


def test_get_absent_is_none_and_unreadable_raises(store, tmp_path):
    assert store.get("PRDs/nope.md") is None
    (tmp_path / "dir.md").mkdir()  # there, but not readable as an object
    with pytest.raises(Unreadable):
        store.get("dir.md")


def test_put_with_if_hash_refuses_a_different_stored_object(store):
    h1 = store.put("x.md", b"one")
    assert h1 == content_hash(b"one") and store.get("x.md") == b"one"
    with pytest.raises(HashMismatch) as ei:
        store.put("x.md", b"two", if_hash=content_hash(b"stale"))
    assert ei.value.actual == h1 and store.get("x.md") == b"one"
    assert store.put("x.md", b"two", if_hash=h1) == content_hash(b"two")
    assert store.get("x.md") == b"two"
    with pytest.raises(HashMismatch) as absent:
        store.put("new.md", b"n", if_hash=h1)  # an absent object has no hash to match
    assert absent.value.actual is None and store.get("new.md") is None


def test_delete_removes_and_absent_delete_is_not_an_error(store):
    store.put("d.md", b"d")
    store.delete("d.md")
    assert store.get("d.md") is None
    store.delete("d.md")


@pytest.mark.parametrize("bad", ["", "/abs", "../up", "a/../b", "a//b", "./a", "a\\b"])
def test_a_path_that_could_leave_the_root_is_refused(store, bad):
    with pytest.raises(ValueError):
        store.get(bad)


def test_drive_sync_backend_is_the_port():
    assert drive_sync.SyncBackend is SpecStore
    assert issubclass(drive_sync.LocalFolderBackend, SpecStore)


def test_read_folder_reads_bodies_through_get_and_names_unreadable(tmp_path):
    be = drive_sync.LocalFolderBackend(tmp_path)
    be.put("PRDs/ok.md", "# hi\n".encode())
    be.put("PRDs/bin.md", b"\xff\xfe")
    be.put("PRDs/nested/skip.md", b"x")
    be.put("PRDs/notes.txt", b"x")
    got = {f["name"]: f for f in drive_sync.read_folder(be, drive_sync.PRDS_SUBDIR)}
    assert set(got) == {"ok.md", "bin.md"}
    assert got["ok.md"]["content"] == "# hi\n"
    assert got["bin.md"]["content"] is None and "UTF-8" in got["bin.md"]["error"]


# ---- Acceptance: a stored row whose object is absent reads as not in this store ----

@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def test_bytes_route_names_a_blob_absent_from_the_configured_store(client, auth, db):
    pid = db.scalars(select(Project.id)).first()
    key = hashlib.sha256(b"never stored here").hexdigest()
    db.add(Document(id="DOC-gone", project_id=pid, kind="canvas", content_hash=key,
                    blob_status="stored", blob_key=key, blob_mime="text/html", blob_size=17))
    db.commit()
    r = client.get("/api/documents/DOC-gone/bytes", headers=auth)
    assert r.status_code == 404, r.text
    assert r.content != b""
    detail = r.json()["detail"]
    assert "not in this store" in detail and key in detail


def test_read_blob_tells_unreadable_from_absent(db, tmp_path):
    from app import errors
    from app.services import documents as docs

    pid = db.scalars(select(Project.id)).first()
    be = drive_sync.LocalFolderBackend(tmp_path)
    key = hashlib.sha256(b"b").hexdigest()
    db.add(Document(id="DOC-dir", project_id=pid, kind="canvas", content_hash=key,
                    blob_status="stored", blob_key=key, blob_mime="x/y", blob_size=1))
    db.commit()
    with pytest.raises(errors.NotFound, match="not in this store"):
        docs.read_blob(db, pid, "DOC-dir", backend=be)
    os.makedirs(tmp_path / "blobs" / key[:2] / key)  # present, but not readable as bytes
    with pytest.raises(errors.Unavailable, match="unreadable"):
        docs.read_blob(db, pid, "DOC-dir", backend=be)
