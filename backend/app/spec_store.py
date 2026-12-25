"""The storage port (GRPH-P142 "Storage port"): one interface every document store answers.

`SpecStore` replaces `drive_sync.SyncBackend`. Four calls, by path:

- `list(prefix)` -> `[{path, hash, size}]` for each object under the prefix, never a body.
- `get(path)` -> the bytes, or `None` when the object is absent. A store that holds the object
  but cannot read it raises `Unreadable`: absent and unreadable are different answers.
- `put(path, data, if_hash=None)` writes and returns the new hash. With `if_hash` it refuses
  (`HashMismatch`) when the stored object's hash is not that one, an absent object included.
- `delete(path)` removes the object; deleting an absent object is not an error.

A path is relative, `/`-separated, with no empty, `.` or `..` segment. A hash is the sha256 hex
of the stored bytes, so the same bytes are the same hash in every adapter.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import TypedDict


class ObjectInfo(TypedDict, total=False):
    path: str
    hash: str | None
    size: int
    error: str  # only on a listed object whose bytes could not be read to hash


class StoreError(Exception):
    """A store call that did not do what it was asked."""


class Unreadable(StoreError):
    """The object is there, but the store could not read it."""


class HashMismatch(StoreError):
    """`put(..., if_hash=...)` refused: the stored object's hash is not `if_hash`."""

    def __init__(self, path: str, expected: str, actual: str | None):
        self.path, self.expected, self.actual = path, expected, actual
        held = actual if actual is not None else "no object"
        super().__init__(f"{path}: expected hash {expected}, store holds {held}")


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_path(path: str) -> str:
    """The normalized path, or ValueError for one that could leave the store's root."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise ValueError(f"not a store path: {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"not a store path: {path!r}")
    return str(PurePosixPath(*parts))


class SpecStore:
    """The port. An adapter overrides all four calls and sets `name`."""

    name = "store"

    def list(self, prefix: str = "") -> list[ObjectInfo]:
        raise NotImplementedError

    def get(self, path: str) -> bytes | None:
        raise NotImplementedError

    def put(self, path: str, data: bytes, if_hash: str | None = None) -> str:
        raise NotImplementedError

    def delete(self, path: str) -> None:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        """Whether an object is at `path`. An adapter may answer without reading the body."""
        return self.get(path) is not None


_TMP = ".tmp"


class LocalFolderStore(SpecStore):
    """Objects are files under `root`; the path is the file's path relative to it."""

    name = "local-folder"

    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)

    def _file(self, path: str) -> Path:
        return self.root / check_path(path)

    def list(self, prefix: str = "") -> list[ObjectInfo]:
        out: list[ObjectInfo] = []
        # Walk only the directory the prefix names; the rest of the root is not read.
        head = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
        base = self._file(head) if head else self.root
        if not base.is_dir():
            return out  # a read creates nothing
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.name.endswith(_TMP):
                continue
            rel = p.relative_to(self.root).as_posix()
            if not rel.startswith(prefix):
                continue
            info: ObjectInfo = {"path": rel, "hash": None, "size": 0}
            try:
                info["size"] = p.stat().st_size
                info["hash"] = content_hash(p.read_bytes())
            except OSError as e:
                info["error"] = f"{type(e).__name__}: {e.strerror or e}"
            out.append(info)
        return out

    def get(self, path: str) -> bytes | None:
        p = self._file(path)
        try:
            return p.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise Unreadable(f"{path}: {type(e).__name__}: {e.strerror or e}") from e

    def put(self, path: str, data: bytes, if_hash: str | None = None) -> str:
        p = self._file(path)
        if if_hash is not None:
            current = self.get(path)
            actual = content_hash(current) if current is not None else None
            if actual != if_hash:
                raise HashMismatch(path, if_hash, actual)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + _TMP)
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return content_hash(data)

    def delete(self, path: str) -> None:
        self._file(path).unlink(missing_ok=True)


# --- S3-compatible adapter (GRPH-3016) ---------------------------------------------------------
#
# Path-style requests (`<endpoint>/<bucket>/<key>`) signed with AWS Signature V4, so any
# S3-compatible store answers (AWS, MinIO, R2, Ceph). httpx is already a dependency; the signer
# is the documented algorithm and is pinned to AWS's published example in the tests.

_SHA_META = "x-amz-meta-sha256"
_EMPTY_SHA = hashlib.sha256(b"").hexdigest()


def _sign(key: bytes, msg: str) -> bytes:
    import hmac

    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _uri_encode(s: str, *, keep_slash: bool) -> str:
    from urllib.parse import quote

    return quote(s, safe="-_.~/" if keep_slash else "-_.~")


def sigv4_headers(method: str, url: str, headers: dict[str, str], payload_hash: str, *,
                  access_key: str, secret_key: str, region: str, amz_date: str,
                  service: str = "s3") -> dict[str, str]:
    """`headers` plus `x-amz-date`, `x-amz-content-sha256` and `Authorization` (SigV4).

    Every header passed in is signed; `host` is taken from the URL when absent.
    """
    import hmac
    from urllib.parse import parse_qsl, urlsplit

    parts = urlsplit(url)
    out = {k.lower(): v for k, v in headers.items()}
    out.setdefault("host", parts.netloc)
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_hash
    names = sorted(out)
    canonical_headers = "".join(f"{n}:{' '.join(str(out[n]).split())}\n" for n in names)
    signed = ";".join(names)
    query = "&".join(
        f"{_uri_encode(k, keep_slash=False)}={_uri_encode(v, keep_slash=False)}"
        for k, v in sorted(parse_qsl(parts.query, keep_blank_values=True)))
    canonical = "\n".join([method, parts.path or "/", query, canonical_headers, signed,
                           payload_hash])
    day = amz_date[:8]
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    k = _sign(_sign(_sign(_sign(f"AWS4{secret_key}".encode(), day), region), service),
              "aws4_request")
    signature = hmac.new(k, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    out["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={signed}, Signature={signature}")
    return out


class S3Store(SpecStore):
    """Objects are keys `<prefix>/<path>` in one bucket of an S3-compatible store.

    The sha256 of the bytes is written as object metadata on `put`, so `list` reports it from a
    HEAD instead of reading the body; an object written by something else (no metadata) is read
    once to hash it. `put(..., if_hash=...)` compares then writes, as the local adapter does.
    """

    name = "s3"

    def __init__(self, *, endpoint: str, bucket: str, prefix: str = "", region: str = "us-east-1",
                 access_key: str = "", secret_key: str = "", transport=None,
                 timeout: float = 30.0):
        import httpx

        if not endpoint or not bucket:
            raise ValueError("an s3 store needs an endpoint and a bucket")
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.region = region or "us-east-1"
        self.access_key, self.secret_key = access_key, secret_key
        self._client = httpx.Client(transport=transport, timeout=timeout)

    # -- wire ------------------------------------------------------------------------------
    def _key(self, path: str) -> str:
        path = check_path(path)
        return f"{self.prefix}/{path}" if self.prefix else path

    def _url(self, key: str = "") -> str:
        base = f"{self.endpoint}/{_uri_encode(self.bucket, keep_slash=False)}"
        return f"{base}/{_uri_encode(key, keep_slash=True)}" if key else base

    def _request(self, method: str, url: str, *, params: dict | None = None,
                 data: bytes = b"", headers: dict | None = None):
        import datetime

        import httpx

        if params:
            url = str(httpx.URL(url, params=params))
        payload_hash = hashlib.sha256(data).hexdigest() if data else _EMPTY_SHA
        amz_date = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        signed = sigv4_headers(method, url, headers or {}, payload_hash,
                               access_key=self.access_key, secret_key=self.secret_key,
                               region=self.region, amz_date=amz_date)
        try:
            return self._client.request(method, url, content=data or None, headers=signed)
        except httpx.HTTPError as e:
            raise Unreadable(f"{self.name} {method} {url}: {type(e).__name__}: {e}") from e

    def _fail(self, resp, what: str) -> StoreError:
        return Unreadable(f"{what}: {self.name} answered {resp.status_code} "
                          f"{resp.text[:200].strip()}")

    def _head_hash(self, key: str) -> tuple[bool, str | None]:
        resp = self._request("HEAD", self._url(key))
        if resp.status_code == 404:
            return False, None
        if resp.status_code >= 300:
            raise self._fail(resp, key)
        return True, resp.headers.get(_SHA_META)

    # -- port ------------------------------------------------------------------------------
    def exists(self, path: str) -> bool:
        return self._head_hash(self._key(path))[0]

    def list(self, prefix: str = "") -> list[ObjectInfo]:
        import xml.etree.ElementTree as ET  # nosec B405 — parses the configured store's reply

        root = f"{self.prefix}/" if self.prefix else ""
        params = {"list-type": "2", "prefix": root + prefix}
        out: list[ObjectInfo] = []
        while True:
            resp = self._request("GET", self._url(), params=params)
            if resp.status_code >= 300:
                raise self._fail(resp, f"list {prefix!r}")
            doc = ET.fromstring(resp.content)  # nosec B314
            ns = doc.tag[: doc.tag.index("}") + 1] if doc.tag.startswith("{") else ""
            for c in doc.iter(f"{ns}Contents"):
                key = c.findtext(f"{ns}Key") or ""
                rel = key[len(root):]
                if not rel or rel.endswith("/"):
                    continue
                info: ObjectInfo = {"path": rel, "hash": None,
                                    "size": int(c.findtext(f"{ns}Size") or 0)}
                try:
                    _, digest = self._head_hash(key)
                    if digest is None:
                        body = self.get(rel)
                        digest = content_hash(body) if body is not None else None
                    info["hash"] = digest
                except StoreError as e:
                    info["error"] = str(e)
                out.append(info)
            token = doc.findtext(f"{ns}NextContinuationToken")
            if (doc.findtext(f"{ns}IsTruncated") or "").lower() != "true" or not token:
                return out
            params = {**params, "continuation-token": token}

    def get(self, path: str) -> bytes | None:
        resp = self._request("GET", self._url(self._key(path)))
        if resp.status_code == 404:
            return None
        if resp.status_code >= 300:
            raise self._fail(resp, path)
        return resp.content

    def put(self, path: str, data: bytes, if_hash: str | None = None) -> str:
        key = self._key(path)
        digest = content_hash(data)
        if if_hash is not None:
            exists, actual = self._head_hash(key)
            if exists and actual is None:
                current = self.get(path)
                actual = content_hash(current) if current is not None else None
            if actual != if_hash:
                raise HashMismatch(path, if_hash, actual)
        resp = self._request("PUT", self._url(key), data=data,
                             headers={_SHA_META: digest,
                                      "content-type": "application/octet-stream"})
        if resp.status_code >= 300:
            raise self._fail(resp, f"put {path}")
        return digest

    def delete(self, path: str) -> None:
        resp = self._request("DELETE", self._url(self._key(path)))
        if resp.status_code >= 300 and resp.status_code != 404:
            raise self._fail(resp, f"delete {path}")


class PrefixedStore(SpecStore):
    """A view of `store` under `prefix/` (GRPH-3017): one project's root in a shared store.

    Paths in and out are relative to the prefix, so the sync engine reads `PRDs/...` whichever
    adapter holds it.
    """

    def __init__(self, store: SpecStore, prefix: str):
        self.store = store
        self.prefix = check_path(prefix)
        self.name = store.name

    def _p(self, path: str) -> str:
        return f"{self.prefix}/{check_path(path)}"

    def list(self, prefix: str = "") -> list[ObjectInfo]:
        root = f"{self.prefix}/"
        out: list[ObjectInfo] = []
        for obj in self.store.list(root + prefix):
            out.append({**obj, "path": obj["path"][len(root):]})
        return out

    def get(self, path: str) -> bytes | None:
        return self.store.get(self._p(path))

    def put(self, path: str, data: bytes, if_hash: str | None = None) -> str:
        return self.store.put(self._p(path), data, if_hash=if_hash)

    def delete(self, path: str) -> None:
        self.store.delete(self._p(path))

    def exists(self, path: str) -> bool:
        return self.store.exists(self._p(path))


_SHA_KEY = re.compile(r"[0-9a-f]{64}")


class BlobStore:
    """Content-addressed blobs on any `SpecStore`, at `blobs/<sha256>` (GRPH-3016).

    The interface `documents.put_blob` / `read_blob` call: `put_bytes(key, data)` and
    `get_bytes(key)` -> bytes or None. A second put of a stored hash writes nothing.

    `fanout=True` is the box's local blob directory layout, `<aa>/<sha256>` (the first two hex
    characters as a folder), so the copy command (GRPH-3019) reads and writes it as the same
    set of blobs an S3 bucket holds flat.
    """

    def __init__(self, store: SpecStore, subdir: str = "blobs", *, fanout: bool = False):
        self.store = store
        self.subdir = subdir
        self.fanout = fanout
        self.name = store.name

    def _path(self, key: str) -> str:
        if not _SHA_KEY.fullmatch(key or ""):
            raise ValueError(f"not a sha256 key: {key!r}")
        parts = [self.subdir] if self.subdir else []
        if self.fanout:
            parts.append(key[:2])
        parts.append(key)
        return "/".join(parts)

    def keys(self) -> list[str]:
        """Every blob key this store holds, sorted. An object under the blob prefix that is not
        at a blob's path (a stray file, a temp file) is not a blob and is not listed."""
        prefix = f"{self.subdir}/" if self.subdir else ""
        out = []
        for info in self.store.list(prefix):
            key = info["path"].rsplit("/", 1)[-1]
            if _SHA_KEY.fullmatch(key) and info["path"] == self._path(key):
                out.append(key)
        return sorted(out)

    def has(self, key: str) -> bool:
        return self.store.exists(self._path(key))

    def put_bytes(self, key: str, data: bytes) -> None:
        if content_hash(data) != key:
            raise ValueError(f"blob bytes do not hash to {key}")
        if self.store.exists(self._path(key)):
            return  # immutable: the same hash is the same bytes
        self.store.put(self._path(key), data)

    def get_bytes(self, key: str) -> bytes | None:
        return self.store.get(self._path(key))


SPEC_STORES = ("local", "s3")


def s3_from_settings(settings) -> S3Store:
    return S3Store(endpoint=settings.s3_endpoint, bucket=settings.s3_bucket,
                   prefix=settings.s3_prefix, region=settings.s3_region,
                   access_key=settings.s3_access_key_id,
                   secret_key=settings.s3_secret_access_key)


class MemoryStore(SpecStore):
    """Objects in a dict. For tests and for a dry run; nothing outlives the process.

    It ships with the port's conformance suite (`tests/test_spec_store.py`, GRPH-3020) and
    passes it like any other adapter. A path in `unreadable` is held but cannot be read: `get`
    raises `Unreadable` and `list` names it with an `error` and no hash, as a disk or a bucket
    would answer for an object it holds and cannot read."""

    name = "memory"

    def __init__(self, objects: dict[str, bytes] | None = None):
        self.objects: dict[str, bytes] = {}
        self.unreadable: set[str] = set()
        for path, data in (objects or {}).items():
            self.put(path, data)

    def list(self, prefix: str = "") -> list[ObjectInfo]:
        out: list[ObjectInfo] = []
        for p, d in sorted(self.objects.items()):
            if not p.startswith(prefix):
                continue
            if p in self.unreadable:
                out.append({"path": p, "hash": None, "size": len(d),
                            "error": f"{p}: held but unreadable"})
            else:
                out.append({"path": p, "hash": content_hash(d), "size": len(d)})
        return out

    def get(self, path: str) -> bytes | None:
        path = check_path(path)
        if path in self.unreadable and path in self.objects:
            raise Unreadable(f"{path}: held but unreadable")
        return self.objects.get(path)

    def put(self, path: str, data: bytes, if_hash: str | None = None) -> str:
        path = check_path(path)
        if if_hash is not None:
            current = self.get(path)
            actual = content_hash(current) if current is not None else None
            if actual != if_hash:
                raise HashMismatch(path, if_hash, actual)
        self.objects[path] = bytes(data)
        self.unreadable.discard(path)
        return content_hash(data)

    def delete(self, path: str) -> None:
        path = check_path(path)
        self.objects.pop(path, None)
        self.unreadable.discard(path)

    def exists(self, path: str) -> bool:
        return check_path(path) in self.objects


# --- The copy command (GRPH-3019) --------------------------------------------------------------
#
#   python -m app.spec_store copy --from local --to s3
#
# Copies every blob under `blobs/` from one adapter to the other and skips one the target already
# holds (a blob is immutable: the same key is the same bytes). Run it on the box before switching
# SPEC_STORE, and again after, as often as wanted: a second run copies nothing.


class CopyResult(TypedDict):
    copied: int
    skipped: int
    failed: list[str]


def copy_blobs(source: BlobStore, target: BlobStore) -> CopyResult:
    """Copy every blob `source` holds into `target`, skipping one `target` already holds.

    A source blob that is gone by the time it is read, unreadable, or whose bytes no longer hash
    to its key is not copied; it is named in `failed` and the rest still copy.
    """
    result: CopyResult = {"copied": 0, "skipped": 0, "failed": []}
    for key in source.keys():
        if target.has(key):
            result["skipped"] += 1
            continue
        try:
            data = source.get_bytes(key)
            if data is None:
                raise Unreadable(f"{key}: absent when read")
            target.put_bytes(key, data)
        except (StoreError, ValueError) as e:
            result["failed"].append(f"{key}: {e}")
            continue
        result["copied"] += 1
    return result


def _local_blob_dir() -> str:
    """The box's blob directory: the Specs storage setting when one is saved, else
    `<SYNC_DIR>/blobs` — the directory `sync_storage.blob_backend` uses with SPEC_STORE=local."""
    from app.services import sync_storage

    try:
        from app.db import SessionLocal

        with SessionLocal() as db:
            return sync_storage.blob_dir(sync_storage._row(db))
    except Exception:  # noqa: BLE001 — no database reachable: the settings default still names it
        return sync_storage.blob_dir(None)


def blob_store_for(adapter: str, settings=None) -> BlobStore:
    """The blob store an adapter name means on this box: `local` the blob directory, in its
    `<aa>/<sha256>` layout; `s3` the bucket the S3_* settings name, whatever SPEC_STORE says."""
    if settings is None:
        from app.config import settings
    if adapter == "local":
        return BlobStore(LocalFolderStore(_local_blob_dir()), subdir="", fanout=True)
    if adapter == "s3":
        missing = [n for n, v in (("S3_ENDPOINT", settings.s3_endpoint),
                                  ("S3_BUCKET", settings.s3_bucket)) if not (v or "").strip()]
        if missing:
            raise ValueError(f"the s3 adapter needs {' and '.join(missing)}")
        return BlobStore(s3_from_settings(settings))
    raise ValueError(f"{adapter!r} is not a store; use {' or '.join(SPEC_STORES)}")


def _say(line: str, stream) -> None:
    """A line for the person at the terminal running the command — like `app/cli.py`, not a
    log record. This module is imported on the boot path, where nothing may `print`
    (test_observability); the command only runs under `python -m`, so it writes to the stream."""
    stream.write(line + "\n")


def main(argv: list[str] | None = None, *, stores=None) -> int:
    """`copy --from <adapter> --to <adapter>`. `stores` maps adapter names to blob stores in
    place of `blob_store_for`, for a test."""
    names = tuple(stores) if stores is not None else SPEC_STORES
    parser = argparse.ArgumentParser(prog="python -m app.spec_store")
    sub = parser.add_subparsers(dest="command", required=True)
    cp = sub.add_parser("copy", help="copy every object under blobs/ from one adapter to another")
    cp.add_argument("--from", dest="source", required=True, choices=names)
    cp.add_argument("--to", dest="target", required=True, choices=names)
    args = parser.parse_args(argv)

    if args.source == args.target:
        _say(f"--from and --to are both {args.source}; nothing to copy", sys.stderr)
        return 2
    build = stores.__getitem__ if stores is not None else blob_store_for
    try:
        source, target = build(args.source), build(args.target)
    except ValueError as e:
        _say(str(e), sys.stderr)
        return 2
    result = copy_blobs(source, target)
    _say(f"copied {result['copied']}, skipped {result['skipped']}"
         + (f", failed {len(result['failed'])}" if result["failed"] else ""), sys.stdout)
    for line in result["failed"]:
        _say(f"failed: {line}", sys.stderr)
    return 1 if result["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
