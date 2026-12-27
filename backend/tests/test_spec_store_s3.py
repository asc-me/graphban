"""GRPH-3016: `SPEC_STORE` picks the adapter, and the S3-compatible adapter answers the port."""
from __future__ import annotations

import hashlib
import os
import subprocess  # nosec B404 — runs this repo's own interpreter on a fixed argv
import sys
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services import documents as docs
from app.services import sync_storage
from app.spec_store import BlobStore, HashMismatch, S3Store, Unreadable, content_hash, sigv4_headers

BACKEND = Path(__file__).resolve().parents[1]


class FakeS3:
    """An in-memory S3 that answers path-style object and ListObjectsV2 calls; checks a
    SigV4 Authorization header is present on every request."""

    def __init__(self, bucket="specs"):
        self.bucket = bucket
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.requests: list[tuple[str, str]] = []
        self.fail_get: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
        parts = urlsplit(str(request.url))
        segs = parts.path.lstrip("/").split("/", 1)
        assert segs[0] == self.bucket
        key = unquote(segs[1]) if len(segs) > 1 else ""
        self.requests.append((request.method, key))
        if request.method == "GET" and not key:
            return self._list(parse_qs(parts.query))
        if request.method == "PUT":
            body = request.read()
            assert request.headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()
            meta = {k: v for k, v in request.headers.items() if k.startswith("x-amz-meta-")}
            self.objects[key] = (body, meta)
            return httpx.Response(200)
        if request.method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        if key not in self.objects:
            return httpx.Response(404, text="<Error><Code>NoSuchKey</Code></Error>")
        if request.method == "GET" and self.fail_get:
            return httpx.Response(self.fail_get, text="<Error><Code>AccessDenied</Code></Error>")
        body, meta = self.objects[key]
        if request.method == "HEAD":
            return httpx.Response(200, headers={**meta, "content-length": str(len(body))})
        return httpx.Response(200, content=body)

    def _list(self, q):
        prefix = q.get("prefix", [""])[0]
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        start = int(q.get("continuation-token", ["0"])[0])
        page = keys[start:start + 2]  # small pages so pagination is exercised
        more = start + 2 < len(keys)
        items = "".join(f"<Contents><Key>{escape(k)}</Key><Size>{len(self.objects[k][0])}</Size>"
                        f"</Contents>" for k in page)
        tail = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else ""
        xml = ('<?xml version="1.0"?><ListBucketResult '
               'xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
               f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>{items}{tail}"
               "</ListBucketResult>")
        return httpx.Response(200, content=xml.encode())


@pytest.fixture()
def fake():
    return FakeS3()


@pytest.fixture()
def s3(fake):
    return S3Store(endpoint="http://s3.test", bucket="specs", prefix="box1", access_key="AK",
                   secret_key="SK", transport=httpx.MockTransport(fake))


# --- the setting -------------------------------------------------------------------------------

def test_unknown_spec_store_is_refused_naming_the_value():
    with pytest.raises(ValidationError) as e:
        Settings(spec_store="nonsense")
    assert "nonsense" in str(e.value)


def test_unknown_spec_store_stops_start_up_naming_the_value():
    env = {**os.environ, "SPEC_STORE": "nonsense", "DATABASE_URL": "sqlite://"}
    r = subprocess.run([sys.executable, "-c", "import app.main"], cwd=BACKEND, env=env,  # nosec B603
                       capture_output=True, text=True, timeout=120)
    assert r.returncode != 0
    assert "SPEC_STORE='nonsense'" in r.stderr


def test_spec_store_defaults_to_local_and_s3_needs_endpoint_and_bucket(monkeypatch):
    monkeypatch.delenv("SPEC_STORE", raising=False)
    assert Settings().spec_store == "local"
    assert Settings(spec_store=" S3 ", s3_endpoint="http://x", s3_bucket="b").spec_store == "s3"
    with pytest.raises(ValidationError) as e:
        Settings(spec_store="s3", s3_endpoint="http://x")
    assert "S3_BUCKET" in str(e.value)


def test_local_is_todays_blob_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(sync_storage.settings, "spec_store", "local")
    monkeypatch.setattr(sync_storage.settings, "sync_dir", str(tmp_path))
    be = sync_storage.blob_backend()
    data = b"local bytes"
    be.put_bytes(content_hash(data), data)
    h = content_hash(data)
    assert (tmp_path / "blobs" / h[:2] / h).read_bytes() == data


# --- the signer --------------------------------------------------------------------------------

def test_sigv4_matches_the_published_aws_example():
    # AWS S3 docs, "Signature Calculations for the Authorization Header", GET Object example.
    got = sigv4_headers(
        "GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"range": "bytes=0-9"},
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        access_key="AKIAIOSFODNN7EXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # nosec B106 — AWS doc key
        region="us-east-1", amz_date="20130524T000000Z")
    assert got["authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


# --- the adapter answers the port --------------------------------------------------------------

def test_s3_put_get_list_delete(s3, fake):
    h = s3.put("PRDs/a.md", b"alpha")
    assert h == content_hash(b"alpha")
    assert fake.objects["box1/PRDs/a.md"][1]["x-amz-meta-sha256"] == h
    s3.put("PRDs/sub/b.md", b"bravo!")
    s3.put("other/c.md", b"c")
    assert s3.get("PRDs/a.md") == b"alpha"
    assert s3.get("PRDs/none.md") is None
    got = s3.list("PRDs/")
    assert got == [{"path": "PRDs/a.md", "hash": h, "size": 5},
                   {"path": "PRDs/sub/b.md", "hash": content_hash(b"bravo!"), "size": 6}]
    assert {o["path"] for o in s3.list()} == {"PRDs/a.md", "PRDs/sub/b.md", "other/c.md"}
    # a list reads no body: hashes come from metadata
    assert not [r for r in fake.requests[-6:] if r[0] == "GET" and r[1]]
    s3.delete("PRDs/a.md")
    s3.delete("PRDs/a.md")  # absent is not an error
    assert s3.get("PRDs/a.md") is None


def test_s3_object_without_metadata_is_hashed_from_its_bytes(s3, fake):
    fake.objects["box1/x.md"] = (b"foreign", {})
    assert s3.list() == [{"path": "x.md", "hash": content_hash(b"foreign"), "size": 7}]


def test_s3_if_hash_refuses_a_mismatch(s3):
    with pytest.raises(HashMismatch):
        s3.put("a.md", b"one", if_hash=content_hash(b"zzz"))
    h1 = s3.put("a.md", b"one")
    h2 = s3.put("a.md", b"two", if_hash=h1)
    with pytest.raises(HashMismatch) as e:
        s3.put("a.md", b"three", if_hash=h1)
    assert e.value.actual == h2


def test_s3_unreadable_is_not_absent(s3, fake):
    s3.put("a.md", b"one")
    fake.fail_get = 403
    with pytest.raises(Unreadable):
        s3.get("a.md")


def test_s3_paths_cannot_leave_the_prefix(s3):
    for bad in ("../x", "/abs", "a//b", "a/./b"):
        with pytest.raises(ValueError):
            s3.get(bad)


def test_blob_store_writes_blobs_sha256_once(s3, fake):
    blobs = BlobStore(s3)
    data = b"canvas bytes"
    h = content_hash(data)
    blobs.put_bytes(h, data)
    blobs.put_bytes(h, data)
    assert list(fake.objects) == [f"box1/blobs/{h}"]
    assert [r for r in fake.requests if r[0] == "PUT"] == [("PUT", f"box1/blobs/{h}")]
    assert blobs.get_bytes(h) == data
    with pytest.raises(ValueError):
        blobs.put_bytes(h, b"other bytes")


# --- the acceptance: a blob written with SPEC_STORE=s3 is read back by the route ---------------

@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def test_blob_written_with_spec_store_s3_reads_back_from_the_bytes_route(
        client, auth, db, fake, monkeypatch):
    from sqlalchemy import select

    from app.models import Project
    s = sync_storage.settings
    for k, v in {"spec_store": "s3", "s3_endpoint": "http://s3.test", "s3_bucket": "specs",
                 "s3_prefix": "box1", "s3_access_key_id": "AK",
                 "s3_secret_access_key": "SK"}.items():
        monkeypatch.setattr(s, k, v)
    monkeypatch.setattr(sync_storage, "_s3_stores", {})
    monkeypatch.setattr(sync_storage.spec_store, "s3_from_settings", lambda st: S3Store(
        endpoint=st.s3_endpoint, bucket=st.s3_bucket, prefix=st.s3_prefix,
        access_key=st.s3_access_key_id, secret_key=st.s3_secret_access_key,
        transport=httpx.MockTransport(fake)))

    pid = db.scalars(select(Project.id)).first()
    data = b"\x89PNG s3 canvas"
    out = docs.put_blob(db, project_id=pid, kind="canvas", data=data, mime="image/png",
                        screen="home")
    assert out["blob_status"] == "stored"
    assert f"box1/blobs/{content_hash(data)}" in fake.objects
    r = client.get(f"/api/documents/{out['id']}/bytes", headers=auth)
    assert r.status_code == 200
    assert r.content == data
