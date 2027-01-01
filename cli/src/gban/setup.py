"""Enable delegation on a project (GRPH-792, GRPH-825).

Between "logged in" and "an agent can hand an item to a child" sit three mechanical acts: mint
a credential, put it where the harness will read it, and install the supervisor. None of the
three needs a human. The two that do — authenticating, and deciding to mint at all — are the
authority gate PRD-17 D-e keeps deliberately on the human side, and this module does not move
it: it runs on a session somebody already established at a terminal.

**The credential does not expire, and that is the decision, not an oversight.** `gban keys
mint` posts to `/api/fleet/keys`, which is `mint_fleet_key`, which sets `FLEET_KEY_DAYS = 1`.
That is right for a wave credential and wrong for this: enabling delegation on a project is not
a wave, and a credential that dies overnight turns "delegation is set up" into a thing that
silently stops being true. The seat is the object with a TTL — thirty minutes, single use — and
that is where expiry belongs.

**Where the entry is written is a correctness question, not a preference.** There is more than
one parent harness. Claude Code reads `~/.claude.json`'s per-project `mcpServers` (JSON) in
preference to a repository's `.mcp.json`. Grok reads `~/.grok/config.toml`'s `mcp_servers`
(TOML, snake_case — `mcpServers` parses and loads nothing, GRPH-575). Writing only Claude's
file while a Grok session holds a different key reports success and leaves `delegate`
unadvertised, which the agent reads as the tool not existing (GRPH-825). Codex reads
`$CODEX_HOME/config.toml` (default `~/.codex/config.toml`), also `mcp_servers`, but an HTTP
server's headers are an `http_headers` inline table there, not Grok's `headers` subtable
(GRPH-2323). So setup writes
every file that would actually be read, and verifies a key from those files — not only the
Claude one.

A working credential that is missing `gbfleet` is not left alone. Reuse skips a *mint*, never
a write: a PASS report with no supervisor server is a lie.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import plistlib
import re
import shlex
import ipaddress
import shutil
import socket
import subprocess
import time
import tomllib
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from gban import adopt, config, doctor as doctor_mod, gitignore, harness as harness_mod, machine as machine_mod
from gban.client import Client, Refused, Unreachable
from gban.doctor import FAIL, PASS, UNKNOWN, _line

#: What the delegating agent's credential must be able to see. `fleet` carries `delegate` and
#: `mint_enrolment`; `prd` rides along because a planner that may author a spec and cannot see
#: the verbs for it fails by absence, which reads as the tools not existing.
TIERS = ["fleet", "prd"]

#: Every tier `POST /api/api-keys` will accept, in the order `tool_tiers.TIERS` states them
#: (`backend/app/services/tool_tiers.py`). This package cannot import that module. An unknown
#: name is refused here, before the mint, because the server's 422 is the request the person
#: was told would not be sent — and a name this list omits that the server would accept is
#: the same drift, so the list is the whole set.
KNOWN_TIERS = ("prd", "codegraph", "fleet", "misc")

#: The MCP server names written into the harness config. `graphban` matches what the Settings
#: install snippets emit, so a machine set up by hand and one set up here agree.
LEDGER_SERVER = "graphban"
FLEET_SERVER = "gbfleet"

#: The agents `gban setup` writes a harness config for (see `destinations`). The web
#: quick-start's agent picker offers the gban route to exactly these and switches the rest to
#: paste-a-key (GRPH-P67 G9). `scripts/gen_gban_agents.py` exports this to the web bundle;
#: `cli/tests/test_setup.py` fails when that file drifts, so adding a harness here is the
#: one edit that changes what the dialog offers.
SETUP_AGENTS = ("claude", "grok")

#: The commands the quick-start dialog's gban route shows, in order, with `{server}` and
#: `{project}` filled in by the web app. Exported beside SETUP_AGENTS so the dialog never
#: types its own copy; `cli/tests/test_setup.py` parses each with `gban.cli._parser()`, so a
#: flag that moves (e.g. `--server` is a top-level option, not a `login` one) fails a test
#: rather than a person's terminal.
#:
#: The order is the trial path README.md and docs/getting-started.md lead with (GRPH-P123):
#: install, reach the server, `gban adopt` (the plan), `--apply`, and `--undo` to back out.
#: The dialog is shown by a server that already runs, so its "reach the server" step is
#: `login` to that server where the docs have `gban server install` for a new one. The last
#: entry is the fallback for a project with no repo: adopt needs a checkout, setup does not.
QUICKSTART_COMMANDS = (
    "uv tool install graphban-cli && uv tool install graphban-fleet",
    "gban --server {server} login",
    "gban --server {server} login --pair",
    "gban adopt",
    "gban adopt --apply",
    "gban adopt --undo",
    "gban --project {project} setup",
)


# ---- where the config goes ------------------------------------------------------------------

def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_PATH") or (Path.home() / ".claude.json"))


def grok_home() -> Path:
    """Grok's user MCP file. `GROK_CONFIG_PATH` is the test seam, matching `CLAUDE_CONFIG_PATH`.

    Grok itself has no such env; the default path is what it actually reads.
    """
    return Path(os.environ.get("GROK_CONFIG_PATH") or (Path.home() / ".grok" / "config.toml"))


def codex_home() -> Path:
    """Codex's user MCP file. `CODEX_HOME` is Codex's own override, so it is also the seam."""
    root = os.environ.get("CODEX_HOME")
    return (Path(root) if root else Path.home() / ".codex") / "config.toml"


def codex_installed() -> bool:
    """The same test `machine._harnesses` uses to say Codex is on this machine."""
    return shutil.which("codex") is not None


def codex_dest_path() -> Path | None:
    """Codex's user file when Codex is installed and that file already exists, else None.

    Not created: a machine that has never run Codex is not given a harness (GRPH-2323), the
    same rule as Grok's file.
    """
    if not codex_installed():
        return None
    path = codex_home()
    return path if path.exists() else None


def grok_workspace(repo: Path, grok_config: Path | None = None) -> Path:
    """Where Grok's gbfleet MCP cuts worktrees (GRPH-826).

    Grok's `workspace` sandbox can write `~/.grok/` and the repository, and cannot write a
    sibling of the repo. gbfleet's default (`<repo>-gbfleet`) is that sibling — right for
    Claude, unusable here. This path sits next to Grok's config, outside git.
    """
    return (grok_config or grok_home()).resolve().parent / "gbfleet-wt" / repo.name


def workspace_writable(path: Path) -> tuple[bool, str]:
    """The same probe `gbfleet doctor` uses. Setup must not PASS a dest doctor would FAIL."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".gbfleet-setup"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        return True, ""
    except OSError as exc:
        return False, str(exc)


@dataclass(frozen=True)
class Dest:
    """One file a parent harness will actually read."""

    harness: str
    scope: str
    path: Path
    dialect: str  # "json" | "toml"


def shadowing_entry(repo: Path, home: Path | None = None) -> bool:
    """Does the user file already declare either of our servers for this repository?

    If it does, the repository's `.mcp.json` cannot be read for that server however correct
    it is, so a setup that wrote there and reported success would be reporting a fiction.
    EITHER server, not only `graphban`: a local entry holding only `gbfleet` keeps its key
    for the supervisor while `.mcp.json` hands the planner another (GRPH-1653).
    """
    path = home or claude_home()
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    entry = (blob.get("projects") or {}).get(str(repo.resolve()), {})
    declared = entry.get("mcpServers") or {}
    return LEDGER_SERVER in declared or FLEET_SERVER in declared


def tracked_by_git(path: Path) -> bool:
    """Is this file under version control? A credential written into a tracked file is one
    commit from a public repository, and the fact that it is not committed YET is not a
    property anybody maintains on purpose."""
    try:
        done = subprocess.run(["git", "-C", str(path.parent), "ls-files", "--error-unmatch",
                               str(path)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _ignored_in(repo: Path, path: Path) -> bool:
    """`gitignore.ignored` takes a repo-relative path. A dest outside the repo is not
    this question — user-scope files live in `$HOME` and cannot be committed here."""
    try:
        rel = path.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        return True
    return gitignore.ignored(repo, rel)


def target(repo: Path, scope: str, home: Path | None = None) -> tuple[str, Path, str]:
    """`(scope, path, why)` — where the entries will be written, and the reason.

    `--scope project` is honoured unless the user file already shadows it, in which case the
    write would be invisible and the shadow is repaired instead. That is not overriding the
    flag: the flag asks for a working configuration, and there is only one place to put one.
    """
    user = home or claude_home()
    if scope == "project" and shadowing_entry(repo, home):
        return ("user", user,
                f"{user} already declares {LEDGER_SERVER} or {FLEET_SERVER} for this "
                "repository and outranks "
                ".mcp.json, so the project file could not be read")
    if scope == "project":
        return "project", repo / ".mcp.json", ""
    return "user", user, ""


def destinations(repo: Path, scope: str, home: Path, grok: Path,
                 codex: Path | None = None) -> tuple[list[Dest], list[dict]]:
    """Every parent-harness file that would actually be read, plus findings about the ones
    that will not.

    Claude is always a destination (created if missing) — that is the original setup. Grok's
    user file is a destination only when it already exists: creating `~/.grok/config.toml` for
    a machine that has never run Grok would be inventing a harness. `--scope project` also
    writes `repo/.grok/config.toml` unless git tracks it, the same refusal as `.mcp.json`.

    Codex's user file (`codex`, default `codex_dest_path()`) follows Grok's rule: written only
    when Codex is installed and the file already exists, and never under `--scope project`.
    """
    if codex is None:
        codex = codex_dest_path()
    lines: list[dict] = []
    dests: list[Dest] = []

    claude_scope, claude_path, why = target(repo, scope, home)
    if why:
        lines.append(_line("config", UNKNOWN, "scope", why))
    if claude_scope == "project" and tracked_by_git(claude_path):
        lines.append(_line("config", FAIL, "target",
                           f"git tracks {claude_path} — writing a key there would commit it. "
                           "Re-run with --scope user, which writes outside the repository"))
    else:
        dests.append(Dest("claude", claude_scope, claude_path, "json"))

    if grok.exists() and scope != "project":
        dests.append(Dest("grok", "user", grok, "toml"))
    if codex is not None and codex.exists() and scope != "project":
        dests.append(Dest("codex", "user", codex, "toml"))

    if scope == "project":
        # GRPH-1661. `--scope project` writes beside the repo and nothing else. Grok's user
        # file has ONE `mcp_servers` table for every repository, so writing it here repointed
        # the operator's main repo at this one — and `--auto` did it once per sibling.
        untouched = [str(p) for p in (home, grok, codex) if p is not None and p.exists()
                     and not any(d.path == p for d in dests)]
        if untouched:
            lines.append(_line("config", PASS, "user config",
                               f"left alone: {', '.join(untouched)} — --scope project writes "
                               "only beside the repository"))
        grok_proj = repo / ".grok" / "config.toml"
        if tracked_by_git(grok_proj):
            lines.append(_line("config", FAIL, "target",
                               f"git tracks {grok_proj} — writing a key there would commit it. "
                               "Re-run with --scope user, which writes ~/.grok/config.toml"))
        elif not any(d.path == grok_proj for d in dests):
            dests.append(Dest("grok", "project", grok_proj, "toml"))
    return dests, lines


# ---- the entries ----------------------------------------------------------------------------

def directory_entries(url: str) -> dict:
    """The global form for harnesses with ONE `mcp_servers` table (Grok, Codex) (GRPH-2686).

    No repository path, no project id and no key: both entries run `gban mcp`, which resolves
    the project from the directory the harness started in and takes that project's stored key
    from `supervisor.json`. One entry then serves every adopted repository, so setup in a
    second repository leaves the file as it is.
    """
    return {
        LEDGER_SERVER: {"command": "gban", "args": ["mcp", "--server", url.rstrip("/")]},
        FLEET_SERVER: {"command": "gban",
                       "args": ["mcp", "--fleet", "--server", url.rstrip("/")]},
    }


def entries(url: str, project: str, key: str, repo: Path,
            workspace: Path | None = None) -> dict:
    """The two servers a delegating planner holds: the ledger over HTTP, which arbitrates, and
    the supervisor over stdio, which does not. The supervisor takes the credential through its
    environment rather than its arguments, because `ps` is world-readable.

    `workspace` is Grok-only (GRPH-826). Claude can write gbfleet's sibling default; Grok's
    sandbox cannot. Passing it for Claude would move Claude's worktrees for no reason.
    """
    args = ["mcp", "--repo", str(repo), "--server", url.rstrip("/"), "--project", project]
    if workspace is not None:
        args += ["--workspace", str(workspace)]
    return {
        LEDGER_SERVER: {"type": "http", "url": url.rstrip("/") + "/api/mcp",
                        "headers": {"X-API-Key": key}},
        FLEET_SERVER: {"command": "gbfleet",
                       "args": args,
                       "env": {doctor_mod.SUPERVISOR_KEY_ENV: key}},
    }


def write_entries(path: Path, scope: str, repo: Path, servers: dict) -> None:
    """Merge, never replace. These files hold other people's servers and, in the user file's
    case, everything else the harness keeps."""
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        blob = {}
    if not isinstance(blob, dict):
        blob = {}
    if scope == "user":
        projects = blob.setdefault("projects", {})
        entry = projects.setdefault(str(repo.resolve()), {})
        entry.setdefault("mcpServers", {}).update(servers)
    else:
        blob.setdefault("mcpServers", {}).update(servers)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(blob, indent=2, sort_keys=True) + "\n", encoding="utf-8")


_TABLE_HEADER = re.compile(r"^\[([^\[\]]+)\]\s*$")
_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def _toml_string(value: str) -> str:
    """A TOML basic string. The api key and url arrive from the server; a `"` in either
    would emit a file Grok fails to parse, which reads as having no tools."""
    out = ['"']
    for ch in value:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch < " " or ch == "\x7f":
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _drop_grok_servers(text: str, names: set[str]) -> str:
    """Strip `[mcp_servers.<name>]` and nested subtables, leaving every other table.

    Split on lines that *start* a table. `args = ["mcp", ...]` contains `[` and is not a
    header — walking until the next `[` would stop in the middle of the array and leave garbage.
    """
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        matched = _TABLE_HEADER.match(line)
        if matched:
            parts = matched.group(1).split(".")
            skipping = (len(parts) >= 2 and parts[0] == "mcp_servers" and parts[1] in names)
        if not skipping:
            out.append(line)
    return "".join(out)


def _render_grok_server(name: str, spec: dict) -> str:
    table = f"mcp_servers.{name}"
    if spec.get("url"):
        lines = [f"[{table}]", f"url = {_toml_string(str(spec['url']))}", "enabled = true"]
        headers = spec.get("headers") or {}
        if headers:
            lines.append("")
            lines.append(f"[{table}.headers]")
            for header, value in headers.items():
                key = header if _BARE_TOML_KEY.match(header) else _toml_string(header)
                lines.append(f"{key} = {_toml_string(str(value))}")
        return "\n".join(lines)
    lines = [f"[{table}]"]
    if spec.get("command"):
        lines.append(f"command = {_toml_string(str(spec['command']))}")
    args = spec.get("args") or []
    if args:
        lines.append("args = [" + ", ".join(_toml_string(str(a)) for a in args) + "]")
    env = spec.get("env") or {}
    if env:
        inner = ", ".join(f"{k} = {_toml_string(str(v))}" for k, v in env.items())
        lines.append(f"env = {{ {inner} }}")
    lines.append("enabled = true")
    return "\n".join(lines)


def _render_codex_server(name: str, spec: dict) -> str:
    """Codex 0.174's shape: an HTTP server's headers are `http_headers`, an inline table.

    `codex mcp add --bearer-token-env-var` would keep the key out of the file, but Claude and
    Grok carry it in the file, and so does this — measured to load with `codex mcp list`.
    """
    table = f"mcp_servers.{name}"
    lines = [f"[{table}]"]
    if spec.get("url"):
        lines.append(f"url = {_toml_string(str(spec['url']))}")
        headers = spec.get("headers") or {}
        if headers:
            inner = ", ".join(f"{_toml_string(str(h))} = {_toml_string(str(v))}"
                              for h, v in headers.items())
            lines.append(f"http_headers = {{ {inner} }}")
        return "\n".join(lines)
    if spec.get("command"):
        lines.append(f"command = {_toml_string(str(spec['command']))}")
    args = spec.get("args") or []
    if args:
        lines.append("args = [" + ", ".join(_toml_string(str(a)) for a in args) + "]")
    env = spec.get("env") or {}
    if env:
        inner = ", ".join(f"{k} = {_toml_string(str(v))}" for k, v in env.items())
        lines.append(f"env = {{ {inner} }}")
    return "\n".join(lines)


def write_grok_toml(path: Path, servers: dict, render=_render_grok_server) -> None:
    """Merge our two servers into Grok's user/project config without rewriting the rest.

    The file holds UI, hooks, sandbox, and other people's servers. `json.dumps` of a parsed
    blob would drop comments and turn `mcp_servers` into the wrong shape. Replace only the
    tables we own.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    text = _drop_grok_servers(text, set(servers)).rstrip()
    blocks = [render(name, spec) for name, spec in servers.items()]
    body = ("\n\n".join(blocks) + "\n") if not text else (text + "\n\n" + "\n\n".join(blocks) + "\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o600)


def _fleet_target(spec: dict | None) -> tuple[str, str] | None:
    """`(repo, project)` a `gbfleet` server entry points at, from its `--repo`/`--project`."""
    if not isinstance(spec, dict):
        return None
    args = [str(a) for a in (spec.get("args") or [])]

    def after(flag: str) -> str:
        return args[args.index(flag) + 1] if flag in args[:-1] else ""

    found = (after("--repo"), after("--project"))
    return found if any(found) else None


def _same_target(old: tuple[str, str], repo: Path, project: str) -> bool:
    """Compared resolved: `.` and the absolute path are one repository, not a replacement."""
    was_repo, was_project = old
    try:
        same_repo = Path(was_repo).resolve() == repo.resolve()
    except (OSError, ValueError):
        same_repo = was_repo == str(repo)
    return same_repo and was_project == project


def existing_target(dest: Dest, repo: Path) -> tuple[str, str] | None:
    """What the entry this write would replace points at, or None when there is none."""
    try:
        text = dest.path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        if dest.dialect == "toml":
            servers = tomllib.loads(text).get("mcp_servers") or {}
        else:
            blob = json.loads(text)
            if dest.scope == "user":
                blob = ((blob.get("projects") or {}).get(str(repo.resolve())) or {})
            servers = blob.get("mcpServers") or {}
    except (ValueError, tomllib.TOMLDecodeError, AttributeError):
        return None
    return _fleet_target(servers.get(FLEET_SERVER))


def entry_value(dest: Dest, repo: Path, name: str) -> tuple[list[str], object, bool]:
    """`(key, value, existed)` for one server entry in a harness file, read without writing.

    `key` is the path to the entry inside the file: Claude's user file keys it by project
    (`projects.<repo>.mcpServers.<name>`); a TOML `mcp_servers` table is one per file. This is
    what an adopt records for a home config, instead of a copy of a file other repos share.
    """
    if dest.dialect == "toml":
        key = ["mcp_servers", name]
    elif dest.scope == "user":
        key = ["projects", str(repo.resolve()), "mcpServers", name]
    else:
        key = ["mcpServers", name]
    try:
        text = dest.path.read_text(encoding="utf-8")
        blob = tomllib.loads(text) if dest.dialect == "toml" else json.loads(text)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return key, None, False
    node: object = blob
    for part in key:
        if not isinstance(node, dict) or part not in node:
            return key, None, False
        node = node[part]
    return key, node, True


def backup(path: Path, now: float | None = None) -> Path:
    """A timestamped copy beside `path`, owner-only: it holds the credential the file did.

    Inside an adopt no copy is made: the adopt manifest already holds the file (repo) or the
    entry being replaced (home), and that manifest's path is returned in its place.
    """
    saved = adopt.saved_as()
    if saved is not None:
        adopt.touch(path)
        return saved
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    copy = path.with_name(f"{path.name}.bak-{stamp}")
    n = 1
    while copy.exists():
        n += 1
        copy = path.with_name(f"{path.name}.bak-{stamp}-{n}")
    shutil.copy2(path, copy)
    # `chmod 0600` alone is a no-op on NTFS; the ACL is what keeps the key owner-only there.
    config._make_private(copy)
    return copy


def write_dest(dest: Dest, repo: Path, servers: dict) -> None:
    if dest.harness == "codex":
        write_grok_toml(dest.path, servers, render=_render_codex_server)
        return
    if dest.dialect == "toml":
        write_grok_toml(dest.path, servers)
        return
    write_entries(dest.path, dest.scope, repo, servers)


def _key_from_servers(servers: dict) -> str:
    """The minted agent key, from the ledger header first and the supervisor env second.

    Setup writes both. The field walk that reopened GRPH-782 scraped
    `mcp_servers.gbfleet.env.GBFLEET_API_KEY` because that is what `gbfleet` actually
    reads; a lookup that only knows the ledger header would miss a dest that has the
    supervisor entry and not the ledger one.
    """
    ledger = servers.get(LEDGER_SERVER) or {}
    # `http_headers` is Codex's spelling of the same table (GRPH-2323).
    headers = ledger.get("headers") or ledger.get("http_headers") or {}
    header = str(headers.get("X-API-Key") or "") if isinstance(headers, dict) else ""
    if header:
        return header
    env = (servers.get(FLEET_SERVER) or {}).get("env") or {}
    return str(env.get(doctor_mod.SUPERVISOR_KEY_ENV) or "")


def grok_key(path: Path) -> str:
    try:
        blob = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return ""
    return _key_from_servers(blob.get("mcp_servers") or {})


def grok_sandbox_profile(path: Path) -> str:
    """Grok's `[sandbox] profile`, or "" when unset or `off` (GRPH-838).

    Read for what it does to CHILDREN: the profile is applied to the Grok process, `gbfleet
    mcp` is its child, and every vendor spawned from there inherits it. Setup cannot fix that
    — it is the operator's sandbox — but a setup that reports PASS and leaves the first wave
    to die at exit 1 with four different vendor errors is the silence this line replaces.
    """
    try:
        blob = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return ""
    profile = str(((blob.get("sandbox") or {}).get("profile")) or "")
    return "" if profile == "off" else profile


def dest_key(dest: Dest, repo: Path) -> str:
    if dest.dialect == "toml":
        return grok_key(dest.path)
    return existing_key(dest.path, dest.scope, repo)


# ---- the ledger side -------------------------------------------------------------------------

def grant_tiers(extra: list[str] | None) -> list[str]:
    """`fleet` and `prd`, then each named tier once, in the order it was asked for."""
    out = list(TIERS)
    for name in extra or []:
        if name not in out:
            out.append(name)
    return out


def unknown_tiers(extra: list[str] | None) -> list[str]:
    """Names `--tier` was given that `POST /api/api-keys` will not accept."""
    known = set(KNOWN_TIERS)
    bad: list[str] = []
    for name in extra or []:
        if name not in known and name not in bad:
            bad.append(name)
    return bad


def _tier_phrase(names: list[str]) -> str:
    if len(names) == 1:
        return f"the {names[0]} tier"
    return f"the {', '.join(names[:-1])} and {names[-1]} tiers"


def mint(client: Client, project: str, label: str = "",
         tiers: list[str] | None = None) -> dict:
    """A project-scoped agent credential that can delegate, and does not expire.

    `tiers` is the full grant from `grant_tiers`. None keeps the fleet+prd mint.
    """
    return client.call("POST", "/api/api-keys",
                       {"name": label or f"{project} delegation",
                        "project_id": project,
                        # NULL, deliberately. See the module docstring: only seats expire.
                        "expires_in_days": None,
                        "tool_tiers": list(TIERS if tiers is None else tiers),
                        "origin": "gban_setup"})


def verify(url: str, key: str, project: str) -> list[dict]:
    """Ask the credential what it can see, rather than assuming the mint did what it said.

    `get_context` is the only call that answers all three questions at once, and each of them
    has failed silently in this product before: a key pinned to the wrong project, a key
    without write, and a manifest missing a tier — which an agent reads as the tool not
    existing rather than as a grant it lacks.
    """
    try:
        got = Client(url, api_key=key).call(
            "POST", "/api/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "get_context", "arguments": {"project_id": project}}})
    except (Unreachable, Refused) as exc:
        return [_line("ledger", FAIL, "credential", f"minted, but unusable: {exc}")]
    try:
        ctx = json.loads(got["result"]["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        return [_line("ledger", UNKNOWN, "credential",
                      "the server answered get_context in a shape this version cannot read")]
    out = []
    writable = ctx.get("writable_projects") or []
    out.append(_line("ledger", PASS if project in writable else FAIL, "write",
                     f"{project} is writable" if project in writable else
                     f"the key cannot write {project} — you can read it but not write it, so "
                     "an agent on this key can claim nothing"))
    # GRPH-1300. Write access and a fleet manifest are not a supervisor key. The
    # observations route — `fleet._supervisor_wave_key` — wants planner, and either a
    # fleet wave or a key scoped to this project. An unscoped key that can write the
    # project used to pass every check above and be reused; the drain then 403'd on
    # every base and every lease. UNKNOWN (the server did not say) is not a pass, so
    # it is not reused either. A fresh mint is project-scoped and holds planner.
    status, why = doctor_mod.supervisor_verdict(ctx, project)
    if status != PASS:
        out.append(_line("ledger", status, "supervisor", why))
    missing = {_tier_id(t) for t in (ctx.get("missing_tiers") or [])}
    out.append(_line("ledger", PASS if "fleet" not in missing else FAIL, "fleet tools",
                     "delegate and mint_enrolment are in the manifest" if "fleet" not in missing
                     else "the fleet tier is missing, so `delegate` is not advertised — an "
                          "agent reads that as the tool not existing"))
    return out


def _tier_id(t) -> str:
    """Live `get_context` spells it `tier`. A mock that used `name` made verify PASS against
    a key that could not see `delegate` — the Grok case, wearing test clothes (GRPH-825)."""
    if isinstance(t, dict):
        return str(t.get("tier") or t.get("name") or "")
    return str(t)


def _list_api_keys(client: Client) -> list[dict] | None:
    """`GET /api/api-keys` as the session. None when the list cannot be read.

    An unread list is not "every key has an owner": reuse and the copies guard both
    treat None as unknown and refuse to keep an unowned key in place (GRPH-2722).
    """
    try:
        listed = client.call("GET", "/api/api-keys")
    except (Unreachable, Refused):
        return None
    if not isinstance(listed, list):
        return None
    return [row for row in listed if isinstance(row, dict)]


def _key_ownership(listed: list[dict] | None, key: str) -> str:
    """`owned`, `unowned`, `dead`, or `unknown` for `key`, matched by the list prefix.

    The list never returns the plaintext. The prefix is the mint prefix plus four
    characters (`backend/app/security/apikey.py`). An unread list, or a key the list
    does not name, is `unknown` — treating that as owned would reuse a key minted
    before owners.
    """
    if listed is None or not key:
        return "unknown"
    prefix = key[:10]
    live: list[dict] = []
    dead = False
    for row in listed:
        if str(row.get("prefix") or "") != prefix:
            continue
        if row.get("revoked"):
            dead = True
        else:
            live.append(row)
    if any(row.get("unowned") for row in live):
        return "unowned"
    if live:
        return "owned"
    if dead:
        return "dead"
    return "unknown"


#: A browser sign-in this close to its end date takes its keys with it soon enough to replace
#: them now (GRPH-3587). The Settings Sessions list warns at the same distance.
ENDING_SOON_DAYS = 14


def _owner_session_ids(listed: list[dict] | None, key: str) -> set[str]:
    """The sign-ins whose end stops `key`: the owner of each live session-owned row that
    carries its prefix. A person- or org-owned key outlives every sign-in."""
    out: set[str] = set()
    for row in listed or []:
        if str(row.get("prefix") or "") != key[:10] or row.get("revoked"):
            continue
        if row.get("owner_kind") in ("session", None):
            sid = row.get("owner_id") or row.get("session_id")
            if sid:
                out.add(str(sid))
    return out


def _ending_sign_in(client: Client, listed: list[dict] | None, key: str,
                    now: float | None = None) -> tuple[str, str]:
    """Whether `key` stops soon with a sign-in that is not this one.

    `("ending", date)` when another browser sign-in owns it and ends within
    `ENDING_SOON_DAYS`, `("unknown", why)` when its sign-in cannot be read, else `("", "")`.
    A new mint belongs to the current sign-in, so the current one is never a reason to mint.
    """
    owners = _owner_session_ids(listed, key)
    if not owners:
        return "", ""
    try:
        sessions = client.call("GET", "/api/auth/sessions")
    except (Unreachable, Refused) as exc:
        return "unknown", str(exc)
    if not isinstance(sessions, list):
        return "unknown", "the server did not return a list of sign-ins"
    rows = {str(r.get("id")): r for r in sessions if isinstance(r, dict)}
    limit = (time.time() if now is None else now) + ENDING_SOON_DAYS * 86400
    for sid in sorted(owners):
        row = rows.get(sid)
        if row is None:
            return "unknown", f"the server does not list sign-in {sid}"
        if row.get("current") or row.get("kind") != "browser" or not row.get("ends_at"):
            continue
        try:
            end = datetime.fromisoformat(str(row["ends_at"]))
        except ValueError:
            return "unknown", f"sign-in {sid} has an unreadable end date"
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if end.timestamp() < limit:
            return "ending", end.date().isoformat()
    return "", ""


def existing_key(path: Path, scope: str, repo: Path) -> str:
    """The key already configured here, if any. Idempotence rests on this: a second run that
    re-minted would leave a live orphan credential behind on every invocation."""
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    servers = ((blob.get("projects") or {}).get(str(repo.resolve()), {}).get("mcpServers")
               if scope == "user" else blob.get("mcpServers")) or {}
    return _key_from_servers(servers)


# ---- what Claude Code actually loads -----------------------------------------------------------
#
# Every check above reads a key from the file setup wrote. Claude Code does not load "the file
# setup wrote": it loads each server by name from the highest scope that declares it — the
# local project entry in ~/.claude.json, then the repository's .mcp.json, then the user-scope
# top-level `mcpServers`. So `graphban` and `gbfleet` can come from different files with
# different keys, and every file can look right on its own while the planner mints seats on
# key A and the supervisor polls them with key B: 404 on B, which did not mint them, and 403
# "not a supervisor key" on A when A is unscoped (GRPH-1653). These lines report the pair
# Claude Code will actually hold.

#: Claude Code's precedence, highest first. The label is what a person greps for.
CLAUDE_SCOPES = ("local", "project", "user")


@dataclass(frozen=True)
class Effective:
    """One server as Claude Code will load it: the key it carries and where it came from."""

    key: str
    scope: str
    path: Path

    def source(self) -> str:
        if self.scope == "local":
            return f"the local project entry in {self.path}"
        if self.scope == "project":
            return str(self.path)
        return f"the user-scope mcpServers in {self.path}"


def fingerprint(key: str) -> str:
    """Enough to tell two keys apart and to find one in Settings → API keys, never the key.

    The display prefix is what the server already shows (`gb_sk_` plus four, apikey.py); the
    digest separates two keys that share it.
    """
    if not key:
        return "(no key)"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    shown = key[: len("gb_sk_") + 4] if key.startswith("gb_sk_") else ""
    return f"{shown}… sha256:{digest}" if shown else f"sha256:{digest}"


def _server_key(name: str, spec) -> str:
    """The key THIS server sends — not `_key_from_servers`' fallback, which would read the
    other server's key and call the pair consistent."""
    if not isinstance(spec, dict):
        return ""
    if name == LEDGER_SERVER:
        return str((spec.get("headers") or {}).get("X-API-Key") or "")
    return str((spec.get("env") or {}).get(doctor_mod.SUPERVISOR_KEY_ENV) or "")


def _servers_in(path: Path, local_for: Path | None = None) -> dict:
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(blob, dict):
        return {}
    if local_for is not None:
        blob = (blob.get("projects") or {}).get(str(local_for.resolve())) or {}
    servers = blob.get("mcpServers") if isinstance(blob, dict) else None
    return servers if isinstance(servers, dict) else {}


def claude_effective(repo: Path, home: Path | None = None) -> dict[str, Effective]:
    """Resolve `graphban` and `gbfleet` the way Claude Code does: the first scope in
    CLAUDE_SCOPES that declares the server wins, whatever its key looks like."""
    user = home or claude_home()
    mcp = repo / ".mcp.json"
    scopes = (("local", user, _servers_in(user, local_for=repo)),
              ("project", mcp, _servers_in(mcp)),
              ("user", user, _servers_in(user)))
    out: dict[str, Effective] = {}
    for name in (LEDGER_SERVER, FLEET_SERVER):
        for scope, path, servers in scopes:
            if name in servers:
                out[name] = Effective(_server_key(name, servers[name]), scope, path)
                break
    return out


def _ask_context(url: str, key: str, project: str) -> tuple[dict | None, str]:
    try:
        got = Client(url, api_key=key).call(
            "POST", "/api/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "get_context", "arguments": {"project_id": project}}})
    except (Unreachable, Refused) as exc:
        return None, str(exc)
    try:
        return json.loads(got["result"]["content"][0]["text"]), ""
    except (KeyError, IndexError, TypeError, ValueError):
        return None, "the server answered get_context in a shape this version cannot read"


def effective_lines(url: str, project: str, repo: Path, home: Path | None = None) -> list[dict]:
    """The pair Claude Code will hold, judged as a pair (GRPH-1653)."""
    eff = claude_effective(repo, home)
    lines: list[dict] = []
    for name in (LEDGER_SERVER, FLEET_SERVER):
        got = eff.get(name)
        if got is None:
            lines.append(_line("claude", FAIL, f"effective {name}",
                               "Claude Code declares no such server for this repository in "
                               "any scope it reads (local project entry, .mcp.json, user)"))
        elif not got.key:
            lines.append(_line("claude", FAIL, f"effective {name}",
                               f"loaded from {got.source()}, which carries no key"))
        else:
            lines.append(_line("claude", PASS, f"effective {name}",
                               f"{fingerprint(got.key)} from {got.source()}"))
    ledger, fleet = eff.get(LEDGER_SERVER), eff.get(FLEET_SERVER)
    if not (ledger and ledger.key):
        return lines
    if fleet and fleet.key and fleet.key != ledger.key:
        lines.append(_line(
            "claude", FAIL, "effective keys",
            f"Claude Code loads {LEDGER_SERVER} with {fingerprint(ledger.key)} from "
            f"{ledger.source()} and {FLEET_SERVER} with {fingerprint(fleet.key)} from "
            f"{fleet.source()}. Seats the planner mints on the first are invisible to the "
            "supervisor on the second (404), and an unscoped key cannot supervise at all "
            f"(403). `gban setup` writes both into the local project entry, which outranks "
            "every other scope; the user-scope entry is left for other projects"))
    ctx, why = _ask_context(url, ledger.key, project)
    if ctx is None:
        lines.append(_line("claude", FAIL, "effective scope",
                           f"{LEDGER_SERVER}'s key {fingerprint(ledger.key)} from "
                           f"{ledger.source()} is unusable: {why}"))
    else:
        status, why = doctor_mod.supervisor_verdict(ctx, project)
        lines.append(_line(
            "claude", status, "effective scope",
            f"{LEDGER_SERVER}'s key {fingerprint(ledger.key)} from "
            f"{ledger.source()}: {why}"))
    return lines


# ---- the act ---------------------------------------------------------------------------------

def _tiers_lacking(url: str, key: str, project: str, named: list[str]) -> list[str]:
    """Named tiers this key's `missing_tiers` still lists, in the order they were asked for.

    Called only after `verify` passed, so a missing `fleet` tier has already refused the
    key for a different reason. `verify` does not return the set. A second `get_context`
    that fails is treated as lacking every named tier: reading "not missing" from a call
    that did not answer would reuse a key that may not have the tier just asked for.
    """
    if not named:
        return []
    ctx, _why = _ask_context(url, key, project)
    if ctx is None:
        return list(dict.fromkeys(named))
    missing = {_tier_id(t) for t in (ctx.get("missing_tiers") or [])}
    out: list[str] = []
    for name in named:
        if name in missing and name not in out:
            out.append(name)
    return out


def run(client: Client, url: str, project: str, repo: Path, *, scope: str = "user",
        install: bool = True, home: Path | None = None,
        grok: Path | None = None, permissions: bool = True,
        supervise: bool = True, tiers: list[str] | None = None) -> tuple[list[dict], int, dict]:
    """Enable delegation, and report what is now true rather than what was attempted.

    `supervise=False` leaves the supervisor to the caller: `gban adopt --apply` installs it in
    its own services step, after the skills and the playbook pack (GRPH-2416).

    `tiers` are extra tool tiers on top of `fleet` and `prd` (`gban setup --tier`, repeatable).
    An unknown name is refused before any mint. A configured key that works but lacks one of
    them is replaced: tiers are fixed at mint and no route changes them.
    """
    lines: list[dict] = []
    bad = unknown_tiers(tiers)
    if bad:
        lines.append(_line(
            "config", FAIL, "tier",
            f"unknown tier {', '.join(bad)}; valid tiers: {', '.join(KNOWN_TIERS)}"))
        return lines, 1, {}
    wanted = grant_tiers(tiers)
    if not is_repo(repo):
        # UNKNOWN rather than a refusal, because only HALF of this needs a repository. The
        # ledger entry works anywhere; the supervisor cuts worktrees, and `--repo` pointed at
        # something git does not know is a spawn that fails later, on the first child, with a
        # git error rather than a setup one. `--auto` already skips non-repositories, so
        # without this the same command answered the same question two ways.
        lines.append(_line("config", UNKNOWN, "repository",
                           f"{repo} is not a git repository — the ledger half is fine, but "
                           "gbfleet cuts a worktree per child and will refuse here"))
    else:
        # Before any key hits the tree. A warning after the write is how `.mcp.json`
        # ships; gitignore.ensure is the mechanical act, and the per-dest refusal
        # below is the gate on the call.
        lines += gitignore.ensure(repo)
    dests, dest_lines = destinations(repo, scope, home or claude_home(), grok or grok_home())
    lines += dest_lines
    if not dests:
        return lines, 1, {}

    seen: list[str] = []
    for dest in dests:
        found = dest_key(dest, repo)
        if found and found not in seen:
            seen.append(found)

    # A directory-resolved entry carries no key; the one setup stored for this project is the
    # candidate, so a second run reuses it instead of minting again.
    stored = config.stored_supervisor_key(project)
    if stored and stored not in seen:
        seen.append(stored)

    key, reused, minted_id = "", False, None
    lacked: list[str] = []
    unowned = False
    ending = ""
    listed = _list_api_keys(client) if seen else None
    for candidate in seen:
        checks = verify(url, candidate, project)
        if all(c["status"] == PASS for c in checks):
            # Works, and still may lack a tier named on the command line. `verify` only
            # requires `fleet`. Tiers are fixed at mint, so the gap is a new key, not a patch.
            gap = _tiers_lacking(url, candidate, project, list(tiers or []))
            if gap:
                lacked = gap
                continue
            # GRPH-2722: a key minted before owners still verifies. Reusing it is how
            # `gban setup` kept the same unowned key in supervisor.json, the harness
            # config and the drain env, and the copies guard then had nothing to swap.
            if _key_ownership(listed, candidate) != "owned":
                unowned = True
                continue
            # GRPH-3587: a key still working today may stop with an older browser sign-in,
            # however recently the person signed in again.
            state, detail = _ending_sign_in(client, listed, candidate)
            if state == "ending":
                ending = detail
                continue
            if state == "unknown":
                lines.append(_line(
                    "config", UNKNOWN, "credential",
                    "the configured credential is kept, but whether its sign-in ends soon "
                    f"could not be checked: {detail}"))
            key, reused = candidate, True
            break
    if seen and not reused:
        if ending:
            lines.append(_line(
                "config", UNKNOWN, "credential",
                f"the configured credential belongs to an earlier browser sign-in that ends on "
                f"{ending}, so a key owned by this sign-in is being minted; reload any drain "
                "still on the old key"))
        elif lacked:
            lines.append(_line(
                "config", UNKNOWN, "credential",
                f"the configured credential works but lacks {_tier_phrase(lacked)}, "
                "which is fixed at mint, so it is being replaced"))
        elif unowned:
            lines.append(_line(
                "config", UNKNOWN, "credential",
                "the configured credential has no owner (it was minted before sessions), "
                "so a session-owned one is being minted; reload any drain still on the "
                "old key"))
        else:
            # A key that cannot do the job is replaced, never patched: `tool_tiers` are fixed at
            # mint and there is no route that changes them. The observations refusal, when that
            # is why, is printed in the route's own words (GRPH-1300) rather than only "no
            # longer works" — that shorter line is what read as a pass.
            refused = [c for c in checks if c["name"] == "supervisor" and c["status"] != PASS]
            because = f" {refused[-1]['detail']}" if refused else ""
            lines.append(_line("config", UNKNOWN, "credential",
                               "the configured credential no longer works (revoked, cannot "
                               "delegate, or not scoped to this project), so a project-scoped "
                               "one is being minted; if the old one still works, remove it in "
                               f"Settings → API keys.{because}"))
    if not key:
        try:
            minted = mint(client, project, tiers=wanted)
        except Refused as exc:
            lines.append(_line("ledger", FAIL, "mint", str(exc)))
            return lines, 1, {}
        key = minted.get("plaintext") or ""
        minted_id = minted.get("id")
        if not key:
            lines.append(_line("ledger", FAIL, "mint", "the server returned no key"))
            return lines, 1, {}

    # So `gban fleet` can find this key without an env var and without scraping a harness
    # dest. Stored even on reuse: a machine that ran setup before this file existed still
    # gets one the next time setup runs. Never a refresh token — save_supervisor_key
    # refuses anything that is not `gb_sk_…`.
    config.save_supervisor_key(
        project, key, remotes=git_remotes(repo),
        names=[slug(repo.resolve().name)], repo=str(repo.resolve()))

    for dest in dests:
        workspace = None
        if dest.harness == "grok":
            workspace = grok_workspace(repo, grok or grok_home())
            if tracked_by_git(workspace):
                lines.append(_line("config", FAIL, "target",
                                   f"git tracks {workspace} — worktrees there would be "
                                   "committed. Re-run with --scope user"))
                continue
            ok, why = workspace_writable(workspace)
            if not ok:
                lines.append(_line("config", FAIL, dest.harness,
                                   f"workspace {workspace} is not writable ({why}). "
                                   "spawn would fail as git worktree add; pass --workspace "
                                   "at a path this harness can write (Grok's sandbox allows "
                                   "~/.grok/ and the repository, not a sibling)"))
                continue
            profile = grok_sandbox_profile(grok or grok_home())
            if profile:
                user_home = Path.home()
                lines.append(_line("config", UNKNOWN, "sandbox",
                                   f"Grok's [sandbox] profile = {profile!r} is inherited by "
                                   "gbfleet and every child it spawns: a claude child reads "
                                   "'Not logged in' (the Keychain is unreachable from inside), "
                                   "qwen-code and cursor-agent die writing ~/.qwen and "
                                   "~/.cursor unless a custom profile grants them (extends = "
                                   f'"workspace", read_write = ["{user_home / ".qwen"}", '
                                   f'"{user_home / ".cursor"}"]), and a grok child runs --sandbox '
                                   "off inside this one. `gbfleet doctor --adapter <vendor>` "
                                   "gives the verdict per vendor (GRPH-838)"))
        if dest.scope == "project" and gitignore.usable(repo) and not _ignored_in(repo, dest.path):
            # THE CALL, not only ensure(). Writing the key and hoping gitignore
            # caught up is the warning this replaced.
            lines.append(_line("config", FAIL, "secret",
                               f"{dest.path} would not be gitignored; not writing a key "
                               "there. Re-run with --scope user, which writes outside "
                               "the repository"))
            continue
        directory = dest.dialect == "toml" and dest.scope == "user"
        servers = (directory_entries(url) if directory
                   else entries(url, project, key, repo, workspace=workspace))
        replaced = None
        if directory:
            # An entry still carrying --repo/--project is rewritten to the directory form and
            # the old one recorded. The directory form itself is never a replacement.
            old = existing_target(dest, repo)
            if old is not None:
                try:
                    replaced = (old, backup(dest.path))
                except OSError as exc:
                    lines.append(_line("config", FAIL, dest.harness,
                                       f"not replacing the entry in {dest.path}: the backup "
                                       f"failed ({exc})"))
                    continue
        elif dest.scope == "user":
            # GRPH-1661. A user file's entry is shared state: Grok's `mcp_servers` serves every
            # repository. Replacing one that points somewhere else is saved first and named.
            old = existing_target(dest, repo)
            if old is not None and not _same_target(old, repo, project):
                try:
                    replaced = (old, backup(dest.path))
                except OSError as exc:
                    lines.append(_line("config", FAIL, dest.harness,
                                       f"not replacing the entry in {dest.path}: the backup "
                                       f"failed ({exc})"))
                    continue
        try:
            adopt.touch(dest.path)  # a repo file (project scope); a no-op for a home config
            if dest.scope == "user":
                for name in servers:
                    k, old, existed = entry_value(dest, repo, name)
                    adopt.note_entry(dest.path, k, str(repo.resolve()), old, existed)
            write_dest(dest, repo, servers)
        except OSError as exc:
            lines.append(_line("config", FAIL, dest.harness,
                               f"could not write {dest.path}: {exc}"))
            continue
        if replaced is not None:
            (was_repo, was_project), saved = replaced
            lines.append(_line("config", UNKNOWN, "replaced",
                               f"{dest.path} pointed {FLEET_SERVER} at repo {was_repo or '?'} "
                               f"project {was_project or '?'}; it now "
                               + (f"resolves the repository and project from the directory the "
                                  f"harness starts in" if dest.dialect == "toml" and dest.scope == "user"
                                  else f"points at repo {repo} project {project}")
                               + f". The old "
                               f"{'entry is recorded in' if adopt.active() else 'file is saved as'}"
                               f" {saved}"))
        extra = f" workspace {workspace}" if workspace else ""
        lines.append(_line("config", PASS, "written",
                           f"{LEDGER_SERVER} and {FLEET_SERVER} in {dest.path} "
                           f"({dest.harness} {dest.scope}){extra}"))
    if reused:
        paths = ", ".join(str(d.path) for d in dests)
        lines.append(_line("config", PASS, "credential",
                           f"already configured in {paths} and it works"))
    adopt.note_credential(minted_id, reused)
    lines += verify(url, key, project)
    lines += effective_lines(url, project, repo, home or claude_home())
    lines += skill(repo)
    if supervise:
        lines += supervisor(install)
    lines += env_key_lines(key)
    lines += stale_drain_lines(key, project)
    if permissions:
        lines += grant_fleet(repo)
    worst = max((doctor_mod.SEVERITY[l["status"]] for l in lines), default=0)
    extra = {"reused": True} if reused else {"minted": minted_id}
    return lines, (1 if worst == doctor_mod.SEVERITY[FAIL] else 0), extra


def env_key_lines(stored: str) -> list[dict]:
    """D7: a set `$GBFLEET_API_KEY` whose fingerprint differs from the stored key is UNKNOWN.

    Names both fingerprints, never a key. An empty value is unset, as `gban fleet` reads it.
    """
    env = os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV, "").strip()
    if not env or env == stored:
        return []
    return [_line("config", UNKNOWN, "env key",
                  f"${doctor_mod.SUPERVISOR_KEY_ENV} is {fingerprint(env)} but the stored key "
                  f"is {fingerprint(stored)}; `gban fleet` does not override a key you set")]


#: The record gbfleet writes into a unit that borrows another service's env file (GRPH-2293):
#: a comment in systemd / schtasks units, an environment variable in a launchd plist. It names
#: a SERVICE, never a key. Mirrored here because the CLI does not import gbfleet.
_CREDENTIAL_COMMENT = "gbfleet-credential:"
_CREDENTIAL_ENV = "GBFLEET_SERVICE_CREDENTIAL"


def _installed_drains() -> dict[str, Path]:
    """Drains installed here and their unit files, from what gbfleet writes (no gbfleet import)."""
    home = Path.home()
    found: dict[str, Path] = {}
    patterns = [
        (home / "Library" / "LaunchAgents", "dev.graphban.fleet.", ".plist"),
        (home / ".config" / "systemd" / "user", "gbfleet-", ".service"),
        (home / ".config" / "gbfleet" / "tasks", "gbfleet-", ".xml"),
    ]
    for directory, prefix, suffix in patterns:
        if not directory.is_dir():
            continue
        for path in directory.glob(f"{prefix}*{suffix}"):
            name = path.name[len(prefix):-len(suffix)]
            if name:
                found.setdefault(name, path)
    return dict(sorted(found.items()))


def _borrowed_credential(unit: Path) -> str:
    """The service whose env file this unit loads (`--credential`), or "" when it owns its own.

    Read from the unit on disk, as gbfleet's `borrowed_credential` does.
    """
    try:
        raw = unit.read_bytes()
        if unit.suffix == ".plist":
            job = plistlib.loads(raw)
            return str((job.get("EnvironmentVariables") or {}).get(_CREDENTIAL_ENV, "")).strip()
        text = raw.decode("utf-16", "replace") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") \
            else raw.decode("utf-8", "replace")
        for line in text.splitlines():
            if _CREDENTIAL_COMMENT in line:
                words = line.split(_CREDENTIAL_COMMENT, 1)[1].split("-->")[0].split()
                return words[0] if words else ""
    except (OSError, ValueError):
        return ""
    return ""


def _env_file_key(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    for raw in text.splitlines():
        name, sep, value = raw.partition("=")
        if sep and name.strip() == doctor_mod.SUPERVISOR_KEY_ENV:
            return value.strip().strip("'\"")
    return ""


def _drain_project(name: str, unit: Path) -> str:
    """The `--project` an installed drain's `until` runs with, read back from its unit; "" if none.

    Mirrors gbfleet's `until_args_of` (no gbfleet import): the launchd plist's `sh -c` line
    after `exec `, the systemd `ExecStart=`, or the schtasks cmd runner beside the env file.
    """
    try:
        argv: list[str] = []
        if unit.suffix == ".plist":
            program = plistlib.loads(unit.read_bytes()).get("ProgramArguments") or []
            line = str(program[-1]) if program else ""
            if "exec " in line:
                argv = shlex.split(line.split("exec ", 1)[1])
        elif unit.suffix == ".xml":
            runner = Path.home() / ".config" / "gbfleet" / f"{name}.cmd"
            for line in runner.read_text(encoding="utf-8", errors="replace").splitlines():
                if " until " in line and not line.lstrip().lower().startswith("rem"):
                    argv = [part.strip('"') for part in shlex.split(line, posix=False)]
        else:
            # Lenient, as `_borrowed_credential`: a unit's comment (the borrowed-credential
            # note carries an em dash) must not hide the ExecStart line on a non-UTF-8 write.
            for line in unit.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("ExecStart="):
                    argv = shlex.split(line[len("ExecStart="):])
    except (OSError, ValueError, IndexError, plistlib.InvalidFileException):
        return ""
    for i, arg in enumerate(argv):
        if arg == "--project" and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith("--project="):
            return arg.split("=", 1)[1]
    return ""


def stale_drain_lines(stored: str, project: str) -> list[dict]:
    """D6: one UNKNOWN `stale drain` line per installed drain whose key differs, else one PASS.

    Only drains whose `until` names `project` (GRPH-2316): a drain for another project runs on
    that project's key, so it always differs from this one, and its suggested reload would
    rewrite its key file with this project's key. A drain naming no `--project` cannot be
    placed and is left out rather than guessed at.

    The key compared is the one in the env file the unit actually loads: a unit installed with
    `--credential X` loads `X.env` and has no file of its own, and its reload is X's (a reload
    of the borrower writes no key). A missing or unreadable env file is stale too: a reload
    rewrites the file.
    """
    config_dir = Path.home() / ".config" / "gbfleet"
    out: list[dict] = []
    for name, unit in _installed_drains().items():
        if not project or _drain_project(name, unit) != project:
            continue
        lender = _borrowed_credential(unit)
        if lender and (any(c in lender for c in "/\\") or lender.startswith(".")):
            lender = ""  # not a service name gbfleet would have written; read the unit's own
        owner = lender or name
        have = _env_file_key(config_dir / f"{owner}.env")
        if have and have == stored:
            continue
        via = f" (borrows {lender}.env)" if lender else ""
        out.append(_line("local", UNKNOWN, "stale drain",
                         f"{name}{via} runs on {fingerprint(have) if have else '(no key file)'}, "
                         f"stored key is {fingerprint(stored)}; running drains keep their key "
                         f"until reloaded: `gban fleet service install --name {owner}`"))
    if not out:
        out.append(_line("local", PASS, "stale drain", f"no installed drain for {project} is on an old key"))
    return out


#: A failed adoption is retried on a later run, but not on every keystroke: once an hour per
#: key, the cadence the playbook poll already rides (GRPH-2722).
ADOPTION_RETRY_S = 3600


def _other_copies(project: str, key: str) -> list[str]:
    """Where else on this machine `key` is written: harness configs in the repositories setup
    recorded for `project`, and installed drains' env files. Swapping only `supervisor.json`
    would leave those on a superseded key that lapses once unused, so adoption leaves such a
    key to `gban setup`. Copies on OTHER machines are not visible from here: the box covers
    those by keeping the old key valid while anything still calls with it (GRPH-2812)."""
    found: list[str] = []
    row = config.supervisor_projects().get(project) or {}
    for repo in row.get("repos") or []:
        path = Path(str(repo))
        if path.is_dir():
            try:
                if key in doctor_mod._harness_supervisor_keys(path):
                    found.append(f"a harness config for {path}")
            except Exception:  # noqa: BLE001 — an unreadable config is a copy we cannot rule out
                found.append(f"a harness config for {path} (unreadable)")
    config_dir = Path.home() / ".config" / "gbfleet"
    for name in _installed_drains():
        if _env_file_key(config_dir / f"{name}.env") == key:
            found.append(f"drain {name}")
    return found


def adopt_stored_keys(url: str, *, now: float | None = None) -> list[str]:
    """Swap each key `supervisor.json` holds that was minted before owners for one owned by
    this machine's session (GRPH-2722 owner decision 2026-12-21). Returns lines to print.

    Order: refuse a key that is also written elsewhere (before any mint), mint the
    successor, make its first call (after which the box revokes the old key once nothing has
    used it for the idle window, GRPH-2812), and only then write it into `supervisor.json`. A failure keeps the old key, is recorded on the box
    ("adoption failing" on the keys page), and is tried again on a later run — never a
    retry loop, never a refusal of the command the person typed. No session here means
    nothing is tried: the next run after `gban login` does it."""
    from gban.client import NoSession, authenticated

    now = time.time() if now is None else now
    pending = {p: k for p, k in config.stored_supervisor_keys().items()
               if not config.key_settled(k)
               and now - config.adoption_tried_at(k) >= ADOPTION_RETRY_S}
    if not pending or not config.session().get("refresh_token"):
        return []
    try:
        session = authenticated(url)
    except (NoSession, Unreachable, Refused):
        return []
    out: list[str] = []
    listed: list[dict] | None = None
    listed_read = False
    for project, key in pending.items():
        copies = _other_copies(project, key)
        if copies:
            # Copies first, as gbfleet does: minting here left an unused successor
            # to idle out on every refused run (GRPH-2722).
            if not listed_read:
                listed = _list_api_keys(session)
                listed_read = True
            ownership = _key_ownership(listed, key)
            if ownership in ("owned", "dead"):
                config.settle_key(key)
                continue
            error = (f"this key is also written into {', '.join(copies)}; run `gban setup` "
                     "there to replace it, then reload the drains")
            config.note_adoption_tried(key, now)
            try:
                session.call("POST", "/api/api-keys/adopt/failed",
                             {"key": key, "error": error}, timeout=15)
            except (Refused, Unreachable):
                pass  # the command carries on regardless; a later run tries again
            out.append(f"key adoption failed for {project}: {error}")
            continue
        # Before the mint: the old key outlives the swap (GRPH-2812), so a machine that cannot
        # write this file would otherwise mint another successor on every command.
        config.note_adoption_tried(key, now)
        try:
            reply = session.call("POST", "/api/api-keys/adopt", {"key": key}, timeout=15)
        except Unreachable:
            return out
        except Refused as exc:
            if exc.status in (404, 410):
                config.settle_key(key)  # dead on the box: nothing to adopt
            else:
                out.append(f"key adoption failed for {project}: {exc.detail}")
            continue
        if reply.get("state") != "minted" or not reply.get("plaintext"):
            config.settle_key(key)
            continue
        new = str(reply["plaintext"])
        error = ""
        try:
            Client(url, api_key=new).call("POST", "/api/api-keys/adopt/confirm", timeout=15)
        except (Refused, Unreachable) as exc:
            error = f"the new key's first call failed: {exc}"
        if error:
            try:
                session.call("POST", "/api/api-keys/adopt/failed",
                             {"key": key, "error": error}, timeout=15)
            except (Refused, Unreachable):
                pass  # the command carries on regardless; a later run tries again
            out.append(f"key adoption failed for {project}: {error}")
            continue
        try:
            swapped = config.replace_supervisor_key(project, key, new)
        except OSError as exc:
            out.append(f"key adoption for {project}: the new key could not be written ({exc}); "
                       "the old key stays in use, and a later run tries again")
            continue
        if swapped:
            out.append(f"adopted the {project} key (minted before owners) for this machine's "
                       "session; supervisor.json now holds the new key")
        else:
            out.append(f"key adoption for {project}: supervisor.json changed meanwhile and was "
                       "left as it is; run `gban setup` if its key no longer works")
    return out


FLEET_GRANT = "Bash(gban fleet:*)"
SETTINGS_REL = ".claude/settings.local.json"


def _denies_fleet(entry) -> bool:
    """Does this `permissions.deny` string match `gban fleet`? Only the Bash(...) shape."""
    if not isinstance(entry, str) or not (entry.startswith("Bash(") and entry.endswith(")")):
        return False
    inner = entry[5:-1]
    if inner.endswith(":*"):
        inner = inner[:-2] + " *"
    return fnmatch.fnmatchcase("gban fleet", inner) or fnmatch.fnmatchcase("gban fleet x", inner)


def grant_fleet(repo: Path) -> list[dict]:
    """Allow Claude Code to run `gban fleet` here (PRD D3, D8, D9, D11).

    Merges one string into `permissions.allow` of the repo's `.claude/settings.local.json`.
    Every refusal is a FAIL with no write; a matching deny entry is UNKNOWN.
    """
    path = repo / SETTINGS_REL
    name = "permission"
    try:
        root = repo.resolve()
        resolved = path.resolve()
        resolved.relative_to(root)
    except ValueError:
        return [_line("config", FAIL, name, f"{path} resolves outside the repository "
                      f"({resolved}); not writing it")]
    except OSError as exc:
        return [_line("config", FAIL, name, f"cannot resolve {path}: {exc}")]
    usable = gitignore.usable(repo)
    if usable and gitignore.tracked(repo, SETTINGS_REL):
        return [_line("config", FAIL, name,
                      f"git tracks {SETTINGS_REL}; not writing the grant there. Untrack it "
                      f"with `git rm --cached {SETTINGS_REL}` and re-run")]
    data: dict = {}
    existed = path.is_file()
    if existed:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return [_line("config", FAIL, name, f"{path} is not valid JSON ({exc}); not writing")]
        if not isinstance(data, dict):
            return [_line("config", FAIL, name, f"{path} is not a JSON object; not writing")]
    perms = data.get("permissions")
    if perms is not None and not isinstance(perms, dict):
        return [_line("config", FAIL, name, f"`permissions` in {path} is not an object; "
                      "not writing")]
    allow = (perms or {}).get("allow")
    if allow is not None and not isinstance(allow, list):
        return [_line("config", FAIL, name, f"`permissions.allow` in {path} is not a list; "
                      "not writing")]
    deny = (perms or {}).get("deny")
    denied = [d for d in deny if _denies_fleet(d)] if isinstance(deny, list) else []
    if allow is not None and FLEET_GRANT in allow:
        changed = False
    else:
        changed = True
        perms = {} if perms is None else perms
        data["permissions"] = perms
        perms["allow"] = [*(allow or []), FLEET_GRANT]
    try:
        if changed:
            if existed:
                backup(path)
            adopt.touch(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        return [_line("config", FAIL, name, f"could not write {path}: {exc}")]
    out: list[dict] = []
    if usable and not gitignore.ignored(repo, SETTINGS_REL):
        try:
            gi = repo / ".gitignore"
            adopt.touch(gi)
            old = gi.read_text(encoding="utf-8") if gi.exists() else ""
            adopt.note_gitignore([SETTINGS_REL])
            gi.write_text((old.rstrip("\n") + "\n" if old else "") + SETTINGS_REL + "\n",
                          encoding="utf-8")
        except OSError as exc:
            return [_line("config", FAIL, name, f"wrote {path} but could not gitignore it: {exc}")]
        if not gitignore.ignored(repo, SETTINGS_REL):
            return [_line("config", FAIL, name, f"wrote {path} but git would still not ignore it")]
    if denied:
        out.append(_line("config", UNKNOWN, name,
                         f"{path} denies {denied[0]!r}; Claude Code will keep blocking "
                         "`gban fleet` until you remove that entry"))
    else:
        verb = "granted" if changed else "already granted"
        out.append(_line("config", PASS, name,
                         f"{FLEET_GRANT} {verb} in {path}; restart the Claude Code session "
                         "to pick it up"))
    return out


def supervisor(install: bool) -> list[dict]:
    """The local half, installed rather than offered.

    Absent is not broken — a laptop that only ever delegates to a hosted harness needs no
    supervisor — so a failure to install is UNKNOWN, never FAIL. What it must never be is
    silent: the reason is carried, because "no supervisor" and "uv is missing" and "installed
    but not on PATH" are three different next actions.
    """
    found = doctor_mod.find_supervisor()
    if found:
        return [_line("local", PASS, "supervisor", found)]
    if not install:
        return [_line("local", UNKNOWN, "supervisor",
                      f"not installed, and --no-install was given — "
                      f"`{doctor_mod.INSTALL_SUPERVISOR}` when you want one")]
    ok, why = doctor_mod.install_supervisor()
    if ok:
        return [_line("local", PASS, "supervisor",
                      f"{doctor_mod.find_supervisor()} (installed just now)")]
    return [_line("local", UNKNOWN, "supervisor",
                  f"{why}. Delegation records fine without it; the supervisor is what runs "
                  "the child on this machine")]


# ---- the harness bridge (GRPH-2125) ------------------------------------------------------------
#
# Part of setup, not a command somebody must remember: when the server is on this computer and
# a harness CLI is here, setup installs the bridge service, waits for it to answer its health
# call, and asks it which harness can answer. The machine report the caller sends next carries
# the bridge token (GRPH-2084), so the server's `/machines/harnesses` offers the harness before
# anybody opens the wizard. A missing CLI, or one not signed in, is a line in the summary with
# the command that fixes it — never a failed setup. Only the server's own host may use the
# bridge (P106 D1), so a server elsewhere gets nothing installed here.

_LOCAL_NAMES = frozenset({"localhost", "host.docker.internal"})


def _local_addresses() -> set[str]:
    found = set(harness_mod.external_addresses())
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            found.add(info[4][0])
    except OSError:
        pass
    return found


def server_is_local(url: str, resolve=socket.getaddrinfo, local=_local_addresses) -> bool:
    """Whether `url` names a server on this computer: loopback, `localhost`, this machine's
    own name, or a name that resolves only to one of this machine's addresses."""
    host = (urllib.parse.urlsplit(url or "").hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in _LOCAL_NAMES or host.endswith(".localhost"):
        return True
    try:
        if ipaddress.ip_address(host).is_loopback:
            return True
    except ValueError:
        pass
    if host == socket.gethostname().lower().rstrip("."):
        return True
    try:
        addrs = {info[4][0] for info in resolve(host, None)}
    except (OSError, UnicodeError):
        return False
    if not addrs:
        return False
    mine = local()
    for addr in addrs:
        try:
            if ipaddress.ip_address(addr).is_loopback:
                continue
        except ValueError:
            return False
        if addr not in mine:
            return False
    return True


def _bridge_installed() -> bool:
    try:
        return harness_mod.installed()
    except Exception:  # an unreadable service manager is "not known to be ours", not a crash
        return False


def harness_step(url: str, install: bool = True, *, local: bool | None = None,
                 which=None, installer=None, healthy=None, prober=None) -> list[dict]:
    """Install, start and check the harness bridge when the server is on this computer.

    Returns summary lines. Nothing here is a FAIL except a bridge port held by something else
    or a bridge holding another token: no harness, a harness not signed in, and a service
    manager that refused the unit leave setup succeeding and say what to do next."""
    if not (server_is_local(url) if local is None else local):
        return []
    found = [name for name, binary, offered in machine_mod.HARNESSES if offered and (which or shutil.which)(binary)]
    if not found:
        return [_line("local", UNKNOWN, "harness", f"{harness_mod.NO_HARNESS} — {harness_mod.ADD_LATER}")]
    names = ", ".join(found)
    if not install:
        return [_line("local", UNKNOWN, "harness bridge",
                      f"found {names}; not installing the bridge because --no-install was given "
                      "— `gban harness install` when you want the server to offer it")]
    was_installed = adopt.active() is not None and _bridge_installed()
    try:
        unit, warnings = (installer or harness_mod.install)()
    except harness_mod.Refused as exc:
        return [_line("local", UNKNOWN, "harness bridge",
                      f"found {names} but could not install the bridge service: {exc} — "
                      "`gban harness serve` runs it by hand")]
    if not was_installed:
        # A bridge that was here before the adopt is not the adopt's to remove on undo.
        adopt.note_service("harness bridge", unit)
    lines = [_line("local", UNKNOWN, "harness bridge", w) for w in warnings]
    port, token = harness_mod.stored_port(), harness_mod.stored_token()
    state = (healthy or harness_mod.wait_healthy)(port, token)
    if state == harness_mod.TAKEN:
        return lines + [_line("local", FAIL, "harness bridge",
                              f"port {port} is taken by something else: "
                              f"{harness_mod.port_holder(port)} — not the bridge")]
    if state == harness_mod.BAD_TOKEN:
        return lines + [_line("local", FAIL, "harness bridge",
                              f"a bridge on port {port} refused this machine's stored token — "
                              "`gban harness uninstall`, stop the other bridge, then setup again")]
    if state != harness_mod.RUNNING:
        return lines + [_line("local", UNKNOWN, "harness bridge",
                              f"installed {unit} but nothing answers on port {port} yet — see "
                              f"{harness_mod.log_paths()[1]}")]
    lines.append(_line("local", PASS, "harness bridge",
                       f"installed {unit}; running on port {port}, token accepted"))
    probe = prober or machine_mod.probe
    for name in found:
        got = probe(name)
        if got["state"] == "available":
            lines.append(_line("local", PASS, f"harness {name}",
                               "signed in; the server offers it once this machine reports"))
        elif got["state"] == "not_signed_in":
            lines.append(_line("local", UNKNOWN, f"harness {name}",
                               f"installed but not signed in — {harness_mod.SIGN_IN[name]}, "
                               "then `gban doctor` to report it"))
        else:
            lines.append(_line("local", UNKNOWN, f"harness {name}",
                               f"the bridge could not ask it: {got.get('detail') or got['state']}"))
    return lines


# ---- the code map service, and what adopt will install (GRPH-2416) ------------------------------

CODEMAP_SERVICE = "code map service"


def codemap_step(url: str, project: str, repo: Path, install: bool = True, *,
                 kind: str | None = None, installer=None, present=None) -> list[dict]:
    """Install the code map service for this repo, as `gban code map service install` does.

    Like the supervisor and the bridge, a box that cannot take it (no launchd or systemd, no
    key) is UNKNOWN with the reason, never a failed adopt. The unit is recorded in the adopt's
    manifest BEFORE it is written, so a crash mid-install is still undone; one that was here
    before the adopt is not recorded, and so not the adopt's to remove."""
    from gban import codemap_service as svc
    if not install:
        return [_line("local", UNKNOWN, CODEMAP_SERVICE,
                      "not installed, and --no-install was given — "
                      "`gban code map service install` when you want one")]
    try:
        kind = kind or svc.host_kind()
        top = svc.repo_toplevel(repo)
        sid = svc.service_id(top)
        if (present or svc.installed)(sid, kind):
            return [_line("local", PASS, CODEMAP_SERVICE, "already installed for this repo")]
        plan = svc.make_plan(repo, url=url, project=project, kind=kind)
        key = doctor_mod.resolve_supervisor_key(project, repo)
        adopt.note_service(CODEMAP_SERVICE, plan.units[0])
        warnings = (installer or svc.install)(plan, key)
    except svc.Refused as exc:
        return [_line("local", UNKNOWN, CODEMAP_SERVICE,
                      f"not installed: {exc} — `gban code map service install` when it can be")]
    lines = [_line("local", UNKNOWN, CODEMAP_SERVICE, w) for w in warnings]
    lines.append(_line("local", PASS, CODEMAP_SERVICE,
                       f"installed {plan.units[0]} (hourly at :{plan.hourly:02d}, nightly at "
                       f"{plan.nightly[0]:02d}:{plan.nightly[1]:02d})"))
    return lines


def services_plan(url: str, repo: Path, install: bool = True, *, local: bool | None = None,
                  which=None, kind: str | None = None) -> list[dict]:
    """What `gban adopt --apply` would do to each service, read without changing anything:
    `[{name, action, detail}]`, `action` one of install | present | skipped | not here |
    cannot. `present` is left by an undo, as is the supervisor tool once installed."""
    from gban import codemap_service as svc
    out = []
    found = doctor_mod.find_supervisor()
    out.append({"name": "supervisor", "action": "present" if found else
                ("install" if install else "skipped"),
                "detail": found or (f"`{doctor_mod.INSTALL_SUPERVISOR}`; an undo leaves the "
                                    "tool (`uv tool uninstall graphban-fleet` removes it)")})
    if not (server_is_local(url) if local is None else local):
        out.append({"name": "harness bridge", "action": "not here",
                    "detail": "the server is not on this computer"})
    else:
        harnesses = [n for n, binary, offered in machine_mod.HARNESSES
                     if offered and (which or shutil.which)(binary)]
        if not harnesses:
            out.append({"name": "harness bridge", "action": "not here",
                        "detail": harness_mod.NO_HARNESS})
        else:
            out.append({"name": "harness bridge",
                        "action": "skipped" if not install else
                        ("present" if _bridge_installed() else "install"),
                        "detail": f"for {', '.join(harnesses)}"})
    if not install:
        out.append({"name": CODEMAP_SERVICE, "action": "skipped", "detail": "--no-install"})
    else:
        try:
            k = kind or svc.host_kind()
            sid = svc.service_id(svc.repo_toplevel(repo))
            unit = svc.unit_paths(sid, k)[0]
            out.append({"name": CODEMAP_SERVICE,
                        "action": "present" if svc.installed(sid, k) else "install",
                        "detail": str(unit)})
        except svc.Refused as exc:
            out.append({"name": CODEMAP_SERVICE, "action": "cannot", "detail": str(exc)})
    return out


# ---- the skills -------------------------------------------------------------------------------
#
# Shipped as package data and copied, never templated. The path and shape are the product's own:
# `backend/app/services/artifacts.py` maps the `skill` tier to `.claude/skills/{slug}/SKILL.md`,
# `file_additive`, frontmatter with `name` and `description` followed by numbered steps. A skill
# written here in a different shape would be one the inventory scan reports and the learning loop
# cannot reason about. That copy is what Claude, Grok, Cursor, and gbagent read.
#
# Qwen 0.23, agy, and dsh do not read `.claude/skills`. They read `<repo>/.agents/skills`
# (Qwen also reads `.qwen/skills`; one of the two is enough). The same bytes go there.
# gbagent walks both trees and keeps one copy per `name`.
#
# Every directory under `skills/` that holds a SKILL.md is installed. Naming only
# `graphban-delegation` here is how a second skill (`watch-wave`) would exist in the
# wheel and never reach a checkout.

SKILL_SLUG = "graphban-delegation"
#: Inventory path first. The second is the directory the other harnesses share.
SKILL_DEST_DIRS = (".claude/skills", ".agents/skills")


def skills_root() -> Path:
    return Path(__file__).resolve().parent / "skills"


def skill_source(slug: str = SKILL_SLUG) -> Path:
    return skills_root() / slug / "SKILL.md"


def shipped_slugs() -> list[str]:
    """Directories that actually carry a SKILL.md. An empty folder is not a skill."""
    root = skills_root()
    if not root.is_dir():
        return []
    return sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and (p / "SKILL.md").is_file()
    )


def skill_dests(repo: Path, slug: str) -> list[Path]:
    return [repo / rel / slug / "SKILL.md" for rel in SKILL_DEST_DIRS]


def install_skill(repo: Path, slug: str = SKILL_SLUG) -> list[tuple[str, Path]]:
    """One `(status, path)` per harness directory. Never overwrites: a person may have edited
    theirs, and a setup command that silently replaced it would take that edit away without
    saying so. A dest that differs does not block the other directories."""
    body = skill_source(slug).read_text(encoding="utf-8")
    out = []
    from . import playbooks
    owned = playbooks._read(repo).get("files") or {}
    for dest in skill_dests(repo, slug):
        if dest.exists():
            if dest.read_text(encoding="utf-8") == body:
                status = "same"
            elif dest.is_file() and owned.get(dest.relative_to(repo).as_posix()) == \
                    playbooks._sha(dest.read_bytes()):
                # The server pack wrote this exact body (the receipt says so): it is newer
                # than the wheel's copy, not a local edit, and the pack keeps it fresh.
                status = "same"
            else:
                status = "differs"
            out.append((status, dest))
            continue
        adopt.touch(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
        out.append(("written", dest))
    # Receipt the files we planted, so the pack refreshes them instead of freezing them as edits.
    planted = {d.relative_to(repo).as_posix(): d.read_bytes() for st, d in out if st == "written"}
    if planted:
        from . import playbooks
        playbooks.record(repo, planted)
    return out


def skill(repo: Path) -> list[dict]:
    """Teach the agent the procedure, in every directory a fleet harness reads."""
    slugs = shipped_slugs()
    if not slugs:
        return [_line("local", UNKNOWN, "skill",
                      f"{skills_root()} has no SKILL.md — nothing to install")]
    lines = []
    for slug in slugs:
        try:
            outcomes = install_skill(repo, slug)
        except OSError as exc:
            lines.append(_line("local", UNKNOWN, "skill",
                               f"could not write {slug}: {exc}"))
            continue
        current = []
        for status, dest in outcomes:
            if status == "differs":
                lines.append(_line("local", UNKNOWN, "skill",
                                   f"{dest} exists and differs from the one shipped here — left alone"))
            else:
                current.append(f"{dest}" + ("" if status == "written" else " (already current)"))
        if current:
            lines.append(_line("local", PASS, "skill", "; ".join(current)))
    return lines


# ---- finding the repositories a deployment's projects belong to (GRPH-794) ---------------------
#
# A project's `repo_url` is matched against each checkout's git remotes first (GRPH-2501); a
# checkout no project claims by remote falls back to a match on NAME, and says so — a guess
# presented as a lookup would be the worse failure, because it would be trusted.

def slug(text: str) -> str:
    """`Super Arc` and `super-arc` and `SUPER_ARC` are one name written three ways."""
    out = [c.lower() if c.isalnum() else "-" for c in (text or "")]
    return "-".join(part for part in "".join(out).split("-") if part)


def names(project: dict) -> set[str]:
    """Every spelling of a project that a directory could plausibly be named after.

    The TAG is deliberately not one of them. It is a two-to-four letter code — `SA`, `GRPH` —
    and matching on it would claim a directory called `sa` for a project called Super Arc on
    the strength of a coincidence. Ids and names are what people name directories after.
    """
    return {slug(str(project.get(k) or "")) for k in ("id", "name")} - {""}


def candidates(here: Path) -> list[Path]:
    """Where to look: this directory, what is in it, and its siblings.

    Both layouts people actually use. Someone inside one repository wants that repository;
    someone in the directory that HOLDS their repositories wants the ones beside it. Nothing
    deeper — a recursive walk of a home directory is slow, surprising, and would start matching
    vendored copies and worktrees.
    """
    seen, out = set(), []
    for path in [here, *sorted(here.iterdir()), *sorted(here.parent.iterdir())]:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not path.is_dir():
            continue
        seen.add(resolved)
        out.append(path)
    return out


def is_repo(path: Path) -> bool:
    """`.git` is a directory in a clone and a FILE in a worktree, and a fleet spends its life
    in worktrees — testing for a directory would skip exactly the working copies this tool
    exists to serve."""
    return (path / ".git").exists()


def project_repos(project: dict) -> list[str]:
    """Every repository a project row owns (GRPH-2689): its `repos` list, `repo_url` first.
    A server older than the list sends only `repo_url`, which is then the one entry."""
    listed = project.get("repos")
    out = [str(r) for r in (listed if isinstance(listed, list) else []) if r]
    first = str(project.get("repo_url") or "")
    if first and first not in out:
        out.insert(0, first)
    return out


def _remote_hit(project: dict, remotes: list[str]) -> str:
    """The first of the project's repositories that is one of `remotes`, or ""."""
    return next((r for r in project_repos(project) if r in remotes), "")


def match(projects: list[dict], here: Path) -> tuple[dict, list[dict]]:
    """`({project_id: repo}, notes)` — what to set up, and everything ambiguous or missing.

    The same order as `resolve_project` (GRPH-2501): a project whose `repo_url` is one of a
    checkout's git remotes is matched to that checkout first, because a directory can be renamed
    and a remote names the repository. Only a checkout no project claims by remote, and only a
    project no checkout carries by remote, fall back to the directory-name rule.

    AMBIGUITY IS REFUSED, never broken by a rule. Two directories answering to one project, or
    one directory that answers to two projects — by remote or by name — both mean the guess
    would be a coin toss, and a credential minted into the wrong repository is not a mistake
    anybody notices quickly.
    """
    repos = [p for p in candidates(here) if is_repo(p)]
    remotes = {r: git_remotes(r, for_matching=True) for r in repos}
    by_project, notes = {}, []
    claimed: dict[Path, list[str]] = {}
    by_remote: set[str] = set()      # projects decided by remote, matched or refused
    remote_claimed: set[Path] = set()  # checkouts some project claims by remote
    rows = [(str(p.get("id") or ""), p) for p in projects]
    rows = [(pid, p) for pid, p in rows if pid]
    for pid, project in rows:
        hits = [r for r in repos if _remote_hit(project, remotes[r])]
        if not hits:
            continue
        url = ", ".join(sorted({_remote_hit(project, remotes[h]) for h in hits}))
        by_remote.add(pid)
        remote_claimed.update(h.resolve() for h in hits)
        if len(hits) > 1:
            notes.append(_line("match", UNKNOWN, pid,
                               f"several checkouts carry its repositories ({url}), so none was chosen: "
                               + ", ".join(str(h) for h in hits)))
            continue
        by_project[pid] = hits[0]
        claimed.setdefault(hits[0].resolve(), []).append(pid)
    by_name = [r for r in repos if r.resolve() not in remote_claimed]
    for pid, project in rows:
        if pid in by_remote:
            continue
        hits = [r for r in by_name if slug(r.name) in names(project)]
        if not hits:
            notes.append(_line("match", UNKNOWN, pid,
                               "no checkout here carries its remote and no directory is named for it"))
            continue
        if len(hits) > 1:
            notes.append(_line("match", UNKNOWN, pid,
                               "several directories answer to that name, so none was chosen: "
                               + ", ".join(str(h) for h in hits)))
            continue
        by_project[pid] = hits[0]
        claimed.setdefault(hits[0].resolve(), []).append(pid)
    for repo, pids in claimed.items():
        if len(pids) > 1:
            notes.append(_line("match", UNKNOWN, str(repo),
                               "answers to several projects, so none was chosen: "
                               + ", ".join(sorted(pids))))
            for pid in pids:
                by_project.pop(pid, None)
    return by_project, notes


def normalize_remote(raw: str) -> str:
    """`host/owner/name`, lowercased, stripping one trailing `.git` from the remote. The same rule as
    backend/app/services/projects.py:normalize_repo_url (a separate distribution cannot import
    it); tests on both sides pin the same table. "" when it does not look like a remote."""
    value = (raw or "").strip()
    m = re.match(r"^(?:[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d*)?|(?:[^@/]*@)?([^/:]+):?)/?(.+)$",
                 value, re.IGNORECASE)
    if not m or any(ch.isspace() for ch in value):
        return ""
    path = m.group(3).strip("/")
    # One trailing ".git", any case. A case-sensitive check runs before lowercasing, so
    # ".GIT" would stay. Stripping again would turn a repository named "app.git" into "app".
    path = path[:-4] if path.lower().endswith(".git") else path
    return f"{m.group(1) or m.group(2)}/{path}".lower() if "/" in path else ""


def in_checkout(here: Path) -> bool:
    """Whether `here` is inside a git work tree. False when git is absent or fails."""
    try:
        got = subprocess.run(["git", "-C", str(here), "rev-parse", "--is-inside-work-tree"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return got.returncode == 0 and got.stdout.strip() == "true"


def git_remotes(here: Path, *, for_matching: bool = False) -> list[str]:
    """Normalized URLs of every remote of the checkout at `here`, `origin` first. [] when it is
    not a checkout or git is absent — which is "no signal", and falls through to the name match.

    Older projects stripped only lowercase .git before lowercasing the remote. For matching,
    include that old key too so a conflict reaches the existing multiple-project refusal.
    The canonical key comes first for adoption, and only canonical keys are stored."""
    try:
        names_out = subprocess.run(["git", "-C", str(here), "remote"], capture_output=True,
                                   text=True, timeout=10)
        if names_out.returncode != 0:
            return []
        out = []
        for name in sorted(names_out.stdout.split(), key=lambda n: n != "origin"):
            got = subprocess.run(["git", "-C", str(here), "remote", "get-url", name],
                                 capture_output=True, text=True, timeout=10)
            raw = got.stdout.strip().rstrip("/") if got.returncode == 0 else ""
            norm = normalize_remote(raw)
            if not norm:
                continue
            if norm not in out:
                out.append(norm)
            if for_matching and raw.lower().endswith(".git") and not raw.endswith(".git"):
                legacy = norm + ".git"
                if legacy not in out:
                    out.append(legacy)
        return out
    except (OSError, subprocess.SubprocessError):
        return []


class Unresolved(Exception):
    """The directory does not name a project on this deployment (GRPH-795)."""


class NoProject(Unresolved):
    """No project matches the directory at all — not by remote, not by name (GRPH-2435).

    Still an `Unresolved`, so `gban setup` and `gban swamp setup` refuse as before. `gban adopt`
    catches it and plans to create the project: `name` is the directory's, `repo_url` the
    checkout's first remote (normalized) or None. A remote or name that matches SEVERAL projects
    is a plain `Unresolved`, and stays refused everywhere."""

    def __init__(self, message: str, name: str, repo_url: str | None):
        super().__init__(message)
        self.name = name
        self.repo_url = repo_url


class NameTaken(Exception):
    """The name `gban adopt` would create is held by a project the caller cannot read
    (GRPH-2437). The fix is `--project`; no other name is tried."""


def project_id_for(name: str) -> str:
    """The id `POST /api/projects` gives a project of this name when that id is free — the rule
    in backend/app/services/projects.py:unique_slug before it adds a `-2`."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "project"


def _remote_for_write(key: str) -> str:
    """Project writes take remotes. A key ending in .git needs the transport suffix
    back so the server strips that suffix and keeps the repository's full name."""
    return key + ".git" if key.endswith(".git") else key


def create_project(client, name: str, repo_url: str | None = None) -> str:
    """Create the project `gban adopt` planned, and return its id (GRPH-2435).

    The adopt manifest records the project the moment the server makes it — before the
    `repo_url` patch — so a failure after that point still leaves a manifest that names it."""
    made = client.call("POST", "/api/projects", {"name": name})
    pid = str((made or {}).get("id") or "") if isinstance(made, dict) else ""
    if not pid:
        raise RuntimeError(f"the server created no project for {name!r}")
    adopt.note_project(pid, name, repo_url)
    if pid != project_id_for(name):
        # The server gives a taken id a `-2` rather than refusing it (unique_slug). The name is
        # held by a project the caller cannot read — they would have matched it otherwise — so
        # the suffixed one is deleted again and the adopt stops: it never picks another name
        # silently (GRPH-2437).
        kept = ""
        try:
            client.call("DELETE", f"/api/projects/{pid}")
            adopt.note_project_unmade()
        except (Unreachable, Refused) as exc:
            # Still recorded as created in the manifest, so `--undo` offers to delete it.
            why = exc.detail if isinstance(exc, Refused) else str(exc)
            kept = (f"; deleting {pid!r} again failed ({why}), so it is kept and "
                    "`gban adopt --undo` offers to archive it")
        raise NameTaken(
            f"the name {name!r} is taken by a project you cannot read (the server would have "
            f"named this one {pid!r}); no other name is tried — name the project to adopt "
            f"onto with --project{kept}")
    if repo_url:
        client.call("PATCH", f"/api/projects/{pid}", {"repo_url": _remote_for_write(repo_url)})
    return pid


def archived_match(client, here: Path) -> tuple[str, str] | None:
    """The archived project this directory belongs to, when no live one does (GRPH-2500).

    `gban adopt --undo --delete-project` archives a project rather than deleting it, so the
    same repo adopted again brings that project back — same id, same tag — instead of making a
    new one. Matched as `resolve_project` matches: by git remote, else by directory name, and
    only an exactly-one match counts. `(project_id, how)`, or None for no single match."""
    rows = client.call("GET", "/api/projects?include_archived=true")
    projects = [p for p in (rows if isinstance(rows, list) else [])
                if isinstance(p, dict) and p.get("archived_at")]
    if not projects:
        return None
    remotes = git_remotes(here, for_matching=True)
    by_remote = [p for p in projects if _remote_hit(p, remotes)]
    if len(by_remote) == 1:
        return (str(by_remote[0].get("id") or ""),
                f"archived; matched the git remote {_remote_hit(by_remote[0], remotes)!r}")
    if by_remote:
        return None
    hits = [p for p in projects if slug(here.name) in names(p)]
    if len(hits) == 1:
        return str(hits[0].get("id") or ""), f"archived; matched the directory name {here.name!r}"
    return None


def _project_row(client, project: str) -> dict:
    rows = client.call("GET", "/api/projects")
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get("id") or "") == project:
            return row
    raise RuntimeError(f"project {project!r} is not one you can read on this server")


def add_repo(client, project: str, repo_url: str) -> bool:
    """Append `repo_url` to `project`'s repositories (GRPH-2689); True when it was added,
    False when the project already listed it (idempotent — nothing written then). The
    project's key is not touched: keys stay one per project, so a second repository stores
    nothing new in `supervisor.json`."""
    repos = project_repos(_project_row(client, project))
    if repo_url in repos:
        return False
    adopt.note_repo_added(project, repo_url)
    client.call("PATCH", f"/api/projects/{project}",
                {"repos": [_remote_for_write(r) for r in repos + [repo_url]]})
    return True


def remove_repo(client, project: str, repo_url: str) -> bool:
    """Take `repo_url` out of `project`'s repositories again; False when it was not listed."""
    repos = project_repos(_project_row(client, project))
    if repo_url not in repos:
        return False
    client.call("PATCH", f"/api/projects/{project}",
                {"repos": [_remote_for_write(r) for r in repos if r != repo_url]})
    return True


def unarchive_project(client, project: str) -> str:
    """Bring back the archived project `gban adopt` matched (GRPH-2500); its id and tag are
    unchanged."""
    client.call("POST", f"/api/projects/{project}/unarchive")
    return project


class UnknownProject(Unresolved):
    """A value named by `--project` or `$GRAPHBAN_PROJECT` that is no readable project's id or
    tag (GRPH-3047). An `Unresolved` but never a `NoProject`: `gban adopt` must refuse it, not
    plan to create a project from the directory as if nothing had been named."""


def label(project: dict) -> str:
    """`unbound (UNBD)`: the id a command takes, and the tag a person sees on every item."""
    pid, tag = str(project.get("id") or ""), str(project.get("tag") or "")
    return f"{pid} ({tag})" if tag and tag != pid else pid


def label_of(rows, project: str) -> str:
    """`label` of the row whose id is `project`; `project` itself when no row has it."""
    for p in rows if isinstance(rows, list) else []:
        if isinstance(p, dict) and str(p.get("id") or "") == project:
            return label(p)
    return project


def find_named(rows, value: str) -> dict | None:
    """The project `value` names, by id or tag (GRPH-3047); None when it names none.

    An exact id wins over everything: a project whose id is another project's tag is still
    reached by its id. Then the tag, in any letter case — `UNBD`, `unbd`, `Unbd` are one tag.
    Directory matching does NOT come through here (see `names`): a tag is something a person
    types, not something a directory is named after.
    """
    value = (value or "").strip()
    projects = [p for p in (rows if isinstance(rows, list) else []) if isinstance(p, dict)]
    if not value:
        return None
    for p in projects:
        if str(p.get("id") or "") == value:
            return p
    folded = value.casefold()
    tagged = [p for p in projects if str(p.get("tag") or "").casefold() == folded]
    return tagged[0] if len(tagged) == 1 else None


def named_project(rows, value: str) -> dict:
    """`find_named`, refusing a value that names no readable project. The refusal names the
    value and lists what could have been meant, id and tag, so the next try is a copy."""
    found = find_named(rows, value)
    if found is not None:
        return found
    projects = [p for p in (rows if isinstance(rows, list) else []) if isinstance(p, dict)]
    known = ", ".join(sorted(label(p) for p in projects)) or "none"
    raise UnknownProject(
        f"no project you can read has the id or tag {value!r} (you can read: {known}). "
        "Pass --project with one of those ids or tags")


def resolve_project(client, here: Path, asked: str = "", stored: str = "") -> tuple[str, str]:
    """Which project this directory belongs to. `(project_id, how)`.

    **The directory decides, and a stored default does not.** `gban login` records a default so
    that reading verbs have one, and using it here would mean "I logged in once inside project
    A" silently mints a credential for A while you are standing in B's repository. A key in the
    wrong project is not a mistake anybody notices quickly, and the fix — pass `--project` —
    costs a person nothing next to the failure it prevents.

    So: an explicit `--project` or `$GRAPHBAN_PROJECT` wins, because naming one says the thing
    this function exists to work out — once it is found among the readable projects, by id or
    tag (`named_project`); one that is not raises `UnknownProject`. Otherwise the directory is matched against the projects
    the deployment says you can read, by name. Anything else is refused, including a stored
    default that happens to exist — which is named in the refusal so it does not look ignored.
    """
    return resolve_rows(client.call("GET", "/api/projects"), here, asked, stored)


def resolve_rows(rows, here: Path, asked: str = "", stored: str = "") -> tuple[str, str]:
    """`resolve_project` over project rows the caller already read."""
    if asked:
        # Checked, and turned into the id (GRPH-3047): a tag is accepted, and a value naming
        # no project is refused here rather than shown in a plan as if it existed.
        return str(named_project(rows, asked).get("id")), "named"
    return match_directory(rows, here, stored)


def match_directory(rows, here: Path, stored: str = "") -> tuple[str, str]:
    """The half of `resolve_project` that needs no session: `here` against project rows the
    caller already has. An agent key cannot read `/api/projects`, so `gban code map` with only
    a key gets its rows over MCP and is held to the same rule (GRPH-2892)."""
    projects = [p for p in (rows if isinstance(rows, list) else []) if isinstance(p, dict)]
    # The git remote is the stronger signal: a directory can be renamed, a remote names the repo.
    remotes = git_remotes(here, for_matching=True)
    # Any of a project's repositories (GRPH-2689): `web` and `api` checkouts both resolve to it.
    by_remote = [p for p in projects if _remote_hit(p, remotes)]
    if len(by_remote) == 1:
        return str(by_remote[0].get("id") or ""), f"matched the git remote {_remote_hit(by_remote[0], remotes)!r}"
    if len(by_remote) > 1:
        raise Unresolved(
            f"this checkout's remote matches several projects "
            f"({', '.join(sorted(str(p.get('id')) for p in by_remote))}), so none was chosen — name one with --project")
    hits = [p for p in projects if slug(here.name) in names(p)]
    if len(hits) == 1:
        return str(hits[0].get("id") or ""), f"matched the directory name {here.name!r}"
    if len(hits) > 1:
        raise Unresolved(
            f"{here.name!r} matches several projects ({', '.join(sorted(str(p.get('id')) for p in hits))}), "
            "so none was chosen — name one with --project")
    known = ", ".join(sorted(str(p.get("id") or "") for p in projects)) or "none"
    raise NoProject(
        f"unable to resolve a project: no project here is named {slug(here.name)!r} "
        f"(you can read: {known})"
        + (f". A default of {stored!r} is stored from `gban login`, and is deliberately NOT "
           f"used here — this directory is not its repository. Pass --project {stored} if you "
           "mean it" if stored else "")
        + (". Name one with --project" if not stored else "")
        # GRPH-3038: a refusal that offered only --project read as "gban cannot make one".
        + ". Or run `gban adopt` here to create a project for this checkout",
        here.name, remotes[0] if remotes else None)
