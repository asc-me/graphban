"""`gban mcp`: one global harness entry that serves every adopted repository (GRPH-2686).

Grok and Codex keep a single global `mcp_servers` table, so an entry that names a repository
or a project serves only the last one set up. This command is what that entry runs instead: a
local stdio MCP server that works out the project from the directory the harness started in,
takes that project's stored key from `supervisor.json`, and forwards to the server's
`/api/mcp`. `--fleet` does the same resolution and then runs `gbfleet mcp` for that checkout.

Resolution is the order `setup.resolve_project` uses, but against what `gban setup` stored
(no network, no session): a git remote first, then the directory name. A directory that matches
no project, or several, is a tool error that names the reason and `gban adopt`. It is never a
fallback to another project, and nothing is sent.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from gban import config, output, setup as setup_mod

PROG = "gban"


class Unresolved(Exception):
    pass


def _adopt_hint(here: Path) -> str:
    return f"Run `gban adopt` in {here} to set this repository up."


def repo_root(here: Path) -> Path:
    got = subprocess.run(["git", "-C", str(here), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True, timeout=10)
    return Path(got.stdout.strip()) if got.returncode == 0 and got.stdout.strip() else here


def resolve(here: Path, projects: dict[str, dict] | None = None) -> tuple[str, str]:
    """`(project, key)` for the directory, from what setup stored. Raises `Unresolved`."""
    here = repo_root(here)
    known = config.supervisor_projects() if projects is None else projects
    if not known:
        raise Unresolved(f"no project has been set up on this machine. {_adopt_hint(here)}")
    remotes = setup_mod.git_remotes(here, for_matching=True)
    by_remote = sorted(p for p, row in known.items()
                       if set(remotes) & {str(r) for r in row.get("remotes") or []})
    if len(by_remote) > 1:
        raise Unresolved(f"{here} matches several projects by git remote "
                         f"({', '.join(by_remote)}), so none was chosen. {_adopt_hint(here)}")
    hits = by_remote
    why = "git remote"
    if not hits:
        want = setup_mod.slug(here.name)
        hits = sorted(p for p, row in known.items()
                      if want and want in ({setup_mod.slug(p)} | {setup_mod.slug(str(n)) for n in row.get("names") or []}))
        why = "directory name"
        if len(hits) > 1:
            raise Unresolved(f"{here.name!r} matches several projects by {why} "
                             f"({', '.join(hits)}), so none was chosen. {_adopt_hint(here)}")
    if not hits:
        raise Unresolved(f"{here} matches no project by git remote or directory name. "
                         f"{_adopt_hint(here)}")
    key = config.stored_supervisor_key(hits[0])
    if not key:
        raise Unresolved(f"no stored key for project {hits[0]}. {_adopt_hint(here)}")
    return hits[0], key


def _forward(url: str, key: str, line: str) -> str:
    req = urllib.request.Request(
        url.rstrip("/") + "/api/mcp", data=line.encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "X-API-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # nosec B310 - operator's server
            return resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        return exc.read().decode("utf-8", "replace").strip()


def _refusal(msg: dict, why: str) -> dict | None:
    if "id" not in msg:
        return None
    if msg.get("method") == "tools/call":
        return {"jsonrpc": "2.0", "id": msg["id"],
                "result": {"isError": True, "content": [{"type": "text", "text": why}]}}
    return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": why}}


def serve(url: str, here: Path, stdin=None, stdout=None) -> int:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        project, key = resolve(here)
        failure = ""
    except Unresolved as exc:
        project, key, failure = "", "", str(exc)
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        if failure:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            out = _refusal(msg, failure) if isinstance(msg, dict) else None
            reply = json.dumps(out) if out else ""
        else:
            try:
                reply = _forward(url, key, raw)
            except (urllib.error.URLError, OSError) as exc:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    msg = {}
                out = _refusal(msg, f"could not reach {url}: {exc}") if isinstance(msg, dict) else None
                reply = json.dumps(out) if out else ""
        if reply:
            stdout.write(reply + "\n")
            stdout.flush()
    return 0


def serve_fleet(url: str, here: Path, extra: list[str]) -> int:
    """Resolve, then become `gbfleet mcp` for this checkout. No resolution, no supervisor."""
    from gban import doctor as doctor_mod
    try:
        project, key = resolve(here)
    except Unresolved as exc:
        output.fail(f"{PROG} mcp did not start.", str(exc),
                    "fix what it names, then start it again")
        return 2
    binary = doctor_mod.find_supervisor() or "gbfleet"
    argv = [binary, "mcp", "--repo", str(repo_root(here)), "--server", url.rstrip("/"),
            "--project", project, *extra]
    return subprocess.run(argv, env=doctor_mod.child_environment(key)).returncode


def cmd_mcp(args) -> int:
    url = config.resolve(getattr(args, "mcp_server", None) or getattr(args, "server", None),
                         config.URL_ENV, "url")
    if getattr(args, "fleet", False):
        return serve_fleet(url, Path.cwd(), list(getattr(args, "rest", []) or []))
    return serve(url, Path.cwd())
