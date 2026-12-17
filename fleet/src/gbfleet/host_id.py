"""One random id for this machine, saved in the gbfleet state directory (GRPH-2596).

Drawn once from the operating system's secure random source (`secrets.token_hex` reads
`os.urandom`) with 64 bits, and read back on every later start. It is not derived from
the hostname: two machines can report the same one. Wiping the state directory makes
this machine a new host; it does not try to take an id it no longer has.

The server may still refuse the saved id when another live host already declared it
(a clone that copied this file). The caller draws one new id then, and this module
forgets the old one.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

#: 8 bytes is 64 bits, the floor the host id is drawn at. `token_hex` returns twice
#: that many characters. Longer hex still loads: a wider draw later is the same id.
ID_BYTES = 8
FILE_NAME = "host-id"


def new_id() -> str:
    """A fresh id. Not the hostname, and not derived from anything this machine reports."""
    return secrets.token_hex(ID_BYTES)


def path(directory: Path) -> Path:
    return Path(directory) / FILE_NAME


def _valid(text: str) -> bool:
    return len(text) >= ID_BYTES * 2 and len(text) % 2 == 0 and all(
        c in "0123456789abcdef" for c in text)


def read(directory: Path) -> str | None:
    """The saved id, or None when the file is missing or not an id (corrupt is not reused)."""
    try:
        text = path(directory).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return text if _valid(text) else None


def save(directory: Path, host_id: str) -> None:
    """Write `host_id` over whatever was there. The previous id is not kept beside it."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = path(directory)
    tmp = directory / f".{FILE_NAME}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(host_id + "\n")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def load_or_create(directory: Path) -> str:
    """The saved id, created and saved on the first call. A restart returns the same one."""
    found = read(directory)
    if found:
        return found
    fresh = new_id()
    save(directory, fresh)
    return fresh


def replace(directory: Path | None) -> str:
    """One new id. When `directory` is set, it replaces the saved id; the old one is gone."""
    fresh = new_id()
    if directory is not None:
        save(directory, fresh)
    return fresh
