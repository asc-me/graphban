"""Preparing a contribution: a branch from the target holding only picked tickets (GRPH-3566, P170).

A person picks finished tickets on the Contributions page. The server stores that request
and the watcher, on this machine, builds a branch from the current target branch with
those tickets' commits replayed onto it. Never-sent paths and the files Graphban writes
into a checkout are left out of the prepared tree. The watcher reports the file list,
size, plain-language title and description, and the exact version of every file, so the
server can show the preview and remember what was sent.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Callable

from . import upstream_sync

#: Files Graphban writes into a checkout (see cli/src/gban/gitignore.py). They are state
#: and credentials for the local tool, never part of a contribution.
GRAPH_BAN_FILES = (
    ".mcp.json",
    ".cursor/mcp.json",
    ".cursor/graphban-claim.json",
    ".grok/config.toml",
    ".grok/mcp.json",
    ".agents/mcp_config.json",
)
GRAPH_BAN_PREFIXES = (
    ".graphban/",
    ".gbfleet-",
    ".cursor/hooks/",
    ".grok/hooks/",
    ".swamp/",
    "graphban-swamp/",
)


class ContributeError(RuntimeError):
    """A contribution could not be prepared; the message says why, locally."""


def _git(repo_path: Path | str, *args: str, env: dict | None = None, timeout: float = 120.0):
    return upstream_sync._git(repo_path, *args, timeout=timeout, env=env)


def _git_env() -> dict:
    from .worktree import git_env

    env = dict(git_env(Path("."), base=dict(os.environ)) or os.environ)
    env.update({"GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0"})
    return env


def _matches_path(path: str, pattern: str) -> bool:
    p = str(pattern or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    if not p:
        return False
    if p == path or path.startswith(p.rstrip("/") + "/"):
        return True
    if any(ch in p for ch in "*?["):
        return fnmatch.fnmatchcase(path, p)
    return False


def is_excluded(path: str, never_sent: list[str] | tuple[str, ...]) -> bool:
    """Whether `path` is a never-sent path or one of Graphban's own checkout files."""
    if any(_matches_path(path, pattern) for pattern in (never_sent or ())):
        return True
    if path in GRAPH_BAN_FILES:
        return True
    return any(path == prefix.rstrip("/") or path.startswith(prefix)
               for prefix in GRAPH_BAN_PREFIXES)


def _names(subject: str, key: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_-]){re.escape(key)}(?![A-Za-z0-9_])",
                     subject or "") is not None


def ticket_commits(repo_path: Path | str, integration_ref: str,
                   item_keys: list[str]) -> tuple[list[str], list[str]]:
    """The integration commits belonging to the picked tickets, oldest first, and any keys
    with no commit naming them. Read from commit subjects, the same convention the ledger
    and the supervisor use to attribute work."""
    done = _git(repo_path, "log", "--reverse", "--format=%H%x09%s", integration_ref)
    if done.returncode != 0:
        raise ContributeError("the integration branch commits could not be read")
    selected: list[str] = []
    found: set[str] = set()
    for line in (done.stdout or "").splitlines():
        sha, _, subject = line.partition("\t")
        if not sha:
            continue
        named = [key for key in item_keys if _names(subject, key)]
        if not named:
            continue
        found.update(named)
        if sha not in selected:
            selected.append(sha)
    missing = [key for key in item_keys if key not in found]
    return selected, missing


def _strip_box_links(text: str, box_url: str = "") -> str:
    base = (box_url or "").rstrip("/")
    if base:
        def replace(match: re.Match) -> str:
            label, url = match.group(1), match.group(2)
            if url.startswith(base) or url.startswith("/"):
                return label
            return match.group(0)
        text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", replace, text)
        text = text.replace(base, "")
    else:
        text = re.sub(
            r"\[([^\]]+)\]\((?:(?:https?://[^)]*graphban[^)]*)|(?:/[^)]*))\)",
            r"\1", text,
        )
    return text


def plain_text(text: str, *, keys: list[str] | tuple[str, ...] = (),
               box_url: str = "") -> str:
    """Plain language for the target: no ticket ids and no links back to this box."""
    value = _strip_box_links(str(text or ""), box_url)
    tags = sorted({key.rsplit("-", 1)[0] for key in keys if "-" in key})
    for key in sorted(set(keys), key=len, reverse=True):
        value = re.sub(
            rf"(?<![A-Za-z0-9_-]){re.escape(key)}(?![A-Za-z0-9_])", "", value)
    for tag in tags:
        value = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(tag)}-[A-Z]?\d+\b", "", value)
    value = re.sub(r"\(\s*\)", "", value)
    value = re.sub(r"[ \t]+([,.;:])", r"\1", value)
    value = re.sub(r"[ \t]{2,}", " ", value)
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def preview_title(items: list[dict], *, box_url: str = "", fallback: str = "") -> str:
    keys = [str(item.get("id") or "") for item in items if item.get("id")]
    titles = [
        plain_text(str(item.get("title") or ""), keys=keys, box_url=box_url).strip()
        for item in items
    ]
    titles = [title for title in titles if title]
    if not titles:
        return fallback or "Contribution"
    if len(titles) == 1:
        return titles[0]
    return f"{titles[0]} and {len(titles) - 1} more"


def preview_description(items: list[dict], *, box_url: str = "") -> str:
    keys = [str(item.get("id") or "") for item in items if item.get("id")]
    sections: list[str] = []
    for item in items:
        title = plain_text(str(item.get("title") or ""), keys=keys, box_url=box_url).strip()
        body = plain_text(str(item.get("description") or ""), keys=keys,
                          box_url=box_url).strip()
        if title and body:
            sections.append(f"{title}\n\n{body}")
        elif title or body:
            sections.append(title or body)
    return "\n\n".join(sections)


def _changed_paths(repo_path: Path | str, target: str, head: str = "HEAD") -> list[str]:
    done = _git(repo_path, "diff", "--name-only", "-z", "--no-renames", target, head)
    if done.returncode != 0:
        raise ContributeError("the prepared changes could not be read")
    return [path for path in (done.stdout or "").split("\0") if path]


def _filter_excluded(repo_path: Path | str, target_commit: str,
                     never_sent: list[str] | tuple[str, ...], env: dict) -> None:
    removed: list[str] = []
    for path in _changed_paths(repo_path, target_commit):
        if is_excluded(path, never_sent):
            removed.append(path)
    if not removed:
        return
    for path in removed:
        exists = _git(repo_path, "cat-file", "-e", f"{target_commit}:{path}")
        if exists.returncode == 0:
            restored = _git(repo_path, "checkout", target_commit, "--", path, env=env)
        else:
            restored = _git(repo_path, "rm", "-f", "--ignore-unmatch", "-q", "--", path,
                            env=env)
        if restored.returncode != 0:
            raise ContributeError(f"could not leave {path} out of the prepared branch")
    staged = _git(repo_path, "diff", "--cached", "--quiet", env=env)
    if staged.returncode != 0:
        amended = _git(repo_path, "-c", "commit.gpgsign=false", "commit", "--amend",
                       "--no-edit", "--allow-empty", env=env)
        if amended.returncode != 0:
            tail = ((amended.stderr or amended.stdout or "").strip().splitlines() or [""])[-1]
            raise ContributeError(f"could not finish the prepared branch: {tail[:160]}")


def _numstat(repo_path: Path | str, target: str, head: str = "HEAD") -> list[dict]:
    done = _git(repo_path, "diff", "--numstat", "-z", "--no-renames", target, head)
    if done.returncode != 0:
        raise ContributeError("the prepared change sizes could not be read")
    files: list[dict] = []
    for chunk in (done.stdout or "").split("\0"):
        if not chunk:
            continue
        parts = chunk.split("\t")
        if len(parts) != 3:
            raise ContributeError("the changed file list was not readable")
        added, deleted, path = parts
        try:
            additions = int(added) if added != "-" else 0
            deletions = int(deleted) if deleted != "-" else 0
        except ValueError as exc:
            raise ContributeError("the changed file sizes were not readable") from exc
        files.append({"path": path, "additions": additions, "deletions": deletions})
    files.sort(key=lambda entry: entry["path"])
    return files


def _blob_version(repo_path: Path | str, revision: str, path: str) -> str:
    done = _git(repo_path, "rev-parse", "--verify", "--quiet", f"{revision}:{path}")
    return (done.stdout or "").strip() if done.returncode == 0 else "deleted"


def branch_name(contribution_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(contribution_id or "")).strip("-")
    return f"gbfleet/contribute/{safe or 'request'}"


def build_preview(repo_path: Path | str, request: dict, setting: dict, *,
                  integration_branch: str, box_url: str = "") -> dict:
    """Build the contribution branch and the preview for one stored request.

    The branch is created locally pointing at a tree built from the fetched target commit
    with only the picked tickets' commits replayed onto it. Never-sent paths and Graphban's
    own files are absent from the resulting tree.
    """
    repo = Path(repo_path)
    target_repo = str(setting.get("target_repo") or request.get("target_repo") or "")
    target_branch = str(setting.get("target_branch") or request.get("target_branch") or "")
    if not target_repo:
        raise ContributeError("the contribution setting has no target repository")
    if not target_branch:
        reading = upstream_sync.read_target(
            target_repo, repo_path=repo, resolve_branch=True)
        target_branch = reading.default_branch
    if not target_branch:
        raise ContributeError("the target repository has no branch to prepare from")

    ok, target_ref, detail = upstream_sync.fetch_target(
        repo, target_repo, target_branch)
    if not ok:
        raise ContributeError(f"target fetch failed: {detail}")
    target_commit = upstream_sync._commit(repo, target_ref)
    if not target_commit:
        raise ContributeError("the fetched target commit cannot be read")

    if not integration_branch:
        raise ContributeError("there is no integration branch to take picked tickets from")
    ok, integration_ref, detail = upstream_sync.fetch_integration(repo, integration_branch)
    if not ok:
        raise ContributeError(f"integration fetch failed: {detail}")

    items = [entry for entry in (request.get("items") or []) if isinstance(entry, dict)]
    item_keys = [str(entry.get("id") or "") for entry in items if entry.get("id")]
    if not item_keys:
        raise ContributeError("the request has no tickets")
    commits, missing = ticket_commits(repo, integration_ref, item_keys)
    if missing:
        raise ContributeError("no commit names " + ", ".join(missing))
    if not commits:
        raise ContributeError("the picked tickets have no commits")

    never_sent = list(setting.get("never_sent_paths") or [])
    env = _git_env()
    parent = Path(tempfile.mkdtemp(prefix="gb-contribute-"))
    worktree = parent / "wt"
    branch = branch_name(str(request.get("id") or ""))
    try:
        added = _git(repo, "worktree", "add", "--detach", "-q", str(worktree), target_commit,
                     env=env)
        if added.returncode != 0:
            tail = ((added.stderr or added.stdout or "").strip().splitlines() or [""])[-1]
            raise ContributeError(f"could not start from the target commit: {tail[:160]}")
        for sha in commits:
            picked = _git(worktree, "-c", "commit.gpgsign=false", "cherry-pick", "--ff",
                          "--allow-empty", sha, env=env)
            if picked.returncode != 0:
                _git(worktree, "cherry-pick", "--abort", env=env)
                text = f"{picked.stdout or ''}\n{picked.stderr or ''}"
                if "CONFLICT" in text or "could not apply" in text:
                    raise ContributeError(
                        f"commit {sha[:12]} conflicts on the target branch")
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                raise ContributeError(
                    f"could not replay {sha[:12]}: "
                    f"{(lines[-1] if lines else str(picked.returncode))[:160]}")
        _filter_excluded(worktree, target_commit, never_sent, env)

        head = _git(worktree, "rev-parse", "HEAD")
        head_sha = (head.stdout or "").strip()
        if head.returncode != 0 or not head_sha:
            raise ContributeError("the prepared branch has no commit")
        updated = _git(repo, "update-ref", f"refs/heads/{branch}", head_sha)
        if updated.returncode != 0:
            raise ContributeError("the prepared branch could not be named")

        files = _numstat(worktree, target_commit)
        versions = {
            entry["path"]: _blob_version(worktree, "HEAD", entry["path"])
            for entry in files
        }
        size = sum(entry["additions"] + entry["deletions"] for entry in files)
        return {
            "repo": str(setting.get("repo") or request.get("repo") or ""),
            "branch": branch,
            "target_commit": target_commit,
            "files": files,
            "size": size,
            "title": preview_title(items, box_url=box_url,
                                   fallback=f"Contribution to {target_repo}"),
            "description": preview_description(items, box_url=box_url),
            "dependencies": [
                {"id": entry.get("id"), "title": entry.get("title") or ""}
                for entry in (request.get("dependencies") or [])
                if isinstance(entry, dict) and entry.get("id")
            ],
            "file_versions": versions,
        }
    finally:
        _git(repo, "worktree", "remove", "--force", str(worktree))
        shutil.rmtree(parent, ignore_errors=True)


def _project_id(client, project_id: str) -> str:
    project = project_id or getattr(client, "project_id", "")
    if not project:
        project = client.get_spend_limits().get("project_id")
    if not project:
        raise ContributeError("spend limits did not name the watcher's project")
    return project


def prepare_pending(client, *, repo: Path | str, project_id: str = "",
                    log: Callable[[str], None] = print) -> list[str]:
    """Prepare every contribution request waiting for this checkout's repository.

    Called by the watcher. A request that cannot be prepared is logged and left for the
    next cycle; one failure never stops the others.
    """
    origin = upstream_sync.local_origin(repo)
    if not origin:
        log(f"watcher: no origin under {repo}; no contribution to prepare")
        return []
    project = _project_id(client, project_id)
    got = client.get_contribution_requests(project, repo=origin, status="requested")
    rows = [row for row in (got.get("requ" "ests") or []) if isinstance(row, dict)]
    if not rows:
        return []
    settings = client.get_contributions(project, repo=origin).get("contributions") or []
    setting = settings[0] if settings else {}
    integration = upstream_sync.integration_branch_for(client, repo)
    box_url = str(getattr(client, "base_url", "") or "")
    prepared: list[str] = []
    for request in rows:
        request_id = str(request.get("id") or "")
        if not request_id:
            continue
        try:
            preview = build_preview(repo, request, setting,
                                    integration_branch=integration, box_url=box_url)
            client.post_contribution_preview(
                request_id=request_id, repo=preview["repo"], branch=preview["branch"],
                target_commit=preview["target_commit"], files=preview["files"],
                size=preview["size"], title=preview["title"],
                description=preview["description"], dependencies=preview["dependencies"],
                file_versions=preview["file_versions"], project_id=project,
            )
        except Exception as exc:  # noqa: BLE001 — one failed request never stops the rest
            log(f"watcher: contribution {request_id} was not prepared ({exc})")
            continue
        prepared.append(request_id)
        log(f"watcher: contribution {request_id} prepared on {preview['branch']} "
            f"({len(preview['files'])} file(s), {preview['size']} changed line(s))")
    return prepared
