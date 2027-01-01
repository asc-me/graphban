"""Reading a contribution target with the watcher person's GitHub login (GRPH-3556, P170).

The target repository is read and written with the GitHub login of the person who runs the
watcher, on that machine. The Graphban server never holds that login: the watcher checks
whether `gh` on this host can read the target and reports only the outcome and the time it
checked. A refused login reports the target unreadable, never up to date.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

#: What `gh` says when it holds no usable credential. Lower case; matched as substrings.
_NO_AUTH_MARKS = (
    "gh auth login",
    "populate the gh_token",
    "not logged into any github host",
    "bad credentials",
    "http 401",
    "authentication",
)


@dataclass(frozen=True)
class TargetReading:
    """What a read of one target found. `detail` stays local; only the outcome and time go
    to the server."""

    readable: bool
    checked_at: str
    detail: str


def wall_now() -> datetime:
    """The clock a read's time is stamped from. Tests replace this; the watcher does not."""
    return datetime.now(timezone.utc)


def _stamp() -> str:
    return wall_now().astimezone(timezone.utc).isoformat()


def _github_slug(address: str) -> str:
    """`owner/name` for a github.com address; empty for anything else."""
    from .mcp import normalize_remote

    parts = [part for part in normalize_remote(address or "").split("/") if part]
    if len(parts) == 3 and parts[0] == "github.com":
        return f"{parts[1]}/{parts[2]}"
    return ""


def local_origin(repo_path: Path | str) -> str:
    """The checkout's `origin` as `host/owner/name`, or "" when it has none."""
    from .mcp import normalize_remote

    try:
        done = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if done.returncode != 0:
        return ""
    return normalize_remote((done.stdout or "").strip())


def read_target(target_repo: str, *, repo_path: Path | str = ".",
                timeout: float = 30.0) -> TargetReading:
    """Ask the local `gh` login whether the target repository can be read, and stamp when.

    `gh` inherits this machine's environment and stored login: no server-supplied token is
    used and the login is never returned. Any failure — refused login, no `gh`, timeout,
    rate limit — reads as unreadable, never as an up-to-date target.
    """
    from . import github_token

    checked = _stamp()
    slug = _github_slug(target_repo)
    if not slug:
        return TargetReading(False, checked, "target is not a github.com repository")
    refused = github_token.refused_gh(("api", f"repos/{slug}", "--jq", ".full_name"))
    if refused is not None:
        done = refused
    else:
        try:
            done = subprocess.run(
                ["gh", "api", f"repos/{slug}", "--jq", ".full_name"],
                cwd=str(repo_path), capture_output=True, text=True, timeout=timeout,
                env=github_token.env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return TargetReading(False, checked, f"gh could not be run: {type(exc).__name__}")
    if done.returncode == 0:
        return TargetReading(True, checked, "read")
    said = f"{getattr(done, 'stderr', '') or ''}\n{getattr(done, 'stdout', '') or ''}".lower()
    if github_token.HOLDER_REFUSED in said:
        return TargetReading(False, checked, "GitHub holder refused")
    if any(mark in said for mark in _NO_AUTH_MARKS):
        return TargetReading(False, checked, "GitHub login refused")
    if "rate limit" in said:
        return TargetReading(False, checked, "GitHub rate limit")
    return TargetReading(False, checked, f"gh exited {done.returncode}")
