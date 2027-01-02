"""Preparing a contribution: a branch from the target holding only picked tickets (GRPH-3566, P170).

A person picks finished tickets on the Contributions page. The server stores that request
and the watcher, on this machine, builds a branch from the current target branch with
those tickets' changes applied on top. Never-sent paths and the files Graphban writes
into a checkout are left out. The prepared branch is one commit whose parent is the
target commit and whose message is the plain-language preview, so no ticket commit
message or private file content stays in the branch history. The watcher reports the file
list, size, plain-language title and description, and the exact version of every file, so
the server can show the preview and remember what was sent.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Callable

from . import upstream_sync

#: Files Graphban writes into a checkout (see cli/src/gban/gitignore.py and the skill,
#: agent and playbook installers). They are state, credentials or Graphban's own prose,
#: never part of a contribution.
GRAPH_BAN_FILES = (
    ".mcp.json",
    ".cursor/mcp.json",
    ".cursor/graphban-claim.json",
    ".cursor/hooks.json",
    ".cursor/rules/graphban.mdc",
    ".grok/config.toml",
    ".grok/mcp.json",
    ".agents/mcp_config.json",
    ".claude/settings.local.json",
    ".gbagent.toml",
)
GRAPH_BAN_PREFIXES = (
    ".graphban/",
    ".gbfleet-",
    ".cursor/hooks/",
    ".cursor/plugins/graphban/",
    ".grok/hooks/",
    ".swamp/",
    "graphban-swamp/",
)
#: Skill directories the Graphban installers write to (gban setup, the playbook pack and
#: the sub-agent generator).
GRAPH_BAN_SKILL_DIRS = (
    ".claude/skills",
    ".agents/skills",
    ".codex/skills",
    ".cursor/skills",
    ".grok/skills",
)
#: Skill slugs Graphban owns. Other project skills a checkout carries are the project's.
GRAPH_BAN_SKILL_SLUGS = ("graphban-*", "watch-wave")
#: Agent directories the sub-agent installer writes to.
GRAPH_BAN_AGENT_DIRS = (
    ".claude/agents",
    ".codex/agents",
    ".cursor/agents",
    ".agents/agents",
    ".grok/agents",
)


class ContributeError(RuntimeError):
    """A contribution could not be prepared; the message is a plain reason for the page."""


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


def _is_graphban_skill(path: str) -> bool:
    parts = path.split("/")
    if len(parts) < 3:
        return False
    if f"{parts[0]}/{parts[1]}" not in GRAPH_BAN_SKILL_DIRS:
        return False
    slug = parts[2]
    return any(fnmatch.fnmatchcase(slug, pattern) for pattern in GRAPH_BAN_SKILL_SLUGS)


def _is_graphban_agent(path: str) -> bool:
    parts = path.split("/")
    if len(parts) < 3:
        return False
    if f"{parts[0]}/{parts[1]}" not in GRAPH_BAN_AGENT_DIRS:
        return False
    name = parts[2]
    return name.startswith("gb-") or name == "README.md"


def is_excluded(path: str, never_sent: list[str] | tuple[str, ...]) -> bool:
    """Whether `path` is a never-sent path or one of Graphban's own checkout files."""
    if any(_matches_path(path, pattern) for pattern in (never_sent or ())):
        return True
    if path in GRAPH_BAN_FILES:
        return True
    if any(path == prefix.rstrip("/") or path.startswith(prefix)
           for prefix in GRAPH_BAN_PREFIXES):
        return True
    if _is_graphban_skill(path) or _is_graphban_agent(path):
        return True
    return False


def _subject_key(subject: str) -> str:
    """A leading KEY: takes precedence over a trailing (KEY) reference."""
    text = str(subject or "").strip()
    match = re.match(r"^([A-Za-z][A-Za-z0-9]*-\d+):", text)
    if match:
        return match.group(1)
    match = re.search(r"\(([A-Za-z][A-Za-z0-9]*-\d+)\)(?:\s*\(#\d+\))?\s*$", text)
    return match.group(1) if match else ""


def ticket_commits(repo_path: Path | str, integration_ref: str,
                   item_keys: list[str],
                   recorded: dict[str, str] | None = None) -> tuple[list[str], list[str]]:
    """The integration commits belonging to the picked tickets, oldest first, and any keys
    with no commit naming them.

    A ticket with a recorded merge commit uses that commit only. Otherwise use the
    leading `KEY:`, falling back to a trailing `(KEY)` before an optional `(#n)`.
    """
    done = _git(repo_path, "log", "--reverse", "--format=%H%x09%s", integration_ref)
    if done.returncode != 0:
        raise ContributeError("the integration branch commits could not be read")
    history: list[tuple[str, str]] = []
    for line in (done.stdout or "").splitlines():
        sha, _, subject = line.partition("\t")
        if sha:
            history.append((sha, subject))
    order = {sha: index for index, (sha, _subject) in enumerate(history)}
    selected: list[str] = []
    found: set[str] = set()

    def add(sha: str) -> None:
        if sha and sha not in selected:
            selected.append(sha)

    recorded = recorded or {}
    fallback: set[str] = set()
    for key in item_keys:
        sha = str(recorded.get(key) or "").strip()
        if not sha:
            fallback.add(key)
            continue
        present = _git(repo_path, "cat-file", "-e", f"{sha}^{{commit}}")
        if present.returncode != 0:
            raise ContributeError(
                f"the recorded merge commit for {key} is not in this checkout")
        add(sha)
        found.add(key)
    for sha, subject in history:
        key = _subject_key(subject)
        if key in fallback:
            found.add(key)
            add(sha)
    selected.sort(key=lambda sha: order.get(sha, len(order) + 1))
    missing = [key for key in item_keys if key not in found]
    return selected, missing


# ---- plain language for the target ---------------------------------------------------------

_CONTEXT_HEADING = re.compile(
    r"(?im)^[ \t]*#{1,6}[ \t]+(?:Acceptance|Context from)\b.*$")
_MARKDOWN_LINK = re.compile(
    r"!?\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_URL = re.compile(r"<?(?:https?://|www\.)[^\s<>()\[\]\"']+>?")
_RELATIVE_URL = re.compile(
    r"(?<![A-Za-z0-9_])/(?:items(?:/[^\s<>()\[\]\"']*)?|"
    r"p/[A-Za-z0-9_-]+(?:/[^\s<>()\[\]\"']*)?|"
    r"tracker(?:/[^\s<>()\[\]\"']*)?)")


def _split_url(raw: str) -> tuple[str, str]:
    """`(host, path)` of an absolute or scheme-less URL, without a network parser."""
    text = str(raw or "").strip().strip("<>")
    if "://" in text:
        text = text.split("://", 1)[1]
    elif text.startswith("//"):
        text = text[2:]
    authority, slash, rest = text.partition("/")
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    if authority.startswith("["):
        host = authority.split("]", 1)[0].lstrip("[")
    else:
        host = authority.split(":", 1)[0]
    host = host.strip().casefold()
    path = ("/" + rest) if slash else ""
    if "?" in path:
        path = path.split("?", 1)[0]
    if "#" in path:
        path = path.split("#", 1)[0]
    return host, path


def _box_hosts(box_url: str, box_names: list[str] | tuple[str, ...]) -> set[str]:
    hosts: set[str] = {"localhost", "127.0.0.1", "0.0.0.0"}  # nosec B104 — URL host text, not a bind address
    names = list(box_names or ())
    if box_url:
        names.append(box_url)
    for name in names:
        raw = str(name or "").strip()
        if not raw:
            continue
        host, _path = _split_url(raw if "://" in raw else "//" + raw)
        if host:
            hosts.add(host)
            hosts.add(host[4:] if host.startswith("www.") else "www." + host)
    return hosts


def _is_box_url(url: str, hosts: set[str], tags: set[str]) -> bool:
    raw = str(url or "").strip().strip("<>")
    if not raw:
        return False
    if raw.startswith("/"):
        if raw.startswith("/items/"):
            return True
        return any(raw == f"/p/{tag}" or raw.startswith(f"/p/{tag}/") for tag in tags)
    host, path = _split_url(raw)
    if (host in hosts or (host.startswith("www.") and host[4:] in hosts)
            or ("www." + host) in hosts):
        return True
    # On another host, `/p/<word>` is this box only when `<word>` is a known project tag;
    # `https://developer.android.com/p/guide` is an ordinary link.
    return any(path == f"/p/{tag}" or path.startswith(f"/p/{tag}/") for tag in tags)


def _strip_trailing(url: str) -> tuple[str, str]:
    core = url.strip("<>")
    trailing = ""
    while core and core[-1] in ".,;:!?":
        trailing = core[-1] + trailing
        core = core[:-1]
    return core, trailing


def _strip_box_links(text: str, *, box_url: str = "",
                     box_names: list[str] | tuple[str, ...] = (),
                     tags: set[str] | None = None) -> str:
    hosts = _box_hosts(box_url, box_names)
    known = {str(tag) for tag in (tags or set()) if tag}

    def replace_markdown(match: re.Match) -> str:
        label, url = match.group(1), match.group(2)
        if _is_box_url(url, hosts, known):
            return label
        return match.group(0)

    value = _MARKDOWN_LINK.sub(replace_markdown, text)

    def replace_absolute(match: re.Match) -> str:
        raw = match.group(0)
        core, trailing = _strip_trailing(raw)
        if _is_box_url(core, hosts, known):
            return trailing
        return raw

    value = _URL.sub(replace_absolute, value)

    def replace_relative(match: re.Match) -> str:
        raw = match.group(0)
        core, trailing = _strip_trailing(raw)
        if _is_box_url(core, hosts, known):
            return trailing
        return raw

    value = _RELATIVE_URL.sub(replace_relative, value)

    # A URL written without a scheme, e.g. `box.local/items/GRPH-1`.
    for host in hosts:
        if host in ("localhost", "127.0.0.1", "0.0.0.0"):  # nosec B104 — URL host text, not a bind address
            continue
        pattern = re.compile(
            rf"(?<![A-Za-z0-9@.-]){re.escape(host)}(?::\d+)?/[^\s<>()\[\]\"']*",
            re.IGNORECASE)
        value = pattern.sub(replace_relative, value)
    return value


_FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def _fenced_segments(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_code, segment) runs, keeping fenced code blocks intact."""
    segments: list[tuple[bool, str]] = []
    buf: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines(keepends=True):
        marker = _FENCE_OPEN.match(line)
        if fence_len == 0:
            if marker:
                if buf:
                    segments.append((False, "".join(buf)))
                    buf = []
                fence_char = marker.group(1)[0]
                fence_len = len(marker.group(1))
            buf.append(line)
            continue
        buf.append(line)
        stripped = line.strip()
        if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
            segments.append((True, "".join(buf)))
            buf = []
            fence_char = ""
            fence_len = 0
    if buf:
        segments.append((fence_len > 0, "".join(buf)))
    return segments


def _cut_context(text: str) -> str:
    """Keep only text before the first Acceptance / Context from heading outside code."""
    out: list[str] = []
    for is_code, segment in _fenced_segments(text):
        if not is_code:
            heading = _CONTEXT_HEADING.search(segment)
            if heading:
                out.append(segment[:heading.start()])
                break
        out.append(segment)
    return "".join(out)


def _tidy(value: str) -> str:
    value = re.sub(r"(?i)\bCopied from(?:\s+at)?\s*", "", value)
    value = re.sub(r"\[\s*\]", "", value)
    value = re.sub(r"\(\s*\)", "", value)
    value = re.sub(r"[ \t]+([,.;:!?])", r"\1", value)
    value = re.sub(r"([,;:])[ \t]*(?=[,;:])", "", value)
    value = re.sub(r"(?m)^([ \t]*)[:;|,]+[ \t]*", r"\1", value)
    value = re.sub(r"(?m)^([ \t]*)[•]+[ \t]*", r"\1", value)
    value = re.sub(
        r"(?m)^([ \t]*)(.*)$",
        lambda match: match.group(1) + re.sub(r"[ \t]{2,}", " ", match.group(2)),
        value,
    )
    value = re.sub(r"(?m)[ \t]+$", "", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value


def plain_text(text: str, *, keys: list[str] | tuple[str, ...] = (),
               box_url: str = "", project_tags: list[str] | tuple[str, ...] = (),
               box_names: list[str] | tuple[str, ...] = (),
               tags: list[str] | tuple[str, ...] = ()) -> str:
    """Plain language for the target: no ticket ids and no links back to this box.

    Fenced code blocks are left as they are apart from ticket ids and box links, so
    their indentation survives.
    """
    value = _cut_context(str(text or ""))

    tag_set: set[str] = {
        str(tag).strip()
        for tag in list(project_tags or ()) + list(tags or ())
        if str(tag or "").strip()
    }
    for key in keys:
        if "-" in str(key):
            tag_set.add(str(key).rsplit("-", 1)[0])
    ordered_tags = sorted(tag_set, key=len, reverse=True)

    def clean_ids(segment: str) -> str:
        for tag in ordered_tags:
            segment = re.sub(
                rf"(?<![A-Za-z0-9_-]){re.escape(tag)}-(?:[A-Z]?\d+)(?![A-Za-z0-9_])",
                "", segment)
        return segment

    out: list[str] = []
    for is_code, segment in _fenced_segments(value):
        segment = _strip_box_links(segment, box_url=box_url, box_names=box_names,
                                   tags=tag_set)
        segment = clean_ids(segment)
        if not is_code:
            segment = re.sub(
                r"(?im)^[ \t]*\*{0,2}Copied from\b[^\n]*(?:\n|$)", "", segment)
            segment = _tidy(segment)
        out.append(segment)
    return "".join(out).lstrip("\r\n").rstrip()


def _title_text(title: str, *, keys: list[str], box_url: str,
                project_tags: list[str], box_names: list[str]) -> str:
    cleaned = plain_text(title, keys=keys, box_url=box_url,
                         project_tags=project_tags, box_names=box_names)
    return re.sub(r"^[\s:;,|•\-–—]+", "", cleaned).strip()


def _item_title(item: dict, *, keys: list[str], box_url: str,
                project_tags: list[str], box_names: list[str]) -> str:
    # The server cleans stored requests with every project tag it knows and sends the
    # cleaned title next to the original; the watcher still passes it through its own
    # box_url/box_names so links the server saw under another name are removed too.
    source = item.get("plain_title") if "plain_title" in item else item.get("title")
    return _title_text(str(source or ""), keys=keys, box_url=box_url,
                       project_tags=project_tags, box_names=box_names)


def _item_description(item: dict, *, keys: list[str], box_url: str,
                      project_tags: list[str], box_names: list[str]) -> str:
    source = (item.get("plain_description") if "plain_description" in item
              else item.get("description"))
    return plain_text(str(source or ""), keys=keys,
                      box_url=box_url, project_tags=project_tags,
                      box_names=box_names).rstrip()


def preview_title(items: list[dict], *, box_url: str = "", fallback: str = "",
                  project_tags: list[str] | tuple[str, ...] = (),
                  box_names: list[str] | tuple[str, ...] = (),
                  box_urls: list[str] | tuple[str, ...] = (),
                  tags: list[str] | tuple[str, ...] = ()) -> str:
    keys = [str(item.get("id") or "") for item in items if item.get("id")]
    tag_list = list(project_tags or ()) + list(tags or ())
    names = list(box_names or ()) + list(box_urls or ())
    titles = [
        _item_title(item, keys=keys, box_url=box_url, project_tags=tag_list,
                    box_names=names)
        for item in items
    ]
    titles = [title for title in titles if title]
    if not titles:
        return fallback or "Contribution"
    if len(titles) == 1:
        return titles[0]
    return f"{titles[0]} and {len(titles) - 1} more"


def preview_description(items: list[dict], *, box_url: str = "",
                        project_tags: list[str] | tuple[str, ...] = (),
                        box_names: list[str] | tuple[str, ...] = (),
                        box_urls: list[str] | tuple[str, ...] = (),
                        tags: list[str] | tuple[str, ...] = ()) -> str:
    keys = [str(item.get("id") or "") for item in items if item.get("id")]
    tag_list = list(project_tags or ()) + list(tags or ())
    names = list(box_names or ()) + list(box_urls or ())
    sections: list[str] = []
    for item in items:
        title = _item_title(item, keys=keys, box_url=box_url, project_tags=tag_list,
                            box_names=names)
        body = _item_description(item, keys=keys, box_url=box_url,
                                 project_tags=tag_list, box_names=names)
        if title and body:
            sections.append(f"{title}\n\n{body}")
        elif title or body:
            sections.append(title or body)
    return "\n\n".join(sections)


# ---- replaying the picked work -------------------------------------------------------------

def _changed_paths(repo_path: Path | str, target: str) -> list[str]:
    # Inspect the index write-tree will use, even when the checkout hides gitlinks.
    done = _git(repo_path, "diff", "--cached", "--name-only", "-z", "--no-renames",
                "--ignore-submodules=none", target)
    if done.returncode != 0:
        raise ContributeError("the prepared changes could not be read")
    return [path for path in (done.stdout or "").split("\0") if path]


def _unmerged_paths(repo_path: Path | str) -> list[str]:
    done = _git(repo_path, "diff", "--cached", "--name-only", "-z", "--diff-filter=U",
                "--ignore-submodules=none")
    if done.returncode != 0:
        raise ContributeError("the replay conflicts could not be read")
    return [path for path in (done.stdout or "").split("\0") if path]


def _restore_target_path(repo_path: Path | str, target_commit: str, path: str,
                         env: dict) -> None:
    exists = _git(repo_path, "cat-file", "-e", f"{target_commit}:{path}")
    if exists.returncode == 0:
        restored = _git(repo_path, "checkout", target_commit, "--", path, env=env)
    else:
        restored = _git(repo_path, "rm", "-f", "--ignore-unmatch", "-q", "--", path,
                        env=env)
    if restored.returncode != 0:
        raise ContributeError(f"could not leave {path} out of the prepared branch")


def _is_merge_commit(repo_path: Path | str, sha: str) -> bool:
    parents = _git(repo_path, "rev-list", "--parents", "-n", "1", sha)
    if parents.returncode != 0:
        return False
    parts = (parents.stdout or "").split()
    return len(parts) > 2


def _last_unpicked_ticket(repo_path: Path | str, integration_ref: str, path: str,
                          picked_shas: list[str], picked_keys: list[str]) -> str:
    log = _git(repo_path, "log", "--format=%H%x09%s", integration_ref, "--", path)
    if log.returncode != 0:
        return ""
    picked = set(picked_shas)
    keys = set(picked_keys)
    for line in (log.stdout or "").splitlines():
        sha, _, subject = line.partition("\t")
        if not sha or sha in picked:
            continue
        key = _subject_key(subject)
        if key and key not in keys:
            return key
    return ""


def _preview_path(path: str) -> str:
    r"""Escape literal backslashes before rendering Git's non-UTF-8 bytes as \xNN."""
    return upstream_sync._visible_surrogates(path.replace("\\", "\\\\"))


def _numstat(repo_path: Path | str, target: str, tree: str) -> list[dict]:
    done = _git(repo_path, "diff", "--numstat", "-z", "--no-renames",
                "--ignore-submodules=none", target, tree)
    if done.returncode != 0:
        raise ContributeError("the prepared change sizes could not be read")
    files: list[dict] = []
    for chunk in (done.stdout or "").split("\0"):
        if not chunk:
            continue
        parts = chunk.split("\t", 2)
        if len(parts) != 3:
            raise ContributeError("the changed file list was not readable")
        added, deleted, path = parts
        try:
            additions = int(added) if added != "-" else 0
            deletions = int(deleted) if deleted != "-" else 0
        except ValueError as exc:
            raise ContributeError("the changed file sizes were not readable") from exc
        files.append({"path": _preview_path(path), "additions": additions, "deletions": deletions})
    files.sort(key=lambda entry: entry["path"])
    return files


def _tree_versions(repo_path: Path | str, target: str, tree: str,
                   never_sent: list[str]) -> dict[str, str]:
    # Raw tree entries give the exact object IDs, including gitlinks, in one pass.
    done = _git(repo_path, "diff", "--raw", "--no-abbrev", "-z", "--no-renames",
                "--ignore-submodules=none", target, tree)
    if done.returncode != 0:
        raise ContributeError("the prepared tree could not be verified")
    records = (done.stdout or "").split("\0")
    versions = {}
    for metadata, path in zip(records[:-1:2], records[1::2], strict=True):
        if is_excluded(path, never_sent):
            raise ContributeError(f"could not leave {path} out of the prepared branch")
        _, _, _, object_id, status = metadata.split()
        versions[_preview_path(path)] = "deleted" if status == "D" else object_id
    return versions


def _commit_env(repo_path: Path | str, env: dict) -> dict:
    """The author and committer of this checkout, never the target's last commit author.

    `git var` gives the identity Git would use here (environment, repository config or
    global config); when none is set the contribution fails with a plain reason instead
    of borrowing someone else's name. `user.useConfigOnly=true` makes Git reject the
    username/hostname identity it otherwise auto-detects, which differs between hosts.
    """
    out = dict(env)
    for role, var in (("AUTHOR", "GIT_AUTHOR_IDENT"), ("COMMITTER", "GIT_COMMITTER_IDENT")):
        done = _git(repo_path, "-c", "user.useConfigOnly=true", "var", var, env=env)
        line = next(
            (text.strip() for text in (done.stdout or "").splitlines() if text.strip()), "")
        who = re.match(r"^(.*?)\s*<([^<>]+)>\s+\d+\s+[+-]\d{4}$", line)
        if done.returncode != 0 or not who:
            raise ContributeError(
                "this checkout has no git identity set; set user.name and user.email")
        name, email = who.group(1).strip(), who.group(2).strip()
        if not name or not email:
            raise ContributeError(
                "this checkout has no git identity set; set user.name and user.email")
        out[f"GIT_{role}_NAME"] = name
        out[f"GIT_{role}_EMAIL"] = email
    return out


def branch_name(contribution_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(contribution_id or "")).strip("-")
    return f"gbfleet/contribute/{safe or 'request'}"


def _restore_excluded(worktree: Path, target_commit: str, never_sent: list[str],
                      env: dict) -> None:
    for path in _changed_paths(worktree, target_commit):
        if is_excluded(path, never_sent):
            _restore_target_path(worktree, target_commit, path, env)


def build_preview(repo_path: Path | str, request: dict, setting: dict, *,
                  integration_branch: str, box_url: str = "") -> dict:
    """Build the contribution branch and the preview for one stored request.

    The branch is created locally as exactly one commit whose parent is the fetched target
    commit and whose tree is the target with only the picked tickets' changes replayed
    onto it. Never-sent paths and Graphban's own files are absent from the resulting tree.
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
    recorded = {
        str(entry.get("id")): str(entry.get("merge_commit"))
        for entry in items
        if entry.get("id") and entry.get("merge_commit")
    }
    commits, missing = ticket_commits(repo, integration_ref, item_keys, recorded)
    if missing:
        raise ContributeError("no commit names " + ", ".join(missing))
    if not commits:
        raise ContributeError("the picked tickets have no commits")

    project_tags = [
        str(tag) for tag in
        list(request.get("project_tags") or []) + list(request.get("tags") or [])
        if tag
    ]
    box_names: list[str] = []
    for field in ("box_names", "box_urls"):
        for entry in (request.get(field) or []):
            if entry:
                box_names.append(str(entry))
    if box_url:
        box_names.append(str(box_url))
    title = preview_title(items, box_url=box_url,
                          fallback=f"Contribution to {target_repo}",
                          project_tags=project_tags, box_names=box_names)
    description = preview_description(items, box_url=box_url,
                                      project_tags=project_tags, box_names=box_names)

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
            merge_args = ["-m", "1"] if _is_merge_commit(worktree, sha) else []
            picked = _git(worktree, "-c", "commit.gpgsign=false", "cherry-pick",
                          "--no-commit", "--allow-empty", *merge_args, sha, env=env)
            unmerged = _unmerged_paths(worktree)
            if picked.returncode != 0:
                text = f"{picked.stdout or ''}\n{picked.stderr or ''}"
                if unmerged or "CONFLICT" in text or "could not apply" in text:
                    for path in unmerged:
                        if is_excluded(path, never_sent):
                            _restore_target_path(worktree, target_commit, path, env)
                    remaining = _unmerged_paths(worktree)
                    if remaining:
                        path = remaining[0]
                        key = _last_unpicked_ticket(
                            repo, integration_ref, path, commits, item_keys)
                        if key:
                            raise ContributeError(
                                f"{path} conflicts with {key}: needs one that was not picked")
                        raise ContributeError(f"{path} conflicts with the target branch")
                else:
                    lines = [line.strip() for line in text.splitlines() if line.strip()]
                    raise ContributeError(
                        f"could not replay {sha[:12]}: "
                        f"{(lines[-1] if lines else str(picked.returncode))[:160]}")
            _restore_excluded(worktree, target_commit, never_sent, env)

        tree = _git(worktree, "write-tree", env=env)
        tree_sha = (tree.stdout or "").strip()
        if tree.returncode != 0 or not tree_sha:
            tail = ((tree.stderr or tree.stdout or "").strip().splitlines() or [""])[-1]
            raise ContributeError(f"could not write the prepared tree: {tail[:160]}")
        versions = _tree_versions(worktree, target_commit, tree_sha, never_sent)
        if not versions:
            raise ContributeError("nothing to send")
        files = _numstat(worktree, target_commit, tree_sha)
        if {entry["path"] for entry in files} != versions.keys():
            raise ContributeError("the preview does not match the prepared tree")
        message_args = ["-m", title]
        if description:
            message_args += ["-m", description]
        commit_env = _commit_env(repo, env)
        made = _git(worktree, "-c", "commit.gpgsign=false", "commit-tree",
                    tree_sha, "-p", target_commit, *message_args, env=commit_env)
        new_sha = (made.stdout or "").strip()
        if made.returncode != 0 or not new_sha:
            tail = ((made.stderr or made.stdout or "").strip().splitlines() or [""])[-1]
            raise ContributeError(f"could not make the prepared commit: {tail[:160]}")
        updated = _git(repo, "update-ref", f"refs/heads/{branch}", new_sha)
        if updated.returncode != 0:
            raise ContributeError("the prepared branch could not be named")

        size = sum(entry["additions"] + entry["deletions"] for entry in files)
        return {
            "repo": str(setting.get("repo") or request.get("repo") or ""),
            "branch": branch,
            "commit": new_sha,
            "target_commit": target_commit,
            "target_repo": target_repo,
            "target_branch": target_branch,
            "files": files,
            "size": size,
            "title": title,
            "description": description,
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


def _gh(repo_path: Path | str, *args: str, timeout: float = 30.0):
    """The local `gh` login on this machine; tests replace this helper."""
    return upstream_sync._gh(repo_path, *args, timeout=timeout)


#: Contribution methods whose finished work is sent to a target by PR.
SENDING_METHODS = ("fork", "shared")


def opening_refusal(request: dict, setting: dict) -> str:
    """Why this prepared contribution may not be opened now, or "" when it may.

    The watcher opens exactly the preview a signed-in person sent: the server must say it
    is approved, the repository setting must still send to a target, and the branch,
    prepared commit, target commit, title, description and target must all still match
    the stored Send snapshot. There is no fallback target from the request: a removed or
    non-sending setting refuses opening. A preview that changed after Send is not opened
    until a person presses Send again.
    """
    approval = request.get("approval")
    preview = request.get("preview")
    if not isinstance(approval, dict) or not approval.get("by") or not approval.get("at"):
        return "not approved by a person"
    if not isinstance(preview, dict):
        return "no prepared preview"
    if str(approval.get("branch") or "") != str(preview.get("branch") or ""):
        return "the prepared branch differs from what was approved"
    if str(approval.get("commit") or "") != str(preview.get("commit") or ""):
        return "the prepared commit differs from what was approved"
    if str(approval.get("target_commit") or "") != str(preview.get("target_commit") or ""):
        return "the target commit differs from what was approved"
    if str(approval.get("title") or "") != str(preview.get("title") or ""):
        return "the title differs from what was approved"
    if str(approval.get("description") or "") != str(preview.get("description") or ""):
        return "the description differs from what was approved"
    if not approval.get("preview_id") or approval["preview_id"] != preview.get("preview_id"):
        return "the preview changed since it was approved"
    preview_target_repo = str(preview.get("target_repo") or "")
    if preview_target_repo and str(approval.get("target_repo") or "") != preview_target_repo:
        return "the target repository differs from what was approved"
    if not isinstance(setting, dict) or setting.get("method") not in SENDING_METHODS:
        return "the contribution setting does not send to a target"
    target_repo = str(setting.get("target_repo") or "")
    if not target_repo:
        return "the contribution setting has no target repository"
    if str(approval.get("target_repo") or "") != target_repo:
        return "the target repository differs from what was approved"
    setting_branch = str(setting.get("target_branch") or "")
    approved_target_branch = str(approval.get("target_branch") or "")
    preview_target_branch = str(preview.get("target_branch") or "")
    if setting_branch:
        if approved_target_branch != setting_branch:
            return "the target branch differs from what was approved"
    elif not approved_target_branch:
        return "the contribution setting has no target branch"
    if (
        preview_target_branch
        and approved_target_branch
        and preview_target_branch != approved_target_branch
    ):
        return "the target branch differs from what was approved"
    if request.get("approved") is not True:
        return "the preview is not approved"
    return ""


def _pr_refusal(detail: str) -> str:
    text = str(detail or "").strip()
    return f"the target pull request could not be opened: {text[:200]}"


def _pr_row_matches(
    row: dict, *, branch: str, commit: str, base: str, title: str, description: str,
) -> bool:
    head = row.get("head") if isinstance(row.get("head"), dict) else {}
    base_ref = row.get("base") if isinstance(row.get("base"), dict) else {}
    return (
        str(head.get("ref") or "") == branch
        and str(head.get("sha") or "") == commit
        and str(base_ref.get("ref") or "") == base
        and row.get("title") == title
        and (row.get("body") or "") == description
    )


def _existing_pr(
    repo_path: Path | str, target_repo: str, head: str, *, branch: str,
    commit: str, base: str, title: str, description: str,
) -> tuple[int, str] | None:
    """An existing PR for this exact approved branch commit, open or closed.

    Looks at all states so a lost opened report plus a closed or merged PR never opens a
    second one. The head branch, commit, base, title and body must match the approval.
    """
    slug = upstream_sync._github_slug(target_repo)
    if not slug:
        raise ContributeError("the target is not a github.com repository")
    done = _gh(
        repo_path, "api",
        f"repos/{slug}/pulls?state=all&head={head}", timeout=30.0,
    )
    if done is None:
        raise ContributeError("gh could not be run to look for a pull request")
    if done.returncode != 0:
        said = (getattr(done, "stderr", "") or getattr(done, "stdout", "") or "").strip()
        raise ContributeError(_pr_refusal(said.splitlines()[-1] if said else "gh failed"))
    try:
        rows = json.loads(done.stdout or "[]")
    except ValueError as exc:
        raise ContributeError("the pull request lookup was not readable") from exc
    if not isinstance(rows, list):
        raise ContributeError("the pull request lookup was not readable")
    seen_head = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        head_info = row.get("head") if isinstance(row.get("head"), dict) else {}
        if str(head_info.get("ref") or "") != branch:
            continue
        seen_head = True
        number = row.get("number")
        url = str(row.get("html_url") or "").strip()
        if (
            _pr_row_matches(row, branch=branch, commit=commit, base=base,
                            title=title, description=description)
            and isinstance(number, int)
            and not isinstance(number, bool)
            and number > 0
            and url
        ):
            return number, url
    if seen_head:
        raise ContributeError(
            "a pull request from this branch exists with a different commit, base "
            "branch, title or description than the approved preview; not opening another"
        )
    return None


def _create_pr(
    repo_path: Path | str, target_repo: str, *, head: str, base: str, title: str,
    description: str,
) -> tuple[int, str]:
    slug = upstream_sync._github_slug(target_repo)
    if not slug:
        raise ContributeError("the target is not a github.com repository")
    args = [
        "api", "-X", "POST", f"repos/{slug}/pulls",
        "-f", f"title={title}",
        "-f", f"head={head}",
        "-f", f"base={base}",
        "-f", f"body={description}",
    ]
    done = _gh(repo_path, *args, timeout=30.0)
    if done is None:
        raise ContributeError("gh could not be run to open the pull request")
    if done.returncode != 0:
        said = (getattr(done, "stderr", "") or getattr(done, "stdout", "") or "").strip()
        raise ContributeError(
            _pr_refusal(said.splitlines()[-1] if said else "gh failed"))
    try:
        made = json.loads(done.stdout or "{}")
    except ValueError as exc:
        raise ContributeError("the opened pull request reply was not readable") from exc
    if not isinstance(made, dict):
        raise ContributeError("the opened pull request reply was not readable")
    number = made.get("number")
    url = str(made.get("html_url") or "").strip()
    if isinstance(number, bool) or not isinstance(number, int) or number < 1 or not url:
        raise ContributeError("gh reported success without a pull request number and link")
    return number, url


def _push_contribution_branch(
    repo_path: Path | str, branch: str, target_commit: str, commit: str,
) -> None:
    """Push the exact approved commit to origin's branch after checking its parent.

    The local branch may have moved since Send; pushing `<commit>:refs/heads/<branch>`
    sends the approved commit itself, and refuses unless that commit exists and is one
    commit whose only parent is the approved target commit.
    """
    verify = _git(repo_path, "rev-list", "--parents", "-n", "1", commit)
    if verify.returncode != 0:
        raise ContributeError("the approved prepared commit is not in this checkout")
    parts = (verify.stdout or "").strip().split()
    if len(parts) != 2 or parts[0] != commit or parts[1] != target_commit:
        raise ContributeError(
            "the approved prepared commit is not one commit on the approved target commit")
    from .worktree import git_env

    done = _git(
        repo_path, "push", "--quiet", "--force", "origin",
        f"{commit}:refs/heads/{branch}",
        env=git_env(repo_path), timeout=120.0,
    )
    if done.returncode != 0:
        said = (done.stderr or done.stdout or "").strip()
        raise ContributeError(
            f"the prepared branch could not be pushed: {said.splitlines()[-1][:160] if said else 'git push failed'}")


def _open_pr_for_request(
    repo_path: Path | str, request: dict, setting: dict, *, origin: str,
) -> tuple[int, str]:
    approval = request.get("approval") or {}
    # Open against the approved target stored with the preview, never the setting's.
    target_repo = str(approval.get("target_repo") or "")
    target_branch = str(approval.get("target_branch") or "")
    if not target_repo:
        raise ContributeError("the approved preview has no target repository")
    if not target_branch:
        raise ContributeError("the approved preview has no target branch")
    branch = str(approval.get("branch") or "")
    commit = str(approval.get("commit") or "")
    target_commit = str(approval.get("target_commit") or "")
    if not branch or not commit or not target_commit:
        raise ContributeError("the approved preview is missing its branch or commits")
    origin_slug = str(origin or "")
    target_slug = upstream_sync._github_slug(target_repo)
    if not target_slug:
        raise ContributeError("the target is not a github.com repository")
    if origin_slug == target_slug:
        head = branch
    else:
        fork_owner = origin_slug.split("/")[1] if len(origin_slug.split("/")) >= 3 else ""
        if not fork_owner:
            raise ContributeError("the checkout's origin does not name a GitHub fork")
        head = f"{fork_owner}:{branch}"
    title = str(approval.get("title") or "")
    description = str(approval.get("description") or "")
    existing = _existing_pr(
        repo_path, target_repo, head, branch=branch, commit=commit, base=target_branch,
        title=title, description=description,
    )
    if existing is not None:
        return existing
    _push_contribution_branch(repo_path, branch, target_commit, commit)
    return _create_pr(
        repo_path, target_repo, head=head, base=target_branch,
        title=title, description=description,
    )


def _report_opening_problem(
    client, *, request_id: str, repo: str, problem: str, project_id: str,
    log: Callable[[str], None],
) -> None:
    """Best-effort plain problem report, so the page stops waiting for ever."""
    try:
        client.post_contribution_opening_problem(
            request_id=request_id, repo=repo, problem=str(problem)[:500],
            project_id=project_id,
        )
    except Exception as post_exc:  # noqa: BLE001 — a problem report never stops the others
        log(f"watcher: contribution {request_id} opening problem was not reported "
            f"({post_exc})")


def open_approved(client, *, repo: Path | str, project_id: str = "",
                  log: Callable[[str], None] = print) -> list[str]:
    """Open the target pull request for every prepared contribution a person sent.

    The watcher opens exactly the stored approved preview from the local `gh` login and
    reports the resulting PR number and link. A preview that changed after Send is left
    alone until a person presses Send again. A repeated cycle finds the existing PR rather
    than opening a second one.
    """
    origin = upstream_sync.local_origin(repo)
    if not origin:
        log(f"watcher: no origin under {repo}; no contribution to open")
        return []
    project = _project_id(client, project_id)
    got = client.get_contribution_requests(project, repo=origin, status="prepared")
    rows = [row for row in (got.get("requests") or []) if isinstance(row, dict)]
    if not rows:
        return []
    settings = client.get_contributions(project, repo=origin).get("contributions") or []
    setting = settings[0] if settings else {}
    opened: list[str] = []
    for request in rows:
        request_id = str(request.get("id") or "")
        if not request_id:
            continue
        repo_name = str(request.get("repo") or origin)
        refusal = opening_refusal(request, setting)
        if refusal:
            log(f"watcher: contribution {request_id} was not opened ({refusal})")
            if request.get("approved") is True:
                _report_opening_problem(
                    client, request_id=request_id, repo=repo_name, problem=refusal,
                    project_id=project, log=log)
            continue
        try:
            preview_id = request["approval"]["preview_id"]
            number, url = _open_pr_for_request(repo, request, setting, origin=origin)
            client.post_contribution_opened(
                request_id=request_id, repo=repo_name, pr_number=number, pr_url=url,
                preview_id=preview_id, project_id=project,
            )
        except ContributeError as exc:
            problem = str(exc) or "the target pull request could not be opened"
            log(f"watcher: contribution {request_id} was not opened ({problem})")
            _report_opening_problem(
                client, request_id=request_id, repo=repo_name, problem=problem,
                project_id=project, log=log)
            continue
        except Exception as exc:  # noqa: BLE001 — one failure never stops the others
            problem = str(exc) or "the target pull request could not be opened"
            log(f"watcher: contribution {request_id} was not opened ({problem})")
            _report_opening_problem(
                client, request_id=request_id, repo=repo_name, problem=problem,
                project_id=project, log=log)
            continue
        opened.append(request_id)
        log(f"watcher: contribution {request_id} opened as pull request #{number} ({url})")
    return opened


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

    Called by the watcher. A request that cannot be prepared is reported as failed with
    its plain reason, so the page does not wait for ever; one failure never stops the
    others.
    """
    origin = upstream_sync.local_origin(repo)
    if not origin:
        log(f"watcher: no origin under {repo}; no contribution to prepare")
        return []
    project = _project_id(client, project_id)
    got = client.get_contribution_requests(project, repo=origin, status="requested")
    rows = [row for row in (got.get("requests") or []) if isinstance(row, dict)]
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
        repo_name = str(request.get("repo") or origin)
        try:
            preview = build_preview(repo, request, setting,
                                    integration_branch=integration, box_url=box_url)
            client.post_contribution_preview(
                request_id=request_id, repo=preview["repo"], branch=preview["branch"],
                commit=preview["commit"], target_commit=preview["target_commit"],
                target_repo=preview["target_repo"],
                target_branch=preview["target_branch"],
                files=preview["files"],
                size=preview["size"], title=preview["title"],
                description=preview["description"], dependencies=preview["dependencies"],
                file_versions=preview["file_versions"], project_id=project,
            )
        except ContributeError as exc:
            reason = str(exc) or "could not prepare the branch"
            log(f"watcher: contribution {request_id} was not prepared ({reason})")
            try:
                client.post_contribution_failure(
                    request_id=request_id, repo=repo_name, reason=reason,
                    project_id=project)
            except Exception as post_exc:  # noqa: BLE001 — never stop the other picks
                log(f"watcher: contribution {request_id} failure was not reported "
                    f"({post_exc})")
            continue
        except Exception as exc:  # noqa: BLE001 — one failed request never stops the rest
            reason = "could not prepare the branch"
            log(f"watcher: contribution {request_id} was not prepared ({exc})")
            try:
                client.post_contribution_failure(
                    request_id=request_id, repo=repo_name, reason=reason,
                    project_id=project)
            except Exception as post_exc:  # noqa: BLE001 — never stop the other picks
                log(f"watcher: contribution {request_id} failure was not reported "
                    f"({post_exc})")
            continue
        prepared.append(request_id)
        log(f"watcher: contribution {request_id} prepared on {preview['branch']} "
            f"({len(preview['files'])} file(s), {preview['size']} changed line(s))")
    return prepared
