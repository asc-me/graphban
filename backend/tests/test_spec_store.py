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


# --- GRPH-3019: the copy command ----------------------------------------------------------------

from app import spec_store  # noqa: E402


def _blob(data: bytes) -> tuple[str, bytes]:
    return content_hash(data), data


def test_copy_command_copies_every_blob_skips_held_ones_and_prints_counts(capsys):
    a, b, c = _blob(b"alpha"), _blob(b"beta"), _blob(b"gamma")
    source = spec_store.MemoryStore({f"blobs/{k}": d for k, d in (a, b, c)}
                                    | {"blobs/notes.txt": b"not a blob", "prds/x.md": b"# x"})
    target = spec_store.MemoryStore({f"blobs/{c[0]}": c[1]})
    stores = {"one": spec_store.BlobStore(source), "two": spec_store.BlobStore(target)}

    assert spec_store.main(["copy", "--from", "one", "--to", "two"], stores=stores) == 0
    assert capsys.readouterr().out.strip() == "copied 2, skipped 1"
    assert target.objects == {f"blobs/{k}": d for k, d in (a, b, c)}

    # A second run copies nothing: every blob is already held.
    assert spec_store.main(["copy", "--from", "one", "--to", "two"], stores=stores) == 0
    assert capsys.readouterr().out.strip() == "copied 0, skipped 3"


def test_copy_maps_the_local_fanout_layout_to_a_flat_bucket(tmp_path):
    a, b = _blob(b"alpha"), _blob(b"beta")
    local = spec_store.BlobStore(LocalFolderStore(tmp_path), subdir="", fanout=True)
    local.put_bytes(*a)
    local.put_bytes(*b)
    assert (tmp_path / a[0][:2] / a[0]).read_bytes() == b"alpha"
    bucket = spec_store.MemoryStore()

    result = spec_store.copy_blobs(local, spec_store.BlobStore(bucket))
    assert result == {"copied": 2, "skipped": 0, "failed": []}
    assert bucket.objects == {f"blobs/{a[0]}": a[1], f"blobs/{b[0]}": b[1]}

    # And back: the local layout gets `<aa>/<sha256>`.
    back = tmp_path / "back"
    restored = spec_store.BlobStore(LocalFolderStore(back), subdir="", fanout=True)
    assert spec_store.copy_blobs(spec_store.BlobStore(bucket), restored)["copied"] == 2
    assert (back / b[0][:2] / b[0]).read_bytes() == b"beta"


def test_copy_names_a_blob_whose_bytes_no_longer_hash_and_copies_the_rest(capsys):
    good = _blob(b"good")
    bad_key = content_hash(b"original")
    source = spec_store.MemoryStore({f"blobs/{good[0]}": good[1], f"blobs/{bad_key}": b"tampered"})
    target = spec_store.MemoryStore()
    stores = {"one": spec_store.BlobStore(source), "two": spec_store.BlobStore(target)}

    assert spec_store.main(["copy", "--from", "one", "--to", "two"], stores=stores) == 1
    out = capsys.readouterr()
    assert out.out.strip() == "copied 1, skipped 0, failed 1"
    assert bad_key in out.err
    assert list(target.objects) == [f"blobs/{good[0]}"]


def test_copy_refuses_the_same_adapter_and_an_unconfigured_s3(capsys):
    assert spec_store.main(["copy", "--from", "local", "--to", "local"]) == 2

    class _Unset:
        s3_endpoint = ""
        s3_bucket = ""

    with pytest.raises(ValueError, match="S3_ENDPOINT and S3_BUCKET"):
        spec_store.blob_store_for("s3", _Unset())


# --- GRPH-3020: the conformance suite -----------------------------------------------------------
#
# The port's behavior, stated once. Every adapter runs the same tests: the local folder, the
# in-memory adapter that ships with the suite, and the S3 adapter against an S3-compatible fake
# (`FakeS3`, httpx MockTransport — no network, so CI runs it on every push). An adapter is
# `(store, spoil, body_reads)`: `spoil(path)` makes a held object unreadable the way that store
# would fail, and `body_reads()` counts object-body reads where the adapter can be observed.

import httpx  # noqa: E402

from tests.test_spec_store_s3 import FakeS3  # noqa: E402


class _SpoilableS3(FakeS3):
    """FakeS3 that refuses GET on named keys with 403 — held, not readable."""

    def __init__(self):
        super().__init__()
        self.fail_keys: set[str] = set()

    def __call__(self, request):
        key = request.url.path.split("/", 2)[2] if request.url.path.count("/") > 1 else ""
        if request.method == "GET" and key in self.fail_keys:
            self.requests.append((request.method, key))
            return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        return super().__call__(request)


def _local(tmp_path):
    store = LocalFolderStore(tmp_path / "root")

    def spoil(path):
        f = tmp_path / "root" / path
        f.unlink()
        f.mkdir()  # there, but not readable as an object

    return store, spoil, None


def _memory(tmp_path):
    store = spec_store.MemoryStore()
    return store, store.unreadable.add, None


def _s3(tmp_path):
    fake = _SpoilableS3()
    store = spec_store.S3Store(endpoint="http://s3.test", bucket="specs", prefix="box1",
                               access_key="AK", secret_key="SK",
                               transport=httpx.MockTransport(fake))

    def body_reads():
        return sum(1 for m, k in fake.requests if m == "GET" and k)

    return store, lambda path: fake.fail_keys.add(f"box1/{path}"), body_reads


@pytest.fixture(params=[_local, _memory, _s3], ids=["local", "memory", "s3"])
def adapter(request, tmp_path):
    return request.param(tmp_path)


def test_conformance_list_names_path_hash_size_and_carries_no_body(adapter):
    store, _spoil, body_reads = adapter
    assert store.list() == []
    store.put("PRDs/a.md", b"alpha")
    store.put("PRDs/sub/b.md", b"bravo!")
    store.put("other/c.md", b"c")
    before = body_reads() if body_reads else None
    got = store.list("PRDs/")
    assert got == [
        {"path": "PRDs/a.md", "hash": content_hash(b"alpha"), "size": 5},
        {"path": "PRDs/sub/b.md", "hash": content_hash(b"bravo!"), "size": 6},
    ]
    assert {o["path"] for o in store.list()} == {"PRDs/a.md", "PRDs/sub/b.md", "other/c.md"}
    assert store.list("missing/") == []
    if body_reads:
        assert body_reads() == before  # the hash came from metadata; no object was fetched


def test_conformance_get_tells_absent_from_unreadable(adapter):
    store, spoil, _ = adapter
    store.put("held.md", b"held")
    store.put("ok.md", b"fine")
    assert store.get("absent.md") is None
    assert store.exists("ok.md") and not store.exists("absent.md")
    spoil("held.md")
    with pytest.raises(Unreadable):
        store.get("held.md")
    assert store.get("absent.md") is None  # absent is still absent, never an error
    assert store.get("ok.md") == b"fine"  # one unreadable object does not spoil the rest


def test_conformance_put_with_a_wrong_if_hash_is_refused(adapter):
    store, _spoil, _ = adapter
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


def test_conformance_delete_removes_and_an_absent_delete_is_not_an_error(adapter):
    store, _spoil, _ = adapter
    store.put("d.md", b"d")
    store.put("keep.md", b"k")
    store.delete("d.md")
    assert store.get("d.md") is None
    assert [o["path"] for o in store.list()] == ["keep.md"]
    store.delete("d.md")
    store.delete("never.md")


@pytest.mark.parametrize("bad", ["", "/abs", "../up", "a/../b", "a//b", "./a", "a\\b"])
def test_conformance_a_path_that_could_leave_the_root_is_refused(adapter, bad):
    store, _spoil, _ = adapter
    for call in (lambda: store.get(bad), lambda: store.put(bad, b"x"), lambda: store.delete(bad)):
        with pytest.raises(ValueError):
            call()
    assert store.list() == []


def test_conformance_the_same_bytes_are_the_same_hash_in_every_adapter(tmp_path):
    hashes = {make(tmp_path / make.__name__)[0].put("same.md", b"same bytes")
              for make in (_local, _memory, _s3)}
    assert hashes == {content_hash(b"same bytes")}
