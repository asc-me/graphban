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

import hashlib
import os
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
