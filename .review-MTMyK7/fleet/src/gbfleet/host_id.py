"""One random id for this machine, saved in the gbfleet state directory (GRPH-2596).

Drawn once from the operating system's secure random source (`secrets.token_hex` reads
`os.urandom`) with 64 bits, and read back on every later start. It is not derived from
the hostname: two machines can report the same one. Wiping the state directory makes
this machine a new host; it does not try to take an id it no longer has.

The server may still refuse the saved id when another live host already declared it
(a clone that copied this file). The caller draws one new id then, and this module
forgets the old one.

`host-proof` is the secret the server returned the last time it accepted this id.
A restart registers a new agent and sends the secret, so the saved id is accepted
while the old row is still live. The secret is rotated on every accept; a copy
from before that rotation is refused.
"""
from __future__ import annotations

import os
import secrets
from pathlib import Path

#: 8 bytes is 64 bits, the floor the host id is drawn at. `token_hex` returns twice
#: that many characters. Longer hex still loads: a wider draw later is the same id.
ID_BYTES = 8
FILE_NAME = "host-id"
#: The secret the server returned with the last accepted declaration of FILE_NAME.
#: A restart sends it; a clone that copied it is refused once the holder has rotated it.
PROOF_FILE = "host-proof"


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


def _write(directory: Path, name: str, text: str) -> None:
    """Write `text` over `name` in `directory`. The previous file is not kept beside it."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    tmp = directory / f".{name}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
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


def save(directory: Path, host_id: str) -> None:
    """Write `host_id` over whatever was there. The previous id is not kept beside it."""
    _write(directory, FILE_NAME, host_id)


def read_proof(directory: Path) -> str | None:
    """The saved restart secret, or None when the file is missing or not a secret."""
    try:
        text = (Path(directory) / PROOF_FILE).read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return text if _valid(text) else None


def save_proof(directory: Path, proof: str) -> None:
    """Write the secret the server just returned. The previous one no longer matches."""
    _write(directory, PROOF_FILE, proof)


def clear_proof(directory: Path) -> None:
    """Forget the secret. A new id must not present the secret of the id it replaced."""
    try:
        (Path(directory) / PROOF_FILE).unlink()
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
