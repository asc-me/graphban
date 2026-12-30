"""GitHub REST answers kept for conditional reads, across runs and drains (GRPH-3384).

An entry is an ETag and the body it named. It is never an answer by itself: the caller
sends `If-None-Match` and uses the body only when GitHub replies 304, which costs nothing
from the hourly allowance.

Entries live in memory, and on disk under `~/.graphban/github-reads` (`GRAPHBAN_HOME`),
so drains of one repository on one host share them. The disk key holds the GitHub identity
and the repository, so one identity's answers are never offered to another. With no known
identity or remote, nothing goes to disk. Files are owner-only, one per endpoint, written
by rename. A missing, damaged or unwritable store is a full read, never an error.

A file carries the hash of what it holds. One that was cut short, edited or written by
other code does not match and is not read. The callers still check the shape of an entry
that does match, because another gbfleet version may have written it.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

#: The most the store holds. The oldest written entries go first.
MAX_BYTES = 64 * 1024 * 1024
#: A single entry larger than this stays in memory only.
MAX_ENTRY_BYTES = 8 * 1024 * 1024
#: Writes between two looks at the store's size. The first write of a process looks too.
PRUNE_EVERY = 50

_memory: dict[tuple[str, str, str], dict] = {}
_remotes: dict[str, str] = {}
_writes = 0


def reset() -> None:
    """Forget what this process holds. The disk store stays."""
    global _writes
    _memory.clear()
    _remotes.clear()
    _writes = 0


def root() -> Path:
    """Tests replace this."""
    from .client import gban_home

    return gban_home() / "github-reads"


def identity() -> str:
    """Who `gh` reads as, or "" when this process does not know. Spends no GitHub call."""
    from . import github_rate, github_token

    grant = github_token.current()
    if grant is not None:
        return f"app\n{grant.identity}\n{grant.holder}\n{grant.repository}"
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        return "token\n" + hashlib.sha256(token.encode()).hexdigest()
    login = github_rate._budget.identity
    if not login or login == "person" or login.endswith("[bot]") or login.startswith("app:"):
        return ""
    return f"person\n{login}"


def _remote(repo: Path | str) -> str:
    key = str(repo)
    if key not in _remotes:
        url = ""
        try:
            done = subprocess.run(["git", "remote", "get-url", "origin"], cwd=key,
                                  capture_output=True, text=True, timeout=10)
            if done.returncode == 0:
                url = (done.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            url = ""
        _remotes[key] = url
    return _remotes[key]


def _path(repo: Path | str, who: str, endpoint: str) -> Path | None:
    remote = _remote(repo) if who else ""
    if not remote:
        return None
    scope = "\n".join((who, remote, os.environ.get("GH_REPO", "")))
    return (root() / hashlib.sha256(scope.encode()).hexdigest()[:32]
            / (hashlib.sha256(endpoint.encode()).hexdigest()[:32] + ".json"))


def usable_etag(value) -> bool:
    """A stored ETag fit to send as a header: short text with no control character."""
    return (isinstance(value, str) and 0 < len(value) <= 1024
            and value.isascii() and value.isprintable())


def _record(endpoint: str, entry: dict) -> dict:
    """What one file holds: the entry, and the hash that says it is still that entry."""
    entry = json.loads(json.dumps(entry))  # as it reads back, so the hash is of that
    text = json.dumps({"endpoint": endpoint, "entry": entry}, sort_keys=True)
    return {"endpoint": endpoint, "entry": entry,
            "sum": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def load(repo: Path | str, endpoint: str) -> dict | None:
    """The stored entry, or None. The disk copy wins: another drain may have refreshed it.

    A file that is too large, is not this endpoint's record or does not match its hash is
    damage, and is not read."""
    who = identity()
    key = (who, str(repo), endpoint)
    try:
        path = _path(repo, who, endpoint)
        if path is not None and path.stat().st_size <= MAX_ENTRY_BYTES:
            got = json.loads(path.read_text(encoding="utf-8"))
            if (isinstance(got, dict) and isinstance(got.get("entry"), dict)
                    and got == _record(endpoint, got["entry"])):
                return got["entry"]
    except (OSError, ValueError, TypeError, RuntimeError):
        pass
    return _memory.get(key)


def save(repo: Path | str, endpoint: str, entry: dict) -> None:
    global _writes
    who = identity()
    _memory[(who, str(repo), endpoint)] = entry
    try:
        path = _path(repo, who, endpoint)
        if path is None:
            return
        data = json.dumps(_record(endpoint, entry)).encode("utf-8")
        if len(data) > min(MAX_ENTRY_BYTES, MAX_BYTES):
            path.unlink(missing_ok=True)
            return
        for directory in (path.parent.parent, path.parent):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(directory, 0o700)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")  # 0600
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        if _writes % PRUNE_EVERY == 0:
            _prune(path.parent.parent)
        _writes += 1
    except (OSError, ValueError, TypeError, RuntimeError):
        pass


def drop(repo: Path | str, endpoint: str) -> None:
    who = identity()
    _memory.pop((who, str(repo), endpoint), None)
    try:
        path = _path(repo, who, endpoint)
        if path is not None:
            path.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass


def _prune(base: Path) -> None:
    found = []
    for path in base.glob("*/*"):
        try:
            stat = path.stat()
        except OSError:
            continue  # another drain removed it
        found.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in found)
    for _, size, path in sorted(found):
        if total <= MAX_BYTES:
            return
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        total -= size


def without_tokens(body: str) -> str:
    """`body` with every `*token` key removed. A repository object embedded in a pull can
    carry `temp_clone_token`; no reader here uses it, and the store holds no token."""
    if "token" not in body:
        return body

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if not k.lower().endswith("token")}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    try:
        return json.dumps(clean(json.loads(body)))
    except ValueError:
        return ""
