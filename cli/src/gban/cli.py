"""`gban` — the client for a human at a terminal (PRD-40).

The v1 verb list is short on purpose (D11). Every verb here is one HTTP call to one route
that already exists, named one-to-one, because a client that composes several calls into a
new act becomes a second place the rules live.
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path

from gban import output as output_mod
from gban import adopt as adopt_mod, clean as clean_mod, clean_worktrees, codemap, codemap_service, config, contribution as contribution_mod, doctor as doctor_mod, flow as flow_mod, gitignore as gitignore_mod, harness as harness_mod, machine as machine_mod, mcp as mcp_mod, playbooks, prd as prd_mod, rules as rules_mod, scan as scan_mod, server as server_mod, setup as setup_mod, stackmap, swamp as swamp_mod
from gban import output as out_mod
from gban.client import (EXIT_NO_SESSION, EXIT_NO_SUPERVISOR, EXIT_REFUSED, EXIT_UNREACHABLE,
                       Client, NoSession,
                       Refused, Unreachable, authenticated, login, pair_poll,
                       pair_start)

PROG = "gban"


#: The top-level options every verb takes after its name as well (GRPH-3046): flag, dest, help.
SHARED_OPTIONS = (
    ("--json", "as_json", "machine-readable output (same as before the command)"),
    ("--server", "server", "Graphban base URL (same as before the command)"),
    ("--project", "project", "project id or tag (same as before the command)"),
)
#: Verbs that hand their arguments to another program, or have their own `--server`: a shared
#: option there would take an argument meant for that program.
PASS_THROUGH = ("fleet", "mcp")


class _Parser(argparse.ArgumentParser):
    """`gban --project X adopt` and `gban adopt --project X` are the same command (GRPH-3046).

    argparse parses a verb into a fresh namespace and copies it over its parent's, so one dest
    shared by both would lose the value given before the verb. Each level therefore stores
    under its own dest, and `parse_args` (called on the top parser only) folds them together."""

    _shared_depth = 0

    def share_options(self, depth: int = 0) -> None:
        """Declare `SHARED_OPTIONS` on every verb below this parser, at every level."""
        self._shared_depth = max(self._shared_depth, depth)
        for action in self._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, verb in action.choices.items():
                if depth == 0 and name in PASS_THROUGH:
                    continue
                for flag, dest, text in SHARED_OPTIONS:
                    kind = ({"action": "store_true"} if dest == "as_json"
                            else {"metavar": dest.upper()})
                    verb.add_argument(flag, dest=f"_{dest}_{depth + 1}",
                                      default=argparse.SUPPRESS, help=text, **kind)
                verb.share_options(depth + 1)
                self._shared_depth = max(self._shared_depth, verb._shared_depth)

    def parse_args(self, args=None, namespace=None):
        parsed = super().parse_args(args, namespace)
        for flag, dest, _ in SHARED_OPTIONS:
            for depth in range(1, self._shared_depth + 1):
                key = f"_{dest}_{depth}"
                if not hasattr(parsed, key):
                    continue
                value, before = getattr(parsed, key), getattr(parsed, dest)
                delattr(parsed, key)
                if dest != "as_json" and before is not None and before != value:
                    self.error(f"{flag} was given twice with different values: "
                               f"{before!r} and {value!r}")
                setattr(parsed, dest, value)
        return parsed


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog=PROG,
        description=("A Graphban client for a human at a terminal. The web app, `gbfleet` and "
                     "`graphban` all still exist; this is for the acts that otherwise need a "
                     "browser, and for finding out why something is stuck."),
    )
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="machine-readable output; the human format is never parsed")
    parser.add_argument("--server", default=None,
                        help=f"Graphban base URL (or ${config.URL_ENV}, or {config.SETTINGS_FILE})")
    parser.add_argument("--project", default=None,
                        help=f"project id or tag, the tag in any case — `unbound` or `UNBD` "
                             f"(or ${config.PROJECT_ENV}, or {config.SETTINGS_FILE})")
    sub = parser.add_subparsers(dest="command", required=True)

    login_cmd = sub.add_parser(
        "login", help="start a session on this machine",
        description=("Exchanges an email and password for a session. The refresh token is "
                     "written to session.json at mode 600; the access token is never stored, "
                     "because it is renewed on every invocation anyway."))
    login_cmd.add_argument("--email", default=None)
    login_cmd.add_argument(
        "--pair", action="store_true",
        help=("sign in without typing a password here: prints a short code that a signed-in "
              "person approves in the web app's quick-start dialog"))

    sub.add_parser("update", help="poll the deployment now and refresh the agent files")
    sub.add_parser("logout", help="end the session, here and on the server")
    doctor_cmd = sub.add_parser(
        "doctor", help="check both halves: the ledger, and the local fleet",
        description=("Everything that can be checked before anything is spawned. The ledger "
                     "half runs here; the local half is `gbfleet doctor`, run as a subprocess. "
                     "Neither half silences the other: what could not be checked prints "
                     "UNKNOWN with its reason, never a pass."))
    doctor_cmd.add_argument("--no-report", action="store_true",
                            help="do not send the result to the server (Settings → Machines)")
    doctor_cmd.add_argument("--verbose", action="store_true",
                            help="list every check, and the `gbfleet doctor` report in full")

    setup_cmd = sub.add_parser(
        "setup", help="enable delegation on a project",
        description=("Mints a project-scoped credential that does NOT expire, writes the "
                     "graphban and gbfleet MCP entries into Claude Code (~/.claude.json) and "
                     "Grok (~/.grok/config.toml, TOML mcp_servers) — every file a parent "
                     "harness will actually read — and installs the supervisor. Only seats "
                     "expire; a credential that died overnight would make 'delegation is set "
                     "up' quietly stop being true. Re-running is safe: a working key is "
                     "reused, unless --tier names a tier it lacks — tiers are fixed at mint, "
                     "so that key is replaced. A missing gbfleet entry is still repaired."))
    setup_cmd.add_argument(
        "--scope", choices=["user", "project"], default="user",
        help="user (default) writes ~/.claude.json and, when it exists, ~/.grok/config.toml; "
             "project writes .mcp.json and .grok/config.toml beside the repo. A user file "
             "outranks the repo copy and cannot be committed")
    setup_cmd.add_argument(
        "--auto", action="store_true",
        help="every project with a repository here: matches this directory, what is in it and "
             "its siblings against your projects by git remote first (the project's repo_url), "
             "then by directory name, and refuses any ambiguity rather than guessing")
    setup_cmd.add_argument("--no-install", action="store_true",
                           help="do not install the supervisor")
    setup_cmd.add_argument("--no-permissions", action="store_true",
                           help="do not grant Claude Code `gban fleet` in "
                                ".claude/settings.local.json")
    setup_cmd.add_argument("--no-report", action="store_true",
                           help="do not send the result to the server (Settings → Machines)")
    setup_cmd.add_argument(
        "--tier", action="append", default=None, metavar="NAME",
        help=("also grant this tool tier on the minted key (repeatable). fleet and prd are "
              "always included. A working key that lacks a name given here is replaced, "
              "because tiers are fixed at mint. "
              f"Valid: {', '.join(setup_mod.KNOWN_TIERS)}"))

    contribution_cmd = sub.add_parser(
        "contribution", help="where this checkout's finished work goes",
        description=("Show or change this repository's contribution method: `own` keeps work "
                     "here, `fork` sends it to a target repository by PR, `follow` tracks the "
                     "target without sending, and `shared` integrates into the repository "
                     "itself. The setting is stored per project and repository; changing it "
                     "is signed in as a person."))
    contribution_do = contribution_cmd.add_subparsers(dest="act", required=True)
    contribution_show = contribution_do.add_parser(
        "show", help="print the setting and how far apart the fork and target are")
    contribution_show.add_argument(
        "--repo", default=None, metavar="ADDRESS",
        help="repository address (default: this checkout's origin)")
    contribution_set = contribution_do.add_parser(
        "set", help="change the contribution method, signed in as a person")
    contribution_set.add_argument("method", choices=contribution_mod.METHODS,
                                  help="own, fork, follow or shared")
    contribution_set.add_argument(
        "--target", default=None, metavar="REPO",
        help="target repository (required for fork and follow), e.g. owner/name or a URL")
    contribution_set.add_argument(
        "--branch", default=None, metavar="BRANCH",
        help="target branch the work goes to")
    merge_flag = contribution_set.add_mutually_exclusive_group()
    merge_flag.add_argument(
        "--auto-merge", dest="auto_merge", action="store_const", const=True, default=None,
        help="let clean updates merge by themselves once tests pass")
    merge_flag.add_argument(
        "--no-auto-merge", dest="auto_merge", action="store_const", const=False,
        help="turn auto-merge off (absent keeps the stored value)")
    contribution_set.add_argument(
        "--never-sent", action="append", default=None, metavar="PATH",
        help="a path pattern never sent to the target (repeatable; absent keeps the stored list)")
    contribution_set.add_argument(
        "--clear-never-sent", action="store_true",
        help="clear the list of paths never sent to the target")
    contribution_set.add_argument(
        "--repo", default=None, metavar="ADDRESS",
        help="repository address (default: this checkout's origin)")

    adopt_cmd = sub.add_parser(
        "adopt", help="move this repo onto Graphban, with a manifest of everything it changes",
        description=("Writes one manifest first — .graphban/adopt/<UTC time>/manifest.json, "
                     "gitignored — snapshotting every repo file it will write (path, sha256, "
                     "a copy of the bytes), every ~/.claude.json, ~/.grok/config.toml and "
                     "~/.codex/config.toml entry it adds or replaces (with the old value), every "
                     ".gitignore line, every service it installs and the credential it mints. "
                     "Then runs `gban setup` inside it. A manifest that cannot be written stops "
                     "the adopt before any change. Without --apply it only prints what it "
                     "would touch. On a terminal it is guided: with no server configured it "
                     "offers to install one here, with no session it pairs this computer, and "
                     "after the plan it asks whether to apply it. Without a terminal, or with "
                     "--json, it never asks."))
    adopt_cmd.add_argument("--all", action="store_true",
                           help="every git checkout here — this directory, what is in it, its "
                                "siblings — each resolved as a single adopt would be and listed "
                                "in one plan (already adopted ones are skipped). With --apply "
                                "(or --yes) each is adopted with its OWN manifest, so --undo in "
                                "one repo reverses that repo alone; the supervisor and harness "
                                "bridge are set up once. One failure does not stop the rest")
    adopt_cmd.add_argument("--apply", action="store_true",
                           help="make the changes; without it nothing is written. With --undo: "
                                "undo without asking")
    adopt_cmd.add_argument("--scope", choices=["user", "project"], default="user",
                           help="as `gban setup --scope`")
    adopt_cmd.add_argument("--no-install", action="store_true",
                           help="do not install the supervisor or the harness bridge")
    adopt_cmd.add_argument("--no-permissions", action="store_true",
                           help="do not grant Claude Code `gban fleet` in "
                                ".claude/settings.local.json")
    adopt_cmd.add_argument("--no-report", action="store_true",
                           help="do not send the result to the server (Settings → Machines)")
    adopt_cmd.add_argument("--verbose", action="store_true",
                           help="list every repo file the plan touches, each skill file "
                                "included, instead of one line for the skills")
    adopt_cmd.add_argument("--undo", action="store_true",
                           help="reverse the newest adopt from its manifest: restore or delete "
                                "the repo files it wrote, take back its .gitignore lines and "
                                "home-config entries, uninstall the services it installed and "
                                "revoke the credential it minted. A file or entry changed since "
                                "is left and named with both hashes. The server project, its "
                                "rules and its history are kept. Alone it prints what it would "
                                "do and, on a terminal, asks; --undo --apply (or --yes) undoes "
                                "without asking")
    adopt_cmd.add_argument("--delete-project", action="store_true",
                           help="with --undo: also archive the server project, after a "
                                "confirmation (never a delete: `gban adopt` here again "
                                "brings it back, same id and tag)")
    adopt_cmd.add_argument("--yes", action="store_true",
                           help="answer yes to every question: without --undo, the guided path "
                                "(install a server if none, then apply the plan) for scripts; "
                                "with --undo: undo without asking; with --delete-project: "
                                "confirm the delete without a prompt")
    adopt_cmd.add_argument("--export", action="store_true",
                           help="with --undo: first write the project's rules in plain words "
                                "into a marked section of AGENTS.md (else CLAUDE.md, else a new "
                                "AGENTS.md)")

    swamp_cmd = sub.add_parser(
        "swamp", help="wire this checkout to Swamp's Graphban adapter",
        description=("Mints the GATE credential — the one that attests completion — and puts "
                     "it in the Swamp vault and nowhere else. It is deliberately not the "
                     "agent key `gban setup` writes into your MCP config: an agent that can "
                     "attest its own work turns the completion gate into theatre, and nothing "
                     "errors when it does. Does not install Swamp; a remote install script is "
                     "for a person to read and run."))
    swamp_do = swamp_cmd.add_subparsers(dest="act")
    swamp_setup = swamp_do.add_parser("setup", help="init, source, vault, and the gate key")
    swamp_setup.add_argument("--adapter", default=swamp_mod.DEFAULT_ADAPTER,
                             help=f"the graphban-swamp checkout (default: {swamp_mod.DEFAULT_ADAPTER})")
    swamp_setup.add_argument("--replace", action="store_true",
                             help="when the vault secret is already set, mint a new gate "
                                  "credential and overwrite it")
    swamp_setup.add_argument("--no-init", action="store_true",
                             help="refuse rather than run `swamp repo init` here")

    stack_cmd = sub.add_parser(
        "stack", help="map this checkout, post the app topology, export or snapshot the map",
        description=("Reads compose files, Dockerfiles, dependency manifests and "
                     ".env.example, and posts one app-topology record. Env values "
                     "are not stored. --dry-run prints the record and posts nothing. "
                     "`export` downloads the current map as Markdown or JSON. "
                     "`snapshot` saves the current map as the next version."))
    stack_do = stack_cmd.add_subparsers(dest="act")
    stack_map = stack_do.add_parser(
        "map", help="build the record from this repo",
        description=("Deterministic. Two runs on the same commit print the same "
                     "JSON. A real post uses a project-write API key "
                     f"(${doctor_mod.SUPERVISOR_KEY_ENV} or ${config.API_KEY_ENV}), "
                     "never the login session, and goes to "
                     f"POST {stackmap._POST_PATH}."))
    stack_map.add_argument("--dry-run", action="store_true",
                           help="print the record and do not post it")
    stack_map.add_argument("--repo", default=None,
                           help="repository to map (default: the git checkout of the current directory)")
    stack_export = stack_do.add_parser(
        "export", help="download the current Stack map",
        description=("Prints the project's current map from "
                     f"GET {stackmap._EXPORT_PATH}. Markdown includes a Mermaid "
                     "diagram; JSON carries every box and connection with provenance. "
                     "Uses a project-read API key, never the login session."))
    stack_export.add_argument("--format", dest="export_format", default="markdown",
                              choices=("markdown", "json"),
                              help="markdown (default) or json")
    stack_verify = stack_do.add_parser(
        "verify-specs", help="check each live spec's accepted commit in this repository",
        description=("Looks each live system spec's accepted commit up in this checkout: it must "
                     "exist and be on the default branch. Posts the result to "
                     f"POST {stackmap._COMMIT_CHECK_PATH}; until a run has checked it a spec "
                     "reads commit_unverified. Reports only. Uses a project-write API key."))
    stack_verify.add_argument("--repo", default=None,
                              help="repository to check in (default: the git checkout of the current directory)")
    stack_do.add_parser(
        "snapshot", help="save the current Stack map as the next version",
        description=("Saves the project's current map with "
                     f"POST {stackmap._SNAPSHOT_PATH}. An unchanged map keeps "
                     "the newest version. Uses a project-write API key, never "
                     "the login session."))

    code_cmd = sub.add_parser(
        "code", help="build or refresh the code graph from this repo",
        description=("Posts every tracked non-binary file at HEAD as a code-graph node "
                     "(revision=HEAD) with its import edges. Existing summaries are kept; "
                     "files gone since the last run are marked stale."))
    code_do = code_cmd.add_subparsers(dest="act")
    code_map = code_do.add_parser(
        "map", help="describe the repo into the code graph",
        description=("Needs a project-write API key, like `stack map`. --dry-run reads the "
                     "graph and prints the counts, and writes nothing."))
    code_map.add_argument("--dry-run", action="store_true",
                          help="print HEAD and the counts; write nothing")
    code_map.add_argument("--since", action="store_true",
                          help="incremental: diff the map's pinned revision against origin's default "
                               "branch (after a fetch) and describe only what changed")
    code_map.add_argument("--repo", default=None,
                          help="repository to map (default: the git checkout of the current directory)")

    map_sub = code_map.add_subparsers(dest="map_sub")
    svc = map_sub.add_parser(
        "service", help="keep the graph current: hourly refresh + nightly reconcile",
        description=("One user-level unit per repo (launchd on macOS, a systemd user timer on "
                     "Linux). Hourly: `code map --since`. Nightly: a full reconcile. The API "
                     "key goes in an owner-only file the unit references."))
    svc_do = svc.add_subparsers(dest="svc_act", required=True)
    for name, text in (("install", "write and load the unit"),
                       ("status", "last run, outcome, sha mapped, how far behind origin, symbols by language"),
                       ("uninstall", "remove the unit and the key file"),
                       ("run", "one scheduled run (what the unit executes)")):
        sp = svc_do.add_parser(name, help=text)
        sp.add_argument("--repo", default=None, help="repository (default: the current checkout)")
        if name in ("install", "run"):
            sp.add_argument("--hourly-at", default=None, metavar=":MM",
                            help=f"minute of each hour for the incremental refresh (default :{codemap_service.DEFAULT_HOURLY_MINUTE:02d})")
            sp.add_argument("--nightly-at", default=None, metavar="HH:MM",
                            help="local time of the full reconcile (default 03:00)")

    srv = sub.add_parser(
        "server", help="install and manage a Graphban server on this computer",
        description=("`install` checks Docker, git and GitHub, clones the release tag and "
                     "verifies it against the tag's commit, deploys it with that clone's "
                     "`deploy.sh --local` into a compose directory like ubuntu-srv's, generates "
                     "the deployment secrets (never printed), publishes the ports on 127.0.0.1, "
                     "installs the compose update helper, opens the web app for your first "
                     "account, then runs the harness bridge step. Inside a git checkout it then "
                     "hands that checkout to `gban adopt` (the plan; every repo change goes "
                     "through its manifest); outside one it runs `gban setup` only when exactly "
                     "one project exists. Running it "
                     "again repairs or reports; it never upgrades, resets data or rewrites the "
                     "env file."))
    srv_do = srv.add_subparsers(dest="server_act", required=True)
    srv_install = srv_do.add_parser("install", help="install, start and sign in a local server")
    srv_install.add_argument("--version", default="", dest="release",
                             help="a published release (default: the latest)")
    srv_install.add_argument("--lan", action="store_true",
                             help="listen on all interfaces, reachable from your local network "
                                  "(default: this computer only)")
    srv_install.add_argument("--web-port", type=int, default=server_mod.DEFAULT_WEB_PORT)
    srv_install.add_argument("--api-port", type=int, default=server_mod.DEFAULT_API_PORT)
    srv_install.add_argument("--https-port", type=int, default=server_mod.DEFAULT_HTTPS_PORT,
                             help="the web container's HTTPS port (WEB_HTTPS_PORT)")
    srv_do.add_parser("status", help="containers, health, version, directories, bind address "
                                     "and ports (from the env file), update helper, bridge")
    srv_do.add_parser("stop", help="stop the stack (data and env file untouched)")
    srv_do.add_parser("start", help="start the stack; re-checks the env file's ports first")
    srv_un = srv_do.add_parser(
        "uninstall", help="remove the stack, the update helper and the bridge service; keeps "
                          "the data volume and the env file unless --delete-data")
    srv_un.add_argument("--delete-data", action="store_true",
                        help="also delete the database volume, the env file and the install "
                             "directory (asks first)")
    srv_un.add_argument("--yes", action="store_true",
                        help="answer yes to the --delete-data question (for scripts)")

    hcmd = sub.add_parser(
        "harness", help="the host-side bridge that lets the server use a local harness",
        description=("`serve` runs the bridge; `install` makes it a user-level service "
                     "(launchd / systemd) that restarts it when it cannot bind. It binds "
                     "loopback, plus the Docker bridge address on Linux — never 0.0.0.0, a "
                     "LAN or a Wi-Fi interface — and every request needs the bridge token. "
                     "`test <name>` runs one short prompt through that harness. "
                     "`list` prints every roster harness on this machine."))
    hdo = hcmd.add_subparsers(dest="harness_act", required=True)
    for name, text in (("serve", "run the bridge in the foreground (what the service runs)"),
                       ("install", "mint the token, write and load the service"),
                       ("uninstall", "stop and remove the service (the token stays)"),
                       ("status", "is the service installed, and is the bridge answering")):
        hp = hdo.add_parser(name, help=text)
        if name in ("serve", "install"):
            hp.add_argument("--port", type=int, default=None,
                            help=f"port (default: the stored one, else {harness_mod.DEFAULT_PORT})")
            hp.add_argument("--host", action="append", default=None, metavar="ADDR",
                            help="address to bind, repeatable; loopback or the Docker gateway "
                                 "only (default: loopback, plus the Docker gateway on Linux)")
    test_cmd = hdo.add_parser(
        "test", help="run one short prompt through a harness and print the reply")
    test_cmd.add_argument("name", help="harness name, as the roster spells it")
    list_cmd = hdo.add_parser(
        "list", help="print every roster harness, its state, and the tier it serves")
    list_cmd.add_argument(
        "--rescan", action="store_true",
        help="re-detect and send a fresh harness report")

    scan_cmd = sub.add_parser(
        "scan", help="run the installed code-health scanners at a sha and record them",
        description=("Runs the installed scanners in a temporary worktree at --sha (default: "
                     "origin's default branch after a fetch) and records each result. Install the "
                     "tools you need; gban bundles none. Per Stack component, by what the component "
                     "holds: pip-audit (with uv for a uv.lock), bandit, pnpm audit, npm audit, "
                     "osv-scanner, semgrep, vulture, knip (from the component's node_modules), "
                     "staticcheck, radon and lizard. Once for the whole repository: gitleaks "
                     "(secrets), syft (inventory) and checkov (config). Branch protection is also "
                     "once for the repository, but it is read by the box with its own GitHub "
                     "credential and needs no local tool. A missing tool is recorded tool_missing, "
                     "a crash or timeout incomplete; neither is ever clean."))
    scan_cmd.add_argument("--sha", default=None, help="commit to scan (default: origin's default branch)")
    scan_cmd.add_argument("--repo", default=None,
                          help="repository to scan (default: the git checkout of the current directory)")
    scan_cmd.add_argument("--dry-run", action="store_true",
                          help="print the plan (component, scanner, installed?) and record nothing")
    scan_cmd.add_argument("--timeout", type=int, default=scan_mod.DEFAULT_TIMEOUT,
                          help="seconds per scanner (default 600)")

    clean_cmd = sub.add_parser(
        "clean", help="prune local branches and worktrees whose work is already on the remote",
        description=("A dry run by default: lists each branch and worktree that is safe to "
                     "remove, with the reason, every kept one with its reason, and the totals. "
                     "--apply first writes a backup of every branch it will delete (name and "
                     "commit), then removes them. Local-only branches are listed, never deleted; "
                     "remote branches are never touched."))
    clean_cmd.add_argument("--apply", action="store_true",
                           help="remove the candidates (after writing the backup)")
    clean_cmd.add_argument("--repo", default=None,
                           help="repository to clean (default: the git checkout of the current directory)")
    clean_cmd.add_argument("--base", default=None,
                           help="remote base branch (default: origin/HEAD, else origin/main)")
    clean_cmd.add_argument("--backup-dir", default=None,
                           help="where --apply writes the backup (default: <git dir>/gban-clean)")

    fleet = sub.add_parser(
        "fleet", help="hand off to gbfleet (the supervisor)",
        description=("Passes everything through to `gbfleet` and returns its exit code "
                     "unchanged — 75 is stuck, 69 an unreachable model endpoint, 55 a spent "
                     "budget, and folding those into one code would destroy a taxonomy the "
                     "supervisor's own tests pin."),
        add_help=False)
    fleet.add_argument("rest", nargs=argparse.REMAINDER,
                       help="arguments for gbfleet; try `gban fleet -- --help`")
    mcp_cmd = sub.add_parser(
        "mcp", help="stdio MCP server for the directory the harness started in",
        description=("Resolves the project from the current directory (git remote, then "
                     "directory name) and forwards to the server with that project's stored "
                     "key. --fleet runs gbfleet for the same checkout."))
    mcp_cmd.add_argument("--fleet", action="store_true", help="run `gbfleet mcp` for this directory")
    # The harness entry writes `gban mcp --server URL` (GRPH-2686), so the subcommand takes it
    # too. Its own dest: a subparser default would otherwise clobber the top-level --server.
    mcp_cmd.add_argument("--server", dest="mcp_server", default=None,
                         help="Graphban server URL (same as the top-level --server)")
    mcp_cmd.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    sub.add_parser("whoami", help="who this session belongs to, and where it points")

    seats = sub.add_parser(
        "seats", help="the seats a wave was issued, and issuing more",
        description=("A SEAT is an enrolment code: one agent's right to register once, for "
                     "half an hour. It is not a credential — the credential is the API key "
                     "the child authenticates with, and `gban keys` is where those live."))
    seats.add_argument("--all", action="store_true", dest="show_all",
                       help="list every seat, expired ones included, not only the 20 most "
                            "recent unused ones")
    seats_do = seats.add_subparsers(dest="act")
    issue = seats_do.add_parser("issue", help="issue seats, one role per agent")
    issue.add_argument("roles", nargs="+", metavar="ROLE",
                       help="one entry per agent, repeats included: worker worker planner")
    issue.add_argument("--wave", default="",
                       help="blank means the next one, computed server-side")
    revoke = seats_do.add_parser("revoke-unused", help="throw away seats nobody redeemed")
    revoke.add_argument("--wave", default="")

    flow_cmd = sub.add_parser(
        "flow", help="where a project's build time went, for a period",
        description=("Reads GET /api/flow, the Flow page's own read; the MCP tool get_flow "
                     "returns the same numbers. Headline, stages, CI, findings and the slowest "
                     "items. A value that cannot be measured prints as 'not measured', never 0. "
                     "--json prints the payload get_flow returns."))
    flow_cmd.add_argument("--start", default=None, help="2026-12-01 or 2026-12-01T10:00:00Z "
                          "(default: 7 days before --end)")
    flow_cmd.add_argument("--end", default=None, help="default: now")
    flow_cmd.add_argument("--compare", choices=("previous", "date", "release"), default=None,
                          help="compare with the previous period, or the same length before --at")
    flow_cmd.add_argument("--at", default=None, help="with --compare date|release: the moment "
                          "the 'before' side ends")
    flow_cmd.add_argument("--label", default=None, help="a release's name, carried back")
    flow_cmd.add_argument("--prd", default=None)
    flow_cmd.add_argument("--line", default=None)
    flow_cmd.add_argument("--kind", choices=("feature", "fix", "performance", "chore"), default=None)

    agents = sub.add_parser(
        "agents", help="the roster, and re-tasking one",
        description=("Who is live, what each is doing, and — the reason this verb exists — "
                     "what any of them was last refused and why."))
    agents.add_argument("--all", action="store_true", dest="show_all",
                        help="list every agent, offline ones included, not only the 20 most "
                             "recently seen live ones")
    agents_do = agents.add_subparsers(dest="act")
    role = agents_do.add_parser(
        "role", help="re-task a live agent, as the human who owns its credential",
        description=("The credential ceiling still decides. A role the agent's key does not "
                     "permit is refused by the server, and widening a ceiling means minting "
                     "a different credential — keeping those two acts apart is the point of "
                     "having a ceiling. Lands on the agent's next poll."))
    role.add_argument("agent_id")
    role.add_argument("role", metavar="ROLE")
    role.add_argument("--reason", default="", help="recorded on the event, and told to the agent")

    keys = sub.add_parser("keys", help="the credentials this project's agents authenticate with")
    keys.add_argument("--all", action="store_true", dest="show_all",
                      help="list every credential, revoked and expired ones included, not "
                           "only the 20 most recent live ones")
    keys_do = keys.add_subparsers(dest="act")
    mint = keys_do.add_parser(
        "mint", help="mint a credential narrowed to a role, or to several",
        description=("Repeat --role to mint a credential an agent can be RE-TASKED within. "
                     "One role is the default and is a real bound: it is what stops a client "
                     "config from registering a worker as a planner. But a role change cannot "
                     "climb past the credential the agent already holds, so an agent minted "
                     "for one role can never be promoted without being restarted."))
    mint.add_argument("--role", required=True, action="append", metavar="ROLE",
                      help="repeatable; the first is the role the agent registers into")
    mint.add_argument("--wave", default="wave-1")
    mint.add_argument("--label", default="")

    rules_cmd = sub.add_parser("rules", help="bring the repo's existing requirements in")
    rules_do = rules_cmd.add_subparsers(dest="act", required=True)
    rules_import = rules_do.add_parser(
        "import", help="open an import run over this repo",
        description=("Without --prose, sends the repo's structured sources at HEAD "
                     "(CODEOWNERS, .github/workflows, .gitattributes, generated markers) to the "
                     "server's parsers, which file proposals, EXTERNAL rules and gaps in one "
                     "run, and lists prose unread for your agent. On a project with adopted "
                     "rules only differences are filed; a source that is gone or moved is a "
                     "notice, never acted on. Exits non-zero when a structured source went "
                     "unread. --ci-template prints the GitHub Actions workflow that runs this "
                     "on the default branch. "
                     "--prose opens a run listing the repo's prose sources (CONTRIBUTING.md, "
                     "ADRs, architecture docs, AGENTS.md, CLAUDE.md, .cursorrules, "
                     ".github/copilot-instructions.md) as unread, and prints the skill "
                     "invocation for your own agent. Nothing here reads prose; the run stays "
                     "unclean until an agent does. Reads the repo only, never writes it."))
    rules_import.add_argument("--prose", action="store_true",
                              help="open the run for the graphban-rules-import skill")
    rules_import.add_argument("--ci-template", action="store_true",
                              help="print the GitHub Actions rescan workflow and exit")
    rules_import.add_argument("--branch", default=None,
                              help="the default branch (default: origin's HEAD, else main)")
    rules_import.add_argument("--repo", default=None,
                              help="repository to read (default: the current directory)")

    prd_cmd = sub.add_parser(
        "prd", help="copy an approved PRD baseline into the decompose corpus")
    prd_do = prd_cmd.add_subparsers(dest="act", required=True)
    prd_export = prd_do.add_parser(
        "export", help="write one approved baseline into the corpus",
        description=("Reads GET /api/prds/{id}/baseline and writes the whole body to "
                     "backend/tests/fixtures/prds/<id>.md with a version header. The "
                     "file is a frozen copy: a later revision of the PRD does not "
                     "change it. --corpus is required so a bare export cannot write "
                     "somewhere else."))
    prd_export.add_argument("prd_id", help="GRPH-Pnnn")
    prd_export.add_argument(
        "--corpus", action="store_true", required=True,
        help="write backend/tests/fixtures/prds/<id>.md")
    prd_export.add_argument("--repo", default=None,
                            help="repository to write into (default: the current checkout)")
    parser.share_options()
    return parser


def _out(payload: dict, human: "output_mod.Output", as_json: bool) -> None:
    if as_json:
        out_mod.machine(json.dumps(payload, indent=1, sort_keys=True))
    else:
        out_mod.emit(human)


def _name(args) -> str:
    """The command as typed, for a result line."""
    return " ".join(w for w in (PROG, str(getattr(args, "command", "") or ""),
                                str(getattr(args, "act", "") or "")) if w)


def _refuse(args, why: str, fix, *, result: str = "", code: int = 0) -> int:
    """A command that did not do what was asked, in the shared layout, on stderr."""
    out_mod.fail(result or f"{_name(args)} did not run.", why, fix)
    return code or EXIT_REFUSED


def _step(command: str, does: str) -> "output_mod.Step":
    return output_mod.Step(command, does)


NAME_A_SERVER = "pass --server with the server's address to `gban login`, once"


def _server(args) -> str:
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        _refuse(args, f"no server. Pass --server, set ${config.URL_ENV}, or sign in once "
                      "naming the server.", NAME_A_SERVER)
        raise SystemExit(EXIT_REFUSED)
    return url


def cmd_login(args) -> int:
    url = _server(args)
    if args.pair:
        return _login_pair(args, url)
    # A TERMINAL, OR NOTHING. `getpass` falls back to a plain echoing read when it cannot
    # turn echo off, and warns about it — which is the wrong trade for a password: the
    # warning arrives after the person has already decided to type. Without a tty the
    # password would land in the scrollback, in a transcript, or in whatever captured the
    # session. Refusing is the only safe branch, and it is not a limitation somebody can
    # work around by trying harder.
    if not sys.stdin.isatty():
        return _refuse(args, f"`{PROG} login` needs a terminal. Without one, the prompt cannot "
                             "turn off echo and your password would be written to the scrollback.",
                       "Run it in a shell, not through a pipe, a heredoc or an editor's "
                       "command runner.", result=f"{PROG} login did not sign you in.")
    try:
        email = args.email or input("email: ").strip()
        # Prompted, never an argument: argv is world-readable in `ps`, and a password in
        # shell history is a credential nobody remembers leaving there.
        password = getpass.getpass("password: ")
    except (EOFError, KeyboardInterrupt):
        # Somebody pressed ctrl-C or the input ended. One line, not a traceback — the
        # same rule criterion 4 applies to an expired session applies to a cancelled login.
        out_mod.progress("")
        return _refuse(args, "cancelled before the sign-in was sent",
                       _step(f"{PROG} login", "sign in"), result=f"{PROG} login was cancelled.")
    ident = machine_mod.identity()
    return _finish_login(args, url, email,
                         login(url, email, password,
                               machine_id=ident["machine_id"], label=ident["label"]))


def _login_pair(args, url: str) -> int:
    """Device-code sign-in (GRPH-1366): the identity is whoever approves the code in the app."""
    got = _pair_wait(url)
    if got is None:
        return EXIT_REFUSED
    return _finish_login(args, url, got.get("email") or "", got)


def _pair_wait(url: str) -> dict | None:
    """Show the pairing code and wait for its approval. The approved pair, or None after saying
    why there is none (expired, used, cancelled). Stores nothing: the caller does that."""
    started = pair_start(url)
    code = started.get("user_code") or ""
    out_mod.progress(f"{PROG}: open the quick-start dialog in {url} (step 3) and enter this "
                     f"code:\n\n       {code}\n\n     waiting for approval (expires in "
                     f"{int(started.get('expires_in', 0)) // 60} min)…")
    ident = machine_mod.identity()
    deadline = time.monotonic() + float(started.get("expires_in", 600))
    interval = max(float(started.get("interval", 3)), 0.0)
    try:
        while time.monotonic() < deadline:
            time.sleep(interval)
            try:
                got = pair_poll(url, started.get("device_code", ""),
                                machine_id=ident["machine_id"], label=ident["label"])
            except Refused:
                _pair_failed("the code expired or was already used")
                return None
            if got.get("status") == "approved":
                return got
    except KeyboardInterrupt:
        out_mod.progress("")
        _pair_failed("cancelled")
        return None
    _pair_failed("the code expired before anyone approved it")
    return None


def _pair_failed(why: str) -> None:
    out_mod.fail(f"{PROG} login did not sign you in.", why,
                 _step(f"{PROG} login --pair", "get a new code"))


def _finish_login(args, url: str, email: str, pair: dict) -> int:
    refresh = pair.get("refresh_token") or ""
    if not refresh:
        return _refuse(args, "the server returned no refresh token",
                       _step(f"{PROG} doctor", "check the server"),
                       result=f"{PROG} login did not sign you in.")
    path = config.save_session(refresh, user=email)
    # EXPLICIT ONLY (GRPH-3038). `config.resolve` folded in the default an earlier login
    # stored, and login then reported it as though this directory had matched it.
    asked = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    stored = _stored_project()
    pick = _default_project(url, asked, stored)
    chosen, projects, why, source = pick.project, pick.projects, pick.why, pick.source
    # Only a project named outright, or the one discovery found where none is stored, becomes
    # the default. A directory match or an unmatched checkout leaves the stored one as it was.
    # (`save_settings(project="")` would DELETE the stored one, so it is passed only when set.)
    keep = chosen if source == "named" or (chosen and not stored) else ""
    config.save_settings(url=url, **({"project": keep} if keep else {}))
    details = [output_mod.Detail("Session", f"{path} (mode 600)")]
    nxt, problems = [], []
    result = f"{PROG}: signed in to {url} as {email}."
    if pick.directory == "unmatched":
        details.append(output_mod.Detail(
            "Project", "none; this directory matches none"
            + (f" — the stored default {stored!r} is not used here and stays the default"
               if stored else "")))
        nxt.append(_step(f"{PROG} adopt", "create a project for this checkout"))
    elif pick.directory == "ambiguous":
        problems.append(output_mod.Problem(
            f"this directory: {why}", "pick one with --project on `gban setup`"))
    elif chosen:
        details.append(output_mod.Detail(
            "Project", f"{pick.label or chosen}, {LOGIN_SOURCES[source]}"))
        if source == "directory" and stored and stored != chosen:
            details.append(output_mod.Detail(
                "Note", f"the stored default {stored!r} is not used in this directory"))
        nxt.append(_step(f"{PROG} setup", "enable delegation on it"))
    elif len(projects) > 1:
        details.append(output_mod.Detail("Projects", str(len(projects))))
        problems.append(output_mod.Problem(
            f"{len(projects)} projects — none set as default",
            "pick one: name it with --project on `gban setup`"))
        details += out_mod.rows(f"  {p.get('id', ''):<20} {p.get('name', '')}"
                                for p in projects[:output_mod.LIST_LIMIT])
        if len(projects) > output_mod.LIST_LIMIT:
            details.append(output_mod.Detail(
                "  more", f"{len(projects) - output_mod.LIST_LIMIT}; `--json` lists them all"))
    elif why:
        # Discovery failed, the login did not. Reporting this as a failed login would send
        # somebody to re-enter a password that was already accepted.
        problems.append(output_mod.Problem(
            f"WARNING: could not list your projects ({why}).",
            "name one with --project when a command needs it"))
    else:
        details.append(output_mod.Detail("Project", "none you can read yet; one can be created in "
                                                    "the web app"))
        nxt.append(_step(f"{PROG} adopt", "in a checkout, create a project for it"))
    human = output_mod.Output(result=result, problems=problems, details=details, next=nxt)
    _out({"server": url, "session": str(path), "user": email, "project": chosen,
          "project_source": source, "directory": pick.directory,
          "projects": [p.get("id") for p in projects]}, human, args.as_json)
    return 0


#: Where `login`'s project came from, in words (GRPH-3038) — `--json` carries the key.
LOGIN_SOURCES = {
    "named": "named by --project or $GRAPHBAN_PROJECT",
    "directory": "from this directory",
    "stored": "the stored default; this is not a git checkout",
    "only": "the only one you can read",
}


@dataclass
class _LoginPick:
    """What `login` found: the project (or ""), where it came from (a `LOGIN_SOURCES` key or
    ""), the projects it saw, why it saw none, and what the directory said — "matched",
    "unmatched", "ambiguous", or "" when it was not asked (named, or not a git checkout).
    `label` is the project as a person reads it, `unbound (UNBD)`, when its row was seen."""
    project: str = ""
    source: str = ""
    projects: list = field(default_factory=list)
    why: str = ""
    directory: str = ""
    label: str = ""


def _default_project(url: str, asked: str, stored: str = "") -> _LoginPick:
    """Which project `login` reports, and where it came from.

    An explicit `--project` / `$GRAPHBAN_PROJECT` is never overridden — the person naming one
    has said the thing this function exists to guess.

    In a git checkout the DIRECTORY decides, as it does for `setup` and `whoami` (GRPH-3038):
    the checkout's remote, then its name. One that matches nothing reports no project — the
    stored default is some other repository's, and naming it read as "this repo is that
    project". Outside a checkout the stored default stands; failing that, the only readable
    project. Several are listed and none is chosen: picking the first would be a coin toss
    whose result is invisible until a key lands in the wrong project.
    """
    if asked:
        # Its id, when it is a readable project's id or tag (GRPH-3047): the stored default is
        # what every later verb sends, and routes take the id. A list that cannot be read, or
        # a value naming nothing, leaves it as typed: login still never overrides it.
        try:
            rows = authenticated(url, act="login").call("GET", "/api/projects")
        except (Unreachable, Refused, NoSession):
            rows = []
        found = setup_mod.find_named(rows, asked)
        if found is None or not found.get("id"):
            return _LoginPick(asked, "named")
        return _LoginPick(str(found["id"]), "named", label=setup_mod.label(found))
    here = Path.cwd()
    checkout = setup_mod.in_checkout(here)
    if stored and not checkout:
        return _LoginPick(stored, "stored")
    try:
        rows = authenticated(url, act="login").call("GET", "/api/projects")
    except (Unreachable, Refused, NoSession) as exc:
        return _LoginPick(why=str(exc))
    projects = [p for p in (rows if isinstance(rows, list) else []) if isinstance(p, dict)]
    if checkout and projects:
        try:
            found, _how = setup_mod.match_directory(projects, here, stored)
        except setup_mod.NoProject:
            return _LoginPick(projects=projects, directory="unmatched")
        except setup_mod.Unresolved as exc:
            return _LoginPick(projects=projects, why=str(exc), directory="ambiguous")
        return _LoginPick(found, "directory", projects, directory="matched",
                          label=setup_mod.label_of(projects, found))
    if len(projects) == 1:
        return _LoginPick(str(projects[0].get("id") or ""), "only", projects,
                          label=setup_mod.label(projects[0]))
    return _LoginPick(projects=projects)


def cmd_logout(args) -> int:
    url = _server(args)
    told_server, why = False, ""
    try:
        client = authenticated(url)
        try:
            # Revoke THIS machine's session only (GRPH-P137) — not the person's other
            # sign-ins. The server reads the session from the validated access token.
            client.call("POST", "/api/auth/session/logout")
        except Refused as exc:
            if exc.status != 404:
                raise
            # A server from before sessions: the only lever it has is sign-out-everywhere.
            client.call("POST", "/api/auth/logout")
        told_server = True
    except NoSession:
        # Already dead server-side. Not an error: the person asked to be logged out and they
        # are, which is the outcome they wanted.
        told_server, why = True, "the session was already ended"
    except (Unreachable, Refused) as exc:
        why = str(exc)
    removed = config.clear_session()
    # The file goes EITHER WAY. Leaving it because the server could not be told would leave a
    # live token on disk belonging to somebody who believes they logged out, which is the one
    # outcome worth avoiding here.
    human = output_mod.Output(result=f"{PROG}: signed out.")
    if not told_server:
        human.problems.append(output_mod.Problem(
            f"WARNING: the server was not told ({why}). The local session is gone; the "
            "server-side one stays valid until it expires.",
            "Revoke it from the web app, or run `gban logout` again when the network is back."))
    if not removed and told_server:
        human = output_mod.Output(result=f"{PROG}: no local session to remove.")
    _out({"signed_out": True, "server_told": told_server, "local_removed": removed,
          "reason": why}, human, args.as_json)
    return 0


def cmd_whoami(args) -> int:
    url = _server(args)
    client = authenticated(url)
    me = client.call("GET", "/api/auth/me")
    project, source = _reading_project(args, client)
    stored = _stored_project()
    payload: dict = {"server": url, **me, "project": project, "project_source": source}
    human = output_mod.Output(result=f"{PROG}: {me.get('email') or me.get('id')} at {url}")
    if project:
        human.details.append(output_mod.Detail(
            "Project", f"{_project_label(args, project)}, {PROJECT_SOURCES[source]}"))
        if source == "directory" and stored and stored != project:
            human.details.append(output_mod.Detail(
                "Note", f"the stored default {stored!r} is not used in this directory"))
        human.next.append(_step(f"{PROG} doctor", "check that everything is wired up"))
    else:
        human.details.append(output_mod.Detail(
            "Project", "none; this directory matches none and no default is set"))
        human.next.append(_step(f"{PROG} adopt", "in a checkout, create a project for it"))
    mismatch = _cwd_project_mismatch(client, project) if source == "named" else ""
    if mismatch:
        payload["cwd_project"] = mismatch
        human.problems.append(output_mod.Problem(
            f"WARNING: cwd resolves to project {mismatch!r}, not {project!r}",
            "leave out --project and $GRAPHBAN_PROJECT to use this directory's project"))
    _out(payload, human, args.as_json)
    return 0


#: How a reading verb came by its project, in words (GRPH-2687). The reader of `whoami` /
#: `doctor` / `fleet` output must be able to tell a directory match from a stale default.
PROJECT_SOURCES = {
    "named": "named by --project or $GRAPHBAN_PROJECT",
    "directory": "from this directory",
    "stored": "the stored default; this directory matches none",
}


def _stored_project() -> str:
    return str(config.settings().get("project") or "").strip()


def _reading_project(args, client=None) -> tuple[str, str]:
    """`(project, source)` for a READING verb — `whoami`, `doctor`, `fleet` (GRPH-2687).

    Precedence: a project named by flag or environment; then the directory (the checkout's
    remote, then its name, exactly as `setup.resolve_project` matches); then the default
    `gban login` stored — only outside any matching checkout. With several projects the stored
    default is usually some other repository's, so it is the last resort, never the first.

    `source` is a key of `PROJECT_SOURCES` ("" when there is no project at all) so every verb
    can say which it used. Never fatal: a directory that cannot be resolved (no session, no
    server, ambiguous match) falls through to the stored default.
    """
    named = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    if named:
        return named, "named"
    stored = _stored_project()
    here = _cwd_project(args, stored, client)
    if here:
        return here, "directory"
    if stored:
        return stored, "stored"
    return "", ""


def _cwd_project_mismatch(client, configured: str) -> str:
    """Return the project id the cwd resolves to if it differs from *configured*, else "".

    A session that stands in repo X but carries a credential for project Y is the exact
    shadowing GRPH-928 fixes on the fleet side. The directory decides; a stored default
    does not — so we ask setup.resolve_project with no `asked` and the configured project
    as `stored`. If the directory resolves to a different project, name it.
    """
    if not configured:
        return ""
    try:
        cwd_project, _ = setup_mod.resolve_project(client, Path.cwd(), "", configured)
    except setup_mod.Unresolved:
        return ""
    except Exception:
        return ""
    if cwd_project and cwd_project != configured:
        return cwd_project
    return ""


def cmd_doctor(args) -> int:
    url = config.resolve(args.server, config.URL_ENV, "url")
    project, source = _reading_project(args)
    api_key = doctor_mod.resolve_supervisor_key(project, url=url)
    lines, code = doctor_mod.run(url, project, api_key)
    poll_line = doctor_mod.playbooks_line(getattr(args, "poll_result", None))
    if poll_line:
        lines.append(poll_line)
    if not getattr(args, "no_report", False):
        lines += machine_mod.send(url, project, lines)  # UNKNOWN when undelivered: exit unchanged
    unmatched = getattr(args, "project_unmatched", None)
    if unmatched:
        # The server says only "project not found" (GRPH-3105). Reworded after the report is
        # sent, and the status is left alone, so the exit code does not change.
        why, fix = _unmatched_project(*unmatched)
        for line in lines:
            if (line["side"], line["name"], line["status"]) == ("ledger", "project", doctor_mod.FAIL) \
                    and line["detail"].startswith(f"{project}: project not found"):
                line["detail"] = f"{why}; {fix}"
    checks = list(lines)
    words = PROJECT_SOURCES.get(source, "")
    if source == "named":
        words = f"named by {_named_by(args)}"
    if project and not unmatched:
        # Which project was checked, and why that one (GRPH-2687): a PASS for the stored
        # default while standing in another repository would certify the wrong thing. Shown
        # to the reader only; the machine report already carries the project it is about.
        lines.insert(0, doctor_mod._line("ledger", doctor_mod.PASS, "project",
                                         f"{_project_label(args, project)} "
                                         f"({words})"))
    if args.as_json:
        _out({"lines": lines, "ok": code == 0}, None, True)
        return code
    verbose = getattr(args, "verbose", False)
    output_mod.emit(doctor_mod.summary(
        checks,
        project=_project_label(args, project) if project else "",
        source=words if project else "",
        next_step=None if verbose else output_mod.Step(
            _doctor_verbose_command(args), "list every check")))
    if verbose:
        out_mod.say("Every check:", details=out_mod.rows([doctor_mod.render(lines)]))
    return code


def _doctor_verbose_command(args) -> str:
    """This run again with `--verbose`, keeping the flags that chose what was checked."""
    argv = [PROG]
    for flag, value in (("--server", args.server), ("--project", args.project)):
        if value:
            argv += [flag, str(value)]
    argv.append("doctor")
    if getattr(args, "no_report", False):
        argv.append("--no-report")
    return shlex.join(argv + ["--verbose"])


def cmd_setup(args) -> int:
    """Everything between a session and a delegating agent, in one act (GRPH-792)."""
    url = _server(args)
    # THE SESSION FIRST, and the order is the point. Resolving the project first told somebody
    # who had never logged in that they had "no project" — true about the wrong thing, with
    # the wrong exit code (1 rather than 3), and it sends a reader hunting for a project id
    # when the remedy is a person at a terminal. Found by running the built wheel rather than
    # by a test, because every test here starts from a stored session.
    client = authenticated(url, act="setup")
    if args.auto:
        return _setup_auto(args, url, client)
    # EXPLICIT ONLY. `config.resolve` would fold in the default `gban login` stored, and this
    # is the one verb where that default is dangerous rather than convenient — see
    # `setup.resolve_project`.
    asked = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    try:
        project, how = _resolve_project(
            args, client, Path.cwd(), asked, config.settings().get("project", ""))
    except setup_mod.Unresolved as exc:
        return _refuse(args, *_unresolved(args, exc),
                       result=f"{PROG} setup changed nothing.")
    lines, code, made = setup_mod.run(client, url, project, Path.cwd(), scope=args.scope,
                                      install=not args.no_install,
                                      permissions=not args.no_permissions,
                                      tiers=list(args.tier or []))
    # Ask GitHub about the contribution target before reporting, so the setup report carries
    # its line. Without a terminal this stores nothing and only prints the command.
    contrib = setup_mod.contribution_step(
        client, project, Path.cwd(), url=url,
        interactive=False if args.as_json else None)
    lines += contrib
    if any(l["status"] == doctor_mod.FAIL for l in contrib):
        code = 1
    # The bridge before the report, so the report carries its token (GRPH-2125).
    bridge = setup_mod.harness_step(url, install=not args.no_install)
    lines += bridge
    if any(l["status"] == doctor_mod.FAIL for l in bridge):
        code = 1
    if not args.no_report:
        lines += machine_mod.send(url, project, lines, repo=Path.cwd())
    named = (f"{_project_label(args, project)} "
             f"({PROJECT_SOURCES['named'] if how == 'named' else how})")
    human = _checks_output(
        f"{PROG} setup: {'delegation is enabled on' if code == 0 else 'did not finish for'} "
        f"{named}.", lines)
    if code == 0:
        human.details.append(output_mod.Detail(
            "Delegation", f"delegation is enabled on {project}. An agent can now "
                          "`delegate(id=…, lane=…, tier=…, seat=true)` then `spawn`."))
        human.details.append(output_mod.Detail(
            "Restart", "restart Claude Code and/or Grok — whichever session will call "
                       "`delegate`/`spawn` — so it reads the new config."))
        human.next.append(_step(f"{PROG} doctor", "check that everything is wired up"))
    else:
        human.next.append(_step(f"{PROG} setup", "run again once the problems are fixed"))
    _out({"lines": lines, "ok": code == 0, "project": project, **made},
         human, args.as_json)
    return code


def cmd_contribution(args) -> int:
    """`gban contribution show` / `set` (GRPH-3558, P170)."""
    act = f"contribution {args.act}"
    url = _server(args)
    client = authenticated(url, act=act)
    project, source = _reading_project(args, client)
    if not project:
        return _refuse(
            args, f"`{PROG} {act}` needs a project. Pass --project or set "
                  f"${config.PROJECT_ENV}.",
            "name a default project once by passing --project to `gban login`",
            result=f"{PROG} {act} did not run.")
    here = Path.cwd()
    try:
        repo = contribution_mod.repo_address(here, args.repo)
    except (ValueError, contribution_mod.GitHubError) as exc:
        why = str(exc) if isinstance(exc, ValueError) else f"could not read origin: {exc}"
        return _refuse(
            args, why,
            "run this inside a git checkout with a github.com origin, or pass "
            "--repo host/owner/name",
            result=f"{PROG} {act} did not run.")
    if args.act == "show":
        payload, human = contribution_mod.show(client, project, repo, cwd=here)
        _out(payload, human, args.as_json)
        return 0
    if args.clear_never_sent and args.never_sent:
        return _refuse(
            args, "pass either --never-sent or --clear-never-sent, not both",
            "one replaces the list and the other clears it",
            result=f"{PROG} {act} did not run.")
    try:
        saved, human = contribution_mod.set_setting(
            client, project, repo, method=args.method, target_repo=args.target,
            target_branch=args.branch, auto_merge=args.auto_merge,
            never_sent_paths=args.never_sent,
            clear_never_sent=bool(args.clear_never_sent))
    except ValueError as exc:
        return _refuse(
            args, str(exc),
            f"run `{PROG} contribution set --help` to see the method and target flags",
            result=f"{PROG} {act} did not run.")
    _out(saved, human, args.as_json)
    return 0


def _checks_output(result: str, lines: list[dict]) -> "output_mod.Output":
    """Check lines in the shared layout: failures first, then what could not be checked,
    then what passed."""
    problems, unchecked, details = doctor_mod.layout(lines)
    return output_mod.Output(result=result, problems=problems, not_checked=unchecked,
                             details=details)


def _setup_auto(args, url: str, client) -> int:
    """Every project that has a repository here, each in its own.

    Reports what it did NOT match as loudly as what it did. A sweep that silently skipped a
    project would leave somebody believing delegation is enabled everywhere.
    """
    projects = client.call("GET", "/api/projects")
    projects = [p for p in (projects if isinstance(projects, list) else []) if isinstance(p, dict)]
    found, notes = setup_mod.match(projects, Path.cwd())
    if not found:
        out_mod.fail(f"{PROG} setup --auto matched no repository here.",
                     "no projects to match" if not notes else "no checkout here matches a project",
                     "from inside a checkout, name its project with --project on `gban setup`",
                     details=out_mod.rows([doctor_mod.render(notes)] if notes else []))
        return EXIT_REFUSED
    # Once per machine, not per project, and before the reports so they carry its token.
    bridge = setup_mod.harness_step(url, install=not args.no_install)
    lines, worst, done = list(notes) + bridge, 0, {}
    if any(l["status"] == doctor_mod.FAIL for l in bridge):
        worst = 1
    for pid, repo in sorted(found.items()):
        lines.append(doctor_mod._line("match", doctor_mod.PASS, pid, str(repo)))
        got, code, made = setup_mod.run(client, url, pid, repo, scope=args.scope,
                                        install=not args.no_install,
                                        permissions=not args.no_permissions,
                                        tiers=list(args.tier or []))
        lines += [{**l, "name": f"{pid}: {l['name']}"} for l in got]
        if not args.no_report:
            lines += [{**l, "name": f"{pid}: {l['name']}"} for l in machine_mod.send(url, pid, got, repo=repo)]
        done[pid], worst = {"repo": str(repo), "ok": code == 0, **made}, max(worst, code)
    ok = sum(1 for d in done.values() if d['ok'])
    human = _checks_output(f"{PROG} setup --auto: {ok} of {len(done)} enabled.", lines)
    human.details.append(output_mod.Detail(
        "Restart", "restart Claude Code and/or Grok — whichever session will call "
                   "`delegate`/`spawn` — so it reads the new config."))
    _out({"lines": lines, "ok": worst == 0, "projects": done}, human, args.as_json)
    return worst


def cmd_adopt(args) -> int:
    """`gban setup` inside one manifest written before anything changes (GRPH-P123)."""
    if (args.delete_project or args.export) and not args.undo:
        return _refuse(args, "--delete-project and --export go with --undo",
                       "add --undo to reverse an adopt, or leave those flags out")
    if getattr(args, "all", False):
        if args.undo:
            return _refuse(args, "--undo reverses one repo from its own manifest",
                           _step(f"{PROG} adopt --undo", "run it inside that repo"))
        if _project_flag(args):
            return _refuse(args, "--all resolves each checkout on its own (remote, then name); "
                                 "--project names one project",
                           "run adopt with --project inside that repo, without --all")
        return cmd_adopt_all(args)
    repo = playbooks.checkout(Path.cwd())
    if repo is None:
        return _refuse(args, "not inside a git checkout; adopt moves a repository",
                       "run it from inside the repository's checkout")
    if args.undo:
        return cmd_adopt_undo(args, repo)
    found = adopt_mod.current(repo)
    if found is not None:
        return _refuse(args, f"{repo} is already adopted; its manifest is {found}.",
                       _step(f"{PROG} adopt --undo", "reverse it first"))
    # The guided trial (GRPH-2436): on a terminal (or with --yes) a missing server is offered
    # and a missing session is paired here, before anything is written anywhere.
    guided = _adopt_guided(args)
    url, code = _adopt_server(args, guided)
    if url is None:
        return code
    client, code = _adopt_client(args, url, guided)
    if client is None:
        return code
    asked = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    try:
        project, how, create, target = _adopt_resolve(
            client, repo, asked, config.settings().get("project", ""), args)
    except setup_mod.Unresolved as exc:
        return _refuse(args, *_unresolved(args, exc),
                       result=f"{PROG} adopt changed nothing.")
    pack = _adopt_pack(client)
    install = not args.no_install
    # With --json --yes there is one document, the apply's; no plan is printed before it.
    if not args.apply and not (guided and args.as_json):
        code = _adopt_dry_run(args, repo, client, project, how, url, create, target, pack,
                              install)
        if code or not guided:
            return code
        # Guided: the plan above, then one question; a yes runs exactly what --apply runs.
        if not _adopt_ask(args, "Apply these changes? [y/N] "):
            out_mod.say(f"{PROG}: nothing was applied and nothing written.",
                        next=[_step(_adopt_command(args, "--apply"), "apply this plan")],
                        stream=sys.stderr)
            return 0
    code, doc, human = _adopt_apply(args, repo, client, url, project, how, create, target,
                                    pack, install)
    if doc.get("applied"):
        # Its siblings, named once (GRPH-2502): a person who adopted one repo learns the rest
        # are one command away.
        hint = _adopt_siblings_hint(repo)
        if hint:
            human.details.append(output_mod.Detail("Beside this one", _sibling_words(repo)))
            human.next.append(_step(f"{PROG} adopt --all", "plan them all"))
            doc["next"] = hint
        _out(doc, human, args.as_json)
    elif args.as_json and "stopped_at" in doc:
        out_mod.machine(json.dumps(doc, indent=2, sort_keys=True))
    return code


def _unadopted_checkouts(here: Path) -> list[Path]:
    """The git checkouts `setup.candidates` reads from `here` (it, what is in it, its
    siblings) that carry no current adopt manifest."""
    return [p for p in setup_mod.candidates(here)
            if setup_mod.is_repo(p) and adopt_mod.current(p) is None]


def _sibling_words(repo: Path) -> str:
    """"2 more git checkouts beside this one are not adopted", or ""."""
    me = repo.resolve()
    n = sum(1 for p in _unadopted_checkouts(repo) if p.resolve() != me)
    if not n:
        return ""
    return (f"{n} more git checkout{'s' if n != 1 else ''} beside this one "
            f"{'are' if n != 1 else 'is'} not adopted")


def _adopt_siblings_hint(repo: Path) -> str:
    """One line after a single adopt when unadopted checkouts sit beside it, else ""."""
    words = _sibling_words(repo)
    return f"     {words}; `{PROG} adopt --all` plans them all" if words else ""


def _folder_checkouts(folder: Path) -> list[Path]:
    """Unadopted git checkouts in `folder` itself or its direct children: one level, no walk."""
    try:
        kids = [folder, *sorted(folder.iterdir())]
    except OSError:
        return []
    return [p for p in kids if p.is_dir() and setup_mod.is_repo(p) and adopt_mod.current(p) is None]


def _adopt_all_next(folder: Path) -> "output_mod.Step":
    """The multi-repository next step for an install run outside a checkout (GRPH-2691): name
    the folder that holds your repositories; `gban adopt --all` plans them in one table."""
    n = len(_folder_checkouts(folder))
    return _step(f"{PROG} adopt --all",
                 f"or plan all {n} git checkout{'s' if n != 1 else ''} in {folder} in one table"
                 if n else "or, run in the folder that holds your repositories, plan them all")


def _adopt_all_plan(client, here: Path) -> list[dict]:
    """One row per git checkout `setup.candidates` reads from `here`: resolved exactly as a
    single `gban adopt` resolves it, or skipped (already adopted) or refused (ambiguous).
    Read only: GETs, nothing written anywhere."""
    rows = []
    for repo in setup_mod.candidates(here):
        if not setup_mod.is_repo(repo):
            continue
        row = {"path": str(repo)}
        found = adopt_mod.current(repo)
        if found is not None:
            rows.append({**row, "action": "skipped", "project": None,
                         "reason": f"already adopted; its manifest is {found}"})
            continue
        try:
            project, how, create, target = _adopt_resolve(client, repo)
        except setup_mod.Unresolved as exc:
            rows.append({**row, "action": "refused", "project": None, "reason": str(exc)})
            continue
        rows.append({**row, "action": target["action"],
                     "project": create["name"] if create else project, "how": how,
                     "repo_url": (create or {}).get("repo_url"),
                     "_resolved": (project, how, create, target)})
    return rows


def _adopt_all_row_line(row: dict) -> str:
    act = row["action"]
    if act == "create":
        what = (f"create project {row['project']}"
                + (f" (repo_url {row['repo_url']})" if row.get("repo_url") else
                   " (no git remote, so no repo_url)"))
    elif act in ("use", "unarchive"):
        what = f"{act} {row['project']} — {row['how']}"
    else:
        what = f"{act} — {row['reason']}"
    line = f"       {row['path']}  {what}"
    if "adopted" in row:
        line += (f"\n         adopted; manifest {row['manifest']}" if row["adopted"] else
                 f"\n         FAILED: {row.get('error') or 'the adopt stopped'}")
    return line


def _public_row(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


def cmd_adopt_all(args) -> int:
    """`gban adopt --all` (GRPH-2502): every git checkout here, each resolved and adopted as a
    single `gban adopt` would be, each with its OWN manifest under that repo's
    `.graphban/adopt/` — so `gban adopt --undo` in any one reverses that one alone. The server
    offer, the pairing, the supervisor and the harness bridge happen once for the batch. One
    checkout failing does not stop the others."""
    here = Path.cwd()
    guided = _adopt_guided(args)
    url, code = _adopt_server(args, guided)
    if url is None:
        return code
    client, code = _adopt_client(args, url, guided)
    if client is None:
        return code
    rows = _adopt_all_plan(client, here)
    todo = [r for r in rows if r["action"] in ("use", "unarchive", "create")]
    refused = [r for r in rows if r["action"] == "refused"]
    install = not args.no_install
    if not rows:
        _out({"ok": True, "applied": False, "server": url, "rows": []},
             output_mod.Output(
                 result=f"{PROG}: no git checkout in {here}, in it or beside it; "
                        "nothing to adopt"),
             args.as_json)
        return 0
    if not args.apply and not (guided and args.as_json):
        human = output_mod.Output(
            result=f"{PROG}: adopt --all from {here} at {url} — dry run, nothing written",
            details=[output_mod.Detail("server", url),
                     output_mod.Detail(
                         f"{len(rows)} git checkout{'s' if len(rows) != 1 else ''}")]
            + out_mod.rows(_adopt_all_row_line(r) for r in rows)
            + [output_mod.Detail(
                "Manifests", f"{len(todo)} planned, each with its own manifest in that repo's "
                             f"{adopt_mod.ROOT}/; undoing one repo reverses that repo alone")],
            next=[_step(f"{PROG} adopt --all --apply", f"adopt the {len(todo)} planned")])
        _out({"ok": True, "applied": False, "server": url,
              "rows": [_public_row(r) for r in rows]}, human, args.as_json)
        if not guided or not todo:
            return 0
        if not _adopt_ask(args, f"Adopt these {len(todo)} checkouts? [y/N] "):
            out_mod.say(f"{PROG}: nothing was applied and nothing written.",
                        next=[_step(f"{PROG} adopt --all --apply", "apply this plan")],
                        stream=sys.stderr)
            return 0
    pack = _adopt_pack(client)
    batch: dict = {}
    blocks = []
    for row in todo:
        project, how, create, target = row.pop("_resolved")
        try:
            got, doc, human = _adopt_apply(args, Path(row["path"]), client, url, project, how,
                                           create, target, pack, install, batch=batch)
        except Exception as exc:  # one checkout's crash never stops the rest
            got, doc, human = 1, {"applied": False, "error": f"{type(exc).__name__}: {exc}"}, None
        row["adopted"] = bool(doc.get("applied")) and got == 0
        row["project"] = doc.get("project") or row["project"]
        if doc.get("manifest"):
            row["manifest"] = doc["manifest"]
        if not row["adopted"]:
            row["error"] = doc.get("error") or "the adopt stopped"
        if human:
            blocks.append(human)
    done = sum(1 for r in todo if r["adopted"])
    failed = [r for r in todo if not r["adopted"]] + refused
    total = len(todo) + len(refused)
    said = (f"{PROG}: adopt --all from {here} at {url}: {done} of {total} adopted"
            + (f", {len(failed)} not adopted." if failed else "."))
    # Each repo's own adopt, its parts in the batch's: a problem in one is a problem here.
    human = output_mod.Output(
        result=said,
        not_checked=[n for b in blocks for n in b.not_checked],
        problems=[p for b in blocks for p in b.problems] + [output_mod.Problem(
            f"not adopted: {r['path']} ({r.get('error') or r.get('reason')})",
            "fix what it names, then run adopt in that repo") for r in failed],
        details=out_mod.rows(_adopt_all_row_line(r) for r in rows)
        + [d for b in blocks for d in (output_mod.Detail(b.result), *b.details)]
        + ([output_mod.Detail("Undo", "each repo has its own manifest; undoing the adopt inside "
                                      "one puts back that repo alone")] if done else []))
    for r in rows:
        r.pop("_resolved", None)
    _out({"ok": not failed, "applied": True, "server": url, "adopted": done, "of": total,
          "failed": [r["path"] for r in failed], "rows": [_public_row(r) for r in rows]},
         human, args.as_json)
    return 1 if failed else 0


def _adopt_resolve(client, repo: Path, asked: str = "", stored: str = "", args=None):
    """`(project, how, create, target)` for one checkout, as `gban adopt` resolves it: a named
    project, else the remote, else the directory name, else an archived match (unarchive), else
    "create project <dir>". `setup_mod.Unresolved` (an ambiguity) propagates: it is refused."""
    create = None
    try:
        project, how = _resolve_project(args, client, repo, asked, stored)
        target = {"action": "use", "id": project, "how": how}
        if how == "named":
            target = _adopt_add_repo_target(client, repo, project) or target
    except setup_mod.NoProject as exc:
        # Nothing here matches: the adopt makes the project, named after the directory, with
        # the checkout's remote as its repo_url (GRPH-2435). The plan names it; --apply makes it.
        # An archived project that matches comes back instead (GRPH-2500): `--undo
        # --delete-project` archived it, and its id and tag are still its own. A live match
        # never reaches here — resolve_project only reads live projects, so it wins.
        try:
            back = setup_mod.archived_match(client, repo)
        except (Unreachable, Refused):
            back = None
        if back is not None:
            project, how = back
            target = {"action": "unarchive", "id": project, "how": how}
        else:
            create = {"action": "create", "name": exc.name, "repo_url": exc.repo_url}
            # The other answer (GRPH-2689): an existing project this repository could join
            # instead. Readable ones; the server refuses one you cannot write when `--apply`
            # patches it. Only said when there is one to say.
            joinable = _readable_ids(client)
            if joinable:
                create["could_join"] = joinable
            project, how, target = "", "will be created", create
    return project, how, create, target


def _readable_ids(client) -> list[str]:
    try:
        rows = client.call("GET", "/api/projects")
    except (Unreachable, Refused, NoSession):
        return []
    return sorted(str(r.get("id")) for r in (rows if isinstance(rows, list) else [])
                  if isinstance(r, dict) and r.get("id"))


def _adopt_add_repo_target(client, repo: Path, project: str) -> dict | None:
    """`--project P` in a checkout NO project lists by remote: "add to project P" (GRPH-2689).

    None — plain "use" — when the checkout has no remote (nothing to add), when P already
    lists it, or when another project does (adding it to P too would make the remote resolve
    to two projects, which every resolver refuses). The plan names the repository; `--apply`
    appends it; `--undo` removes it again."""
    remotes = setup_mod.git_remotes(repo)
    if not remotes:
        return None
    try:
        rows = client.call("GET", "/api/projects")
    except (Unreachable, Refused, NoSession):
        return None
    rows = [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
    if any(setup_mod._remote_hit(r, remotes) for r in rows):
        return None
    if not any(str(r.get("id") or "") == project for r in rows):
        return None
    return {"action": "add_repo", "id": project, "how": "named", "repo_url": remotes[0]}


def _adopt_pack(client):
    """The pack's paths, to name each one that holds the repo's own file (GRPH-2414)."""
    try:
        return client.call("GET", "/api/playbooks")
    except (Unreachable, Refused, NoSession):
        return None


def _adopt_apply(args, repo: Path, client, url: str, project: str, how: str, create,
                 target: dict, pack, install: bool, batch: dict | None = None
                 ) -> tuple[int, dict, "output_mod.Output | None"]:
    """The apply of one checkout, inside its OWN manifest: `(exit code, document, human)`.
    Nothing is printed to stdout here; a stop is said on stderr. `batch` is `gban adopt --all`'s
    shared state: the machine-wide services (supervisor, harness bridge) run in the first
    checkout that reaches the services step, and are recorded in that one's manifest only."""
    planned = adopt_mod.plan(repo, args.scope, pack=pack, project=target)
    try:
        manifest = adopt_mod.begin(repo, url, project, planned)
    except adopt_mod.Refused as exc:
        _refuse(args, str(exc), "fix what it names, then run the same command again",
                result=f"{PROG} adopt of {repo} changed nothing.")
        return EXIT_REFUSED, {"ok": False, "applied": False, "project": project or None,
                              "error": str(exc)}, None
    step, code, made, done = "gitignore", 0, {}, ["manifest"]
    run, trial = None, None
    with adopt_mod.activate(manifest):
        try:
            if create:
                # Before the credential step: the key is minted in the project made here.
                step = adopt_mod.PROJECT_STEP
                project = setup_mod.create_project(client, create["name"], create["repo_url"])
                done.append(step)
                step = "gitignore"
            elif target.get("action") == "add_repo":
                # Joined, not made (GRPH-2689): the repository goes on the project's list
                # before the credential step, which reuses that project's key.
                step = adopt_mod.PROJECT_STEP
                setup_mod.add_repo(client, project, target["repo_url"])
                done.append(step)
                step = "gitignore"
            elif target.get("action") == "unarchive":
                # Brought back, not made again (GRPH-2500): the same id and tag.
                step = adopt_mod.PROJECT_STEP
                setup_mod.unarchive_project(client, project)
                manifest.data["project_unarchived"] = {"id": project, "at": adopt_mod._iso()}
                manifest.save()
                done.append(step)
                step = "gitignore"
            # What the level step may apply, previewed before the rules import writes anything:
            # the trial applies it only if the real run still says the same (GRPH-2438). On a
            # terminal the person sees exactly the preview that is passed as `expect`.
            shown = _adopt_preview(client, project, repo)
            if shown.get("state") != "unknown" and sys.stderr.isatty():
                out_mod.progress(
                    f"{PROG}: rules previewed for {project}: {_preview_words(shown)}"
                    + (f" — {_governed_words(shown)}; the adopt will not change them"
                       if shown.get("governed") else ""))
            # The manifest folder is gitignored first, before a key or a copy of one is added.
            lines = gitignore_mod.ensure(repo)
            done.append(step)
            step = "setup"  # the credential, the harness entries, the skills, the grant
            got, code, made = setup_mod.run(client, url, project, repo, scope=args.scope,
                                            install=install, permissions=not args.no_permissions,
                                            supervise=False)
            lines += got
            if code:
                raise RuntimeError("; ".join(l["detail"] for l in got
                                             if l["status"] == doctor_mod.FAIL) or "setup failed")
            done.append(step)
            step = "playbook pack"
            polled = playbooks.poll(url, repo, force=True, project=project)
            if polled.get("failed"):
                raise RuntimeError(polled.get("note") or "the pack could not be read")
            if polled.get("note"):
                lines.append(doctor_mod._line("local", doctor_mod.PASS, "agent files",
                                              polled["note"]))
            done.append(step)
            step = "services"
            if batch is not None and batch.get("machine"):
                # Machine-wide, so once per batch (GRPH-2502): the checkout that ran them
                # holds them in its manifest.
                lines.append(doctor_mod._line(
                    "local", doctor_mod.PASS, "supervisor and harness bridge",
                    f"set up once for this batch, by the adopt of {batch['machine']}"))
            else:
                lines += setup_mod.supervisor(install)
                bridge = setup_mod.harness_step(url, install=install)
                lines += bridge
                if any(l["status"] == doctor_mod.FAIL for l in bridge):
                    raise RuntimeError("; ".join(l["detail"] for l in bridge
                                                 if l["status"] == doctor_mod.FAIL))
                if batch is not None:
                    batch["machine"] = str(repo)
            lines += setup_mod.codemap_step(url, project, repo, install)
            done.append(step)
            step = "rules import"
            run = client.call("POST", f"/api/projects/{project}/rules/import-runs/scan",
                              rules_mod.import_body(repo))
            lines.append(doctor_mod._line(
                "ledger", doctor_mod.UNKNOWN if rules_mod.failed(run) else doctor_mod.PASS,
                "rules import", f"run {run.get('id')} at {str(run.get('commit'))[:12]}: "
                f"{len(run.get('findings') or [])} findings"
                + (" (not clean: a source went unread or a finding was refused)"
                   if rules_mod.failed(run) else "")))
            done.append(step)
            step = "level"
            if shown.get("state") == "unknown":
                # Nothing was shown, so nothing is applied: a rule the person was not shown
                # never is. The rest of the adopt stands.
                trial = {"applied": False, "drift": False, "skipped": True,
                         "reason": f"the preview failed: {shown.get('reason')}"}
                lines.append(doctor_mod._line(
                    "ledger", doctor_mod.UNKNOWN, "rules",
                    f"no level applied — {trial['reason']}. Apply one from import run "
                    f"{run.get('id')} on the web Rules page"))
            else:
                trial = client.call("POST", f"/api/projects/{project}/rules/adopt-trial",
                                    {"run_id": run.get("id"), "expect": shown["expect"]})
            if trial.get("drift"):
                lines.append(doctor_mod._line(
                    "ledger", doctor_mod.UNKNOWN, "rules",
                    "no level applied — the repo's rules changed between the preview and the "
                    f"apply: previewed {_expect_words(trial.get('previewed'))}, now "
                    f"{_expect_words(trial.get('now'))}. Every other step stays applied; apply "
                    f"the new level from import run {run.get('id')} on the web Rules page"))
            elif trial.get("governed"):
                # GRPH-2439: the project already has rules in force; the trial changed none.
                lines.append(doctor_mod._line(
                    "ledger", doctor_mod.PASS, "rules", _governed_words(trial)
                    + "; the adopt did not change them"
                    + (". It would have set: " + "; ".join(_would_words(trial["would"]))
                       if trial.get("would") else "")))
            elif not trial.get("skipped"):
                lines.append(doctor_mod._line(
                    "ledger", doctor_mod.PASS, "rules",
                    (f"level {trial['level']} applied, " if trial.get("level") else
                     f"no level ({trial.get('reason') or 'none recommended'}), ")
                    + f"{len(trial.get('observing') or [])} rules observing"
                    + (f", {len(trial.get('custom_rules') or [])} custom rules observing"
                       if trial.get("custom_rules") else "")
                    + " — nothing the adopt applied blocks a claim, a review or a merge"))
            done.append(step)
        except Exception as exc:
            # Stop here, and record what was written so far: `--undo` reverses a partial
            # apply the same way as a complete one.
            manifest.settle("stopped", step=step, why=f"{type(exc).__name__}: {exc}")
            output_mod.emit(_adopt_stopped(step, exc, done, manifest.path,
                                           _adopt_command(args, "--apply")), sys.stderr)
            return 1, {"ok": False, "applied": False, "project": project or None,
                       "stopped_at": step, "done": done, "error": str(exc),
                       "manifest": str(manifest.path), "undo": f"{PROG} adopt --undo"}, None
        manifest.finish()
    lines.append(doctor_mod._line("config", doctor_mod.PASS, "manifest", str(manifest.path)))
    if not args.no_report:
        lines += machine_mod.send(url, project, lines, repo=repo)
    unarchived = target.get("action") == "unarchive"
    joined = target.get("repo_url") if target.get("action") == "add_repo" else None
    human = _checks_output(f"{PROG}: adopted {repo} onto {_project_label(args, project)}.",
                           lines)
    human.details[:0] = [
        output_mod.Detail("server", url),
        output_mod.Detail("project", (
            f"{_project_label(args, project)} — "
            f"{'created by this adopt' if create else how}"
            + (" — unarchived by this adopt, same id and tag" if unarchived else "")
            + (f" — repository {joined} added to it by this adopt" if joined else "")))]
    human.details.append(output_mod.Detail(
        "Changes", f"everything changed is in {manifest.path}"))
    human.next.append(_step(f"{PROG} adopt --undo", "puts it back"))
    return code, {"lines": lines, "ok": code == 0, "applied": True, "project": project,
                  "project_created": bool(create), "project_unarchived": unarchived,
                  "repo_added": joined,
                  "server": url, "project_how": "created by this adopt" if create else how,
                  "manifest": str(manifest.path), "done": done,
                  "import_run": (run or {}).get("id"), "rules": trial, **made}, human


def _adopt_command(args, *flags: str, project: str | None = None) -> str:
    """`gban adopt` as this run was typed, with `flags` added: a command the plan prints has
    to do what the plan said, so it carries every option that decides it (GRPH-3094).

    Carried: `--server` and `--project` when the FLAG was typed (a value from the environment
    or the settings file is still there for the next run), a `--scope` that is not the
    default, and `--no-install`, `--no-permissions`, `--no-report`. `project` names another
    project instead of the typed one. Not carried: `--json`, `--yes`, `--verbose`, `--all`
    and `--apply` — each is one run's own, and the caller adds the ones it means. Every word
    is shell-quoted, so the line runs as printed."""
    words = [PROG, "adopt"]
    server = getattr(args, "server", None)
    if server:
        words += ["--server", str(server)]
    if project is None and _project_flag(args):
        project = str(args.project)
    if project:
        words += ["--project", project]
    scope = getattr(args, "scope", None)
    if scope and scope != "user":
        words += ["--scope", str(scope)]
    words += [flag for flag, dest in (("--no-install", "no_install"),
                                      ("--no-permissions", "no_permissions"),
                                      ("--no-report", "no_report")) if getattr(args, dest, False)]
    return " ".join(shlex.quote(w) for w in [*words, *flags])


def _adopt_stopped(step: str, exc: Exception, done: list[str], manifest_path,
                   again_cmd: str = "") -> "output_mod.Output":
    """An apply that stopped partway, in the shared layout: the step it stopped at first,
    what was already done, and the commands to put it back or to start again. `again_cmd` is
    the apply as this run was typed (`_adopt_command`), so starting again adopts onto the
    same project with the same options."""
    undo = output_mod.Step(f"{PROG} adopt --undo", "put back what the adopt changed so far")
    again = output_mod.Step(again_cmd or f"{PROG} adopt --apply",
                            "adopt again once the cause is fixed (after the undo)")
    return output_mod.Output(
        result=f"{PROG} adopt stopped at step `{step}`: {exc}",
        problems=[output_mod.Problem(
            f"the adopt did not finish; what it changed before `{step}` is recorded in "
            f"{manifest_path}", (undo, again))],
        details=[output_mod.Detail("Already done", ", ".join(done) or "nothing"),
                 output_mod.Detail("Manifest", str(manifest_path))])


def _adopt_guided(args) -> bool:
    """Whether `gban adopt` asks its questions (GRPH-2436): with --yes (every answer yes), or
    on a terminal — stdin and stdout both — unless --json was asked for, which never prompts."""
    if getattr(args, "yes", False):
        return True
    if args.as_json:
        return False
    return _terminal()


def _terminal() -> bool:
    """stdin and stdout both on a terminal: a person is there to answer and to read."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _adopt_ask(args, question: str, default: bool = False) -> bool:
    """One [y/N] question on stderr; --yes answers it. Anything but y/yes is no — and an empty
    answer is `default` ([Y/n] questions pass True)."""
    if getattr(args, "yes", False):
        out_mod.progress(f"{PROG}: {question}yes (--yes)")
        return True
    out_mod.ask(f"{PROG}: {question}")
    try:
        answer = input("")
    except (EOFError, KeyboardInterrupt):
        out_mod.progress("")
        return False
    answer = answer.strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def _adopt_port_refusal(reason: str) -> str:
    """A port refusal as `gban adopt` prints it: `gban adopt` has no port flags, so it names
    the `gban server install` that has them, then the adopt again (GRPH-2693)."""
    return (f"{PROG}: {reason} Free it, or run `{PROG} server install --web-port <port> "
            f"--api-port <port> --https-port <port>` and then `{PROG} adopt` again.")


def _adopt_choose_ports(args, opts) -> str | None:
    """Move each default port something else holds to the next free one, asking once per port
    ([Y/n]; --yes takes the offer). Returns None when the ports are settled, else the refusal
    to print. A re-run whose env file already names its ports keeps them: the install checks
    those itself."""
    if server_mod.will_read_ports_from_env():
        return None
    keys = {label: key for label, key, _flag in server_mod.PORT_ROLES}
    ports = {key: getattr(opts, key) for key in keys.values()}
    for label, port, _flag, holder in server_mod.taken_ports(
            opts.web_port, opts.api_port, opts.lan, opts.https_port):
        held = (f"Port taken: the {label} port {port} is held by "
                f"{holder or 'another program'}.")
        offer = server_mod.free_port(port, opts.lan, avoid=set(ports.values()))
        if offer is None:
            return _adopt_port_refusal(f"{held} No free port was found near it.")
        if not _adopt_ask(args, f"Port {port} is held by {holder or 'another program'}. "
                          f"Use {offer} instead for the {label} port? [Y/n] ", default=True):
            return _adopt_port_refusal(held)
        ports[keys[label]] = offer
        setattr(opts, keys[label], offer)
    return None


def _adopt_server(args, guided: bool) -> tuple[str | None, int]:
    """The server step: the configured URL; else, guided, the one `gban server install` set up
    here; else, guided, an offer to install one in-process. (None, exit code) means stop with
    nothing of the adopt written. A configured server is never replaced: an unreachable one
    stops at sign-in with its URL and the reason."""
    url = config.resolve(args.server, config.URL_ENV, "url")
    if url:
        return url, 0
    if not guided:
        return _server(args), 0  # the plain refusal, as before
    local = server_mod.installed_url()
    if local:
        out_mod.progress(f"{PROG}: no server configured; using the one installed on this "
                         f"computer at {local}")
        return local, 0
    out_mod.progress(f"{PROG}: no server is configured (no --server, no stored URL) and none "
                     "is installed on this computer")
    if not _adopt_ask(args, "Install a Graphban server on this computer now? [y/N] "):
        out_mod.say(f"{PROG}: nothing was installed and nothing written.",
                    details=[output_mod.Detail(
                        "A server you already run", "adopt uses it when you name it with --server")],
                    next=[_step(f"{PROG} server install", "install one here")],
                    stream=sys.stderr)
        return None, 0
    opts = server_mod.Options()
    def stopped(why: str) -> None:
        out_mod.fail(
            f"{PROG}: adopt stopped: the server install did not finish, and the adopt wrote "
            "nothing.", why,
            _step(f"{PROG} adopt", "again: the install resumes at its unfinished step"))

    try:
        refused = _adopt_choose_ports(args, opts)
        if refused:
            stopped(refused)
            return None, 2
        # P110's own install, prompts and waits included; it hands nothing back to adopt.
        res = server_mod.install(opts, say=_server_say, hand_off=False)
    except server_mod.PortTaken as exc:
        reason = (f"Port taken: the {exc.label} port {exc.port} is held by "
                  f"{exc.holder or 'another program'}.")
        stopped(_adopt_port_refusal(reason))
        return None, exc.code or 1
    except server_mod.Stop as exc:
        stopped(str(exc))
        return None, exc.code or 1
    except Exception as exc:  # a crash inside the install: the same stop, with its words
        stopped(f"the install failed: {type(exc).__name__}: {exc}")
        return None, 1
    out_mod.emit(server_mod.summary(res, opts, next_step=False), sys.stderr)
    if res.code:
        stopped("the install reported a failed step")
        return None, res.code
    return res.web_url, 0


def _adopt_client(args, url: str, guided: bool) -> tuple[object | None, int]:
    """The sign-in step: the stored session; else, guided, the `gban login --pair` flow.
    (None, exit code) when the server is unreachable or the pairing was not approved — nothing
    of the adopt is written then."""
    try:
        return authenticated(url, act="adopt"), 0
    except NoSession:
        if not guided:
            raise
    except Unreachable as exc:
        out_mod.fail(
            f"{PROG}: adopt stopped and changed nothing.",
            f"the server at {url} is not reachable ({exc}). It does not install a second "
            "server over a configured one",
            _step(f"{PROG} doctor", "check the server address and your connection"))
        return None, EXIT_UNREACHABLE
    out_mod.progress(f"{PROG}: this computer is not signed in to {url}; pairing it now")
    got = _pair_wait(url)
    if got is None or not got.get("refresh_token"):
        out_mod.fail(f"{PROG}: adopt stopped: the sign-in was not approved; nothing was written",
                     "nobody approved the pairing code",
                     _step(f"{PROG} adopt", "pair again"))
        return None, EXIT_REFUSED
    config.save_session(got["refresh_token"], user=got.get("email") or "")
    config.save_settings(url=url)
    return authenticated(url, act="adopt"), 0


def _adopt_dry_run(args, repo: Path, client, project: str, how: str, url: str, create,
                   target: dict, pack, install: bool) -> int:
    """`gban adopt` without --apply: the plan, read only."""
    # Read only, both of them: the plan changes no server state (GRPH-2416).
    if create:
        recommendation = {"level": None, "state": "after_create",
                          "reason": "previewed once the project exists — --apply creates "
                          "it, previews the repo's rules against it, and applies only what "
                          "that preview names", "tightenings": [], "kept_outside": []}
    elif target.get("action") == "unarchive":
        # Nothing is asked of an archived project before it is back (GRPH-2500).
        recommendation = {"level": None, "state": "after_create",
                          "reason": "previewed once the project is unarchived — --apply "
                          "unarchives it, previews the repo's rules against it, and applies "
                          "only what that preview names", "tightenings": [],
                          "kept_outside": []}
    else:
        # The scan --apply runs, previewed: nothing is written on the server, and a repo
        # with no import run still gets a level (GRPH-2438).
        recommendation = _adopt_preview(client, project, repo)
    planned = adopt_mod.plan(repo, args.scope, pack=pack,
                             services=setup_mod.services_plan(url, repo, install),
                             recommendation=recommendation, project=target)
    _out({"ok": True, "applied": False, "project": project or None, "plan": planned,
          "server": url, "project_how": how},
         _adopt_plan_text(args, repo, project, url, planned),
         args.as_json)
    return 0


def _adopt_plan_text(args, repo: Path, project: str, url: str,
                     planned: dict) -> "output_mod.Output":
    """The plan a person reads: the short summary, or with `--verbose` every file as well."""
    shown = _project_label(args, project)
    if getattr(args, "verbose", False):
        full = _text_output("\n".join(_adopt_plan_lines(
            repo, project, url, planned, verbose=True, shown=shown)))
        full.problems = _adopt_plan_problems(planned, args)
        full.next = [_step(_adopt_command(args, "--apply"), "make these changes")]
        return full
    return _adopt_plan_summary(repo, project, url, planned, shown, args)


def _adopt_rules_words(rec: dict) -> str:
    if rec.get("governed"):
        return f"{_governed_words(rec)}; the adopt will not change them"
    level = rec.get("level")
    if rec.get("state") == "unknown":
        return f"unknown — {rec.get('reason') or 'the preview failed'}"
    if rec.get("state") == "after_create":
        return "previewed once the project exists"
    if level:
        return f"level {level.get('title') or level['profile']}, applied observing"
    return f"no level yet — {rec.get('reason') or 'no recommendation'}"


def _adopt_plan_summary(repo: Path, project: str, url: str, planned: dict,
                        shown: str, args) -> "output_mod.Output":
    """`gban adopt` without --apply, summarised by group: which project, then what changes in
    the repository, in home config and in services (GRPH-3094). Short by construction: the
    longest lists are counts, and `--verbose` lists each file.

    Every command it prints is built from this run's own options (`_adopt_command`), so the
    printed `--apply` does what this plan says. Next is the run order: look at every file
    first if wanted, then apply. Another project to join is a different plan, not a step of
    this one, so it is said before the details with its own command."""
    target = planned.get("project") or {}
    action = target.get("action")
    if action == "create":
        which = f"a new project {target['name']} will be created"
    elif action == "add_repo":
        which = f"project {shown} will be used, and this repository added to it"
    elif action == "unarchive":
        which = f"project {shown} will be brought back from the archive and used"
    else:
        which = f"project {shown} will be used"
    files = planned["repo_files"]
    new = sum(1 for f in files if f["state"] == "new")
    kept = planned["kept"]
    D = output_mod.Detail
    details = [
        D("Server", url),
        D("Repository", f"{len(files)} files ({new} new, {len(files) - new} edited)"
          + (f", {len(planned['gitignore_lines'])} .gitignore lines"
             if planned["gitignore_lines"] else "")
          + (f"; {len(kept)} of yours left as they are" if kept else "")),
        D("Home config", f"{len(planned['home_entries'])} entries added or replaced"),
        D("Services", ", ".join(f"{s['name']} ({s['action']})" for s in planned["services"])
          or "none"),
        D("Rules", _adopt_rules_words(planned.get("recommendation") or {})),
        D("Stays outside Graphban", f"{len(planned['outside'])} items"),
    ]
    steps = [output_mod.Step(_adopt_command(args, "--verbose"),
                             "optional: list every file it will change"),
             output_mod.Step(_adopt_command(args, "--apply"), "make these changes")]
    return output_mod.Output(
        result=f"Adopt {repo}: {which}. Nothing is written until --apply.",
        problems=_adopt_plan_problems(planned, args), details=details, next=steps)


def _adopt_clash_words(entry: dict) -> str:
    """A home entry another repo uses, which the adopt takes over (GRPH-2442)."""
    clash = entry["replaces"]
    who = "Grok" if entry.get("harness") == "grok" else "Codex"
    other = clash.get("project") or clash.get("repo") or "another repo"
    return (f"replaces the entry {other} uses"
            + (f" ({clash['repo']})" if clash.get("repo") and clash.get("project") else "")
            + f"; that repo's {who} will point here until it is re-adopted")


#: A default plan names this many of the projects the repository could join; the rest are
#: counted (PRD-151: a line of sixty project ids is not read).
JOINABLE_SHOWN = 3


def _adopt_plan_problems(planned: dict, args) -> list:
    """Every warning and unknown the full plan carries, as problems the default plan puts
    before its details: a summary never hides what the person should know before --apply.

    First the one choice that outlasts an undo: a project that would be made although others
    could take the repository. It comes with the plan for the other answer, a command of its
    own and not a step after the apply."""
    P, S = output_mod.Problem, output_mod.Step
    problems, named = [], set()
    target = planned.get("project") or {}
    joinable = [str(c) for c in target.get("could_join") or []]
    if target.get("action") == "create" and joinable:
        more = len(joinable) - JOINABLE_SHOWN
        # An id is a slug; one that is not is never put in a command a person copies.
        first = next((c for c in joinable if re.fullmatch(r"[\w.-]+", c)), "")
        problems.append(P(
            f"no project lists this repository, so a new one named {target['name']} will be "
            "created. It could join an existing project instead: "
            + ", ".join(joinable[:JOINABLE_SHOWN])
            + (f" and {more} more, which --verbose lists" if more > 0 else ""),
            S(_adopt_command(args, project=first),
              f"plan adding this repository to {first} instead of making a project")
            if first else "plan again with --project and the id of the project to join"))
    for e in planned["home_entries"]:
        if e.get("replaces") and e["config"] not in named:
            named.add(e["config"])
            problems.append(P(f"{e['config']}: {_adopt_clash_words(e)}",
                              "run the adopt again in that repo when it should have its "
                              "entry back"))
    rec = planned.get("recommendation") or {}
    if rec.get("state") == "unknown" and not rec.get("governed"):
        problems.append(P(f"rules: unknown — {rec.get('reason') or 'the preview failed'}",
                          S(_adopt_command(args), "plan again once the cause is fixed")))
    if not planned["pack_read"]:
        problems.append(P("pack paths: unknown: the server's pack could not be read, so it is "
                          "not known which of your files the pack leaves as they are",
                          S(f"{PROG} doctor", "check the server and its pack")))
    for d in planned["detected"]:
        if not d["head"]:
            problems.append(P(f"{d['path']} is in the working tree only, so the rules import "
                              "cannot cite it", "commit it before --apply"))
    return problems


def _adopt_preview(client, project: str, repo: Path) -> dict:
    """The server's preview of the rules import (`POST .../import-runs/preview`): the level and
    tightenings `--apply` would apply, nothing written (GRPH-2438). A refusal or a failure is
    `state: unknown` with the reason — in the server's own words when it refused — never a
    silent "none"."""
    unknown = {"level": None, "state": "unknown", "tightenings": [], "kept_outside": []}
    try:
        rec = client.call("POST", f"/api/projects/{project}/rules/import-runs/preview",
                          rules_mod.import_body(repo))
    except Refused as exc:
        return {**unknown, "reason": exc.detail + (f" — {exc.hint}" if exc.hint else "")}
    except (Unreachable, NoSession, rules_mod.Unreadable) as exc:
        return {**unknown, "reason": str(exc)}
    if not isinstance(rec, dict):
        return {**unknown, "reason": "the server's preview was not an object"}
    return {**rec, "state": "previewed",
            "expect": rec.get("expect") or adopt_mod.expect_of(rec)}


def _expect_words(expect: dict | None) -> str:
    e = expect if isinstance(expect, dict) else {}
    t = e.get("tightenings") or []
    return (f"level {e.get('profile') or 'none'}"
            + (" + " + ", ".join(f"{x.get('rule_id')} {x.get('params') or ''}".rstrip()
                                 for x in t) if t else ""))


def _preview_words(rec: dict) -> str:
    return _expect_words(rec.get("expect"))


def _governed_words(rec: dict) -> str:
    n = len(rec.get("in_force") or [])
    return (f"this project already has rules in force ({n} rule{'s' if n != 1 else ''}"
            + (": " + ", ".join(rec["in_force"]) if rec.get("in_force") else "") + ")")


def _would_words(would: list[dict]) -> list[str]:
    """Each rule a governed trial would have set, and the change (GRPH-2439)."""
    out = []
    for w in would or []:
        now, to = w.get("now"), w.get("trial") or {}
        was = ("new custom rule" if now is None else
               f"{'on' if now.get('on') else 'off'}"
               + (f", {now['state']}" if now.get("on") and now.get("state") else "")
               + (f" {now['params']}" if now.get("params") else ""))
        out.append(f"{w.get('rule_id')}: {was} -> on, observing"
                   + (f" {to['params']}" if to.get("params") else ""))
    return out


def _adopt_plan_lines(repo: Path, project: str, url: str, planned: dict,
                      verbose: bool = False, shown: str = "") -> list[str]:
    """`gban adopt` without --apply: every item --apply would touch, and what stays outside.
    The first lines name the server, the project and how it was matched (GRPH-2442); the
    skills are one line unless `verbose`. `shown` is the project as a person reads it, id and
    tag (GRPH-3047); `project` when not given."""
    target = planned.get("project") or {}
    shown = shown or project
    if target.get("action") == "create":
        human = [f"{PROG}: adopt {repo} onto a new project at {url} — dry run, nothing written",
                 f"     server: {url}",
                 f"     project: create {target['name']}"
                 + (f" (repo_url {target['repo_url']})" if target.get("repo_url") else
                    " (no git remote, so no repo_url)")
                 + " — will be created: no project here matches this directory; a name taken by a project "
                 "you cannot read stops the apply (name one with --project). "
                 "undoing the adopt asks on a terminal whether to archive it (default no)"]
        if target.get("could_join"):
            human.append("     existing projects it could join instead, named with --project: "
                         + ", ".join(target["could_join"]))
    elif target.get("action") == "add_repo":
        human = [f"{PROG}: adopt {repo} onto {shown} at {url} — dry run, nothing written",
                 f"     server: {url}",
                 f"     project: add to project {shown} — named; no project lists "
                 f"{target['repo_url']}, so `--apply` appends it to {project}'s repositories "
                 "(no new project, no new key); undoing the adopt removes it again"]
    elif target.get("action") == "unarchive":
        human = [f"{PROG}: adopt {repo} onto {shown} at {url} — dry run, nothing written",
                 f"     server: {url}",
                 f"     project: unarchive {project} — {target.get('how')}: `--apply` brings "
                 "it back with the same id and tag; no new project is made"]
    else:
        human = [f"{PROG}: adopt {repo} onto {shown} at {url} — dry run, nothing written",
                 f"     server: {url}",
                 f"     project: {shown} — {target.get('how') or 'named'}"]
    rec = planned.get("recommendation") or {}
    if rec.get("governed"):
        # Said up front (GRPH-2439): a trial never changes the rules of a governed project.
        human.append(f"     rules: {_governed_words(rec)}; the adopt will not change them")
    human.append("     repo files (snapshotted in the manifest before any change):")
    skills = planned.get("skills") or {}
    human += [f"       {f['path']}  ({f['state']})" for f in planned["repo_files"]
              if verbose or not f.get("skill")]
    if skills.get("files") and not verbose:
        human.append(f"       {adopt_mod.skills_line(skills)} — --verbose lists each file")
    human += [f"       .gitignore + {line}" for line in planned["gitignore_lines"]]
    human.append("     home-config entries added or replaced:")
    # An entry another repo uses is said once, as a problem (`_adopt_plan_problems`).
    human += [f"       {e['config']}: {'.'.join(e['key'])} ({e['action']})"
              for e in planned["home_entries"]]
    if not planned["home_entries"]:
        human.append("       none")
    human.append("     services:")
    human += [f"       {s['name']}: {s['action']} — {s['detail']}" for s in planned["services"]]
    human.append("     the repo's own agent and quality config (the rules import reads it):")
    human += [f"       {d['path']}" + ("" if d["head"] else "  (working tree only: "
                                                              "commit it to be cited)")
              for d in planned["detected"]] or ["       none found"]
    human.append("     pack paths left as they are:")
    human += [f"       {k['path']}  kept: yours — leaves off {k['leaves_off']}"
              for k in planned["kept"]] or (
        ["       none"] if planned["pack_read"] else
        ["       unknown: the server's pack could not be read"])
    if rec.get("governed"):
        human.append("     rules: none applied — the project has rules in force, so the trial "
                     "only reports. It would have set:")
        human += [f"       {w}" for w in _would_words(rec.get("would"))] or ["       nothing"]
    else:
        human += _adopt_level_lines(rec)
    human.append("     stays outside Graphban:")
    human += [f"       {_undo_words(o)}" for o in planned["outside"]]
    human.append("     applied in this order: " + ", ".join(planned["steps"]))
    return human


def _adopt_level_lines(rec: dict) -> list[str]:
    """The plan's rules section on a project with no rules in force: what --apply applies."""
    level = rec.get("level")
    run = (f"from import run {rec['run_id']} at {str(rec.get('commit'))[:12]}"
           if rec.get("run_id") else f"previewed at {str(rec['commit'])[:12]}"
           if rec.get("commit") else "")
    human = ["     rules, all applied observing — nothing blocks a claim, a review or a "
             "merge (--apply previews again, runs the import at HEAD, and applies the "
             "level only if that run names what its preview showed):"]
    if rec.get("state") == "unknown":
        human.append(f"       rules: unknown — {rec.get('reason') or 'the preview failed'}")
    elif rec.get("state") == "after_create":
        human.append(f"       rules: previewed once the project exists — {rec.get('reason')}")
    elif level:
        human.append(f"       level: {level.get('title') or level['profile']} {run}".rstrip())
        human += [f"         {h['rule_id']} (the repo holds it)" for h in level.get("held") or []]
        human += [f"         {m['rule_id']} (new to the repo)" for m in level.get("missing") or []]
    else:
        human.append(f"       level: none yet — {rec.get('reason') or 'no recommendation'}")
    human += [f"       tightening: {t['rule_id']} {t.get('params') or ''}".rstrip()
              for t in rec.get("tightenings") or []]
    return human


def _confirm_project_archive(args, project: str, url: str) -> bool:
    """`--delete-project` archives (GRPH-2500): the project leaves the lists and refuses work,
    its id and tag stay its own, and `gban adopt` in this repo again unarchives it. A
    permanent delete — the data wiped, the id and tag free to be issued again — is an admin's
    act on the server, which this never calls."""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        out_mod.fail(f"{PROG} adopt --undo changed nothing.",
                     f"--delete-project archives {project} on {url}; it needs a confirmation",
                     "pass --yes to confirm without a terminal")
        return False
    out_mod.progress(
        f"{PROG}: --delete-project archives the project {project} on {url}: it leaves the "
        "project lists and refuses work, and keeps its items, PRDs, rules, history and tag. "
        f"`{PROG} adopt` here again brings it back.")
    try:
        answer = input(f"     type `{project}` to confirm: ")
    except EOFError:
        return False
    return answer.strip() == project


def _ask_archive_created(project: str) -> bool:
    """A project the adopt itself created: ask on a terminal, default no. Without one it is
    kept, as any other project is, unless `--delete-project --yes` was passed (GRPH-2437).
    Yes archives it — never a delete (GRPH-2500)."""
    if not sys.stdin.isatty():
        out_mod.say(f"{PROG}: project {project} is kept.",
                    next=[_step(f"{PROG} adopt --undo --delete-project --yes",
                                "archive it too")], stream=sys.stderr)
        return False
    out_mod.ask(f"     archive {project} as well? `{PROG} adopt` here again brings it back [y/N] ")
    try:
        answer = input("")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _undo_words(text: str) -> str:
    """What an undo does to the project, without its commands: `--json` carries `text` as it
    always was, and a person reads a command only on a line of its own."""
    return (text.replace(f"`{PROG} adopt --undo --delete-project`", "undoing with --delete-project")
            .replace(f"`{PROG} adopt` here again", "adopting here again"))


def _undo_project_fate(args, project: str, url: str, created: bool) -> str:
    """What the undo does with the server project, in words, before it asks anything."""
    if not project:
        return f"no project was created on {url}; nothing to keep or archive"
    back = f"; `{PROG} adopt` here again brings it back"
    if args.delete_project:
        return (f"project {project} on {url} is archived, after a confirmation{back}"
                if not args.yes else f"project {project} on {url} is archived (--yes){back}")
    if created:
        return (f"project {project} on {url} was created by this adopt; it is kept unless you "
                "say yes when asked (default no), or pass --delete-project, which archives it")
    return f"project {project} on {url} is kept, with its rules and history"


def _undo_preview_lines(repo: Path, manifest, shown: dict, fate: str, export: bool) -> list[str]:
    """`gban adopt --undo` without --apply: each thing the undo would do (GRPH-2441)."""
    human = [f"{PROG}: undo of the adopt of {repo} ({manifest.path}) would:"]
    if export:
        human.append("     first write the project's rules into AGENTS.md (else CLAUDE.md, "
                     "else a new AGENTS.md)")
    verbs = {"restore": "restore", "delete": "delete",
             "trim": "remove the adopt's lines from"}
    for f in shown["files"]:
        if f["action"] in verbs:
            human.append(f"     {verbs[f['action']]}: {f['path']}")
    for e in shown["entries"]:
        if e["action"] in ("restore", "remove"):
            human.append(f"     entry {e['action']}: {e['entry']}")
    for svc in shown["services"]:
        human.append(f"     uninstall: {svc['name']} ({svc['unit']})")
    cred = shown["credential"]
    if cred and cred["action"] == "revoke":
        human.append(f"     revoke: credential {cred['id']}")
    elif cred:
        human.append(f"     keep: credential {cred['id']} (reused, not minted by this adopt)")
    for f in shown["files"]:
        if f["action"] == "trim":
            human.append(f"     (.gitignore changed after the adopt: written "
                         f"{f['sha256_written']}, now {f['sha256_now']})")
        elif f["action"] == "leave":
            human.append(f"     LEAVE {f['path']}: written {f['sha256_written']}, now "
                         f"{f['sha256_now']} — changed since the adopt wrote it")
    for e in shown["entries"]:
        if e["action"] == "leave":
            human.append(f"     LEAVE {e['entry']}: written {e['sha256_written']}, now "
                         f"{e['sha256_now']} — changed since this adopt wrote it")
    human.append(f"     {fate}")
    human.append(f"     and remove the manifest folder {manifest.dir}")
    return human


def cmd_adopt_undo(args, repo: Path) -> int:
    """`gban adopt --undo`: reverse the newest adopt from its manifest (GRPH-P123)."""
    try:
        manifest = adopt_mod.load(repo)
    except (adopt_mod.NotAdopted, ValueError) as exc:
        return _refuse(args, str(exc), "run it in a repository that was adopted",
                       result=f"{PROG} adopt --undo changed nothing.")
    url, project = manifest.data.get("server") or "", manifest.data.get("project") or ""
    if args.delete_project and not project:
        # An apply that stopped before it created its project has none to archive.
        return _refuse(args, "this adopt names no project, so there is none to archive",
                       _step(f"{PROG} adopt --undo", "undo without --delete-project"))
    # A project this adopt made, and did not delete again (GRPH-2437): undo names it and, on
    # a terminal, asks whether it goes too.
    created = bool(manifest.data.get("project_created")) and bool(project)
    # The preview first, from the same decisions the undo acts on (GRPH-2441): without
    # --apply/--yes it is all that happens unless a person at a terminal says yes.
    shown = adopt_mod.preview(manifest)
    fate = _undo_project_fate(args, project, url, created)
    go = args.apply or args.yes
    if not go:
        # `fate` is in --json as it always was; the words a person reads carry no command.
        lines = _undo_preview_lines(
            repo, manifest, shown,
            _undo_words(fate), args.export)
        if args.as_json or not sys.stdin.isatty():
            human = _text_output("\n".join(lines))
            if not args.as_json:
                human.details.append(output_mod.Detail("Nothing", "nothing was changed"))
                human.next.append(_step(f"{PROG} adopt --undo --apply", "does it"))
            _out({"ok": True, "preview": True, "project": {"id": project or None, "server": url,
                                                          "created": created, "fate": fate},
                  **shown}, human if not args.as_json else None, args.as_json)
            return 0
        out_mod.emit(_text_output("\n".join(lines)), sys.stderr)
        out_mod.ask("     Undo these changes? [y/N] ")
        try:
            answer = input("")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            out_mod.say(f"{PROG}: not undone; nothing was changed", stream=sys.stderr)
            return 0
    # The server the adopt ran against, not whatever --server says now: the credential and
    # the project live there.
    client = authenticated(url, act="adopt --undo")
    if created:
        out_mod.progress(f"{PROG}: this adopt created the project {project} on {url}")
    if args.delete_project:
        archive = _confirm_project_archive(args, project, url)
        if not archive:
            out_mod.say(f"{PROG}: not confirmed; nothing was changed", stream=sys.stderr)
            return EXIT_REFUSED
    else:
        archive = created and _ask_archive_created(project)

    def revoke(key_id):
        try:
            client.call("DELETE", f"/api/api-keys/{key_id}")
        except Refused as exc:
            if exc.status != 404:
                raise

    def export():
        got = client.call("GET", f"/api/rules?project_id={project}")
        return adopt_mod.write_export(repo, adopt_mod.render_rules(project, got.get("rules") or []))

    def archive_project():
        # Archived, never deleted (GRPH-2500): a delete frees the id and tag for reuse, so
        # `TAG-1` could come to name another project's item. A permanent delete is an admin's
        # act on the server, not something an undo does.
        client.call("POST", f"/api/projects/{project}/archive",
                    {"reason": f"`{PROG} adopt --undo --delete-project` of {repo}"})

    # The project is archived inside the undo, before the manifest folder goes: the folder is
    # removed last, only when every step — this one too — succeeded (GRPH-2418).
    def unlink(pid, repo_url):
        setup_mod.remove_repo(client, pid, repo_url)

    result = adopt_mod.undo(manifest, revoke=revoke, export=export if args.export else None,
                            archive=archive_project if archive else None, unlink=unlink)
    result["project"] = {"id": project or None, "server": url, "created": created,
                         "archived": result.pop("project_archived")}
    ok = not result["failed"]
    human = [f"{PROG}: undid the adopt of {repo} ({manifest.path})" if ok else
             f"{PROG}: undo of {repo} did not finish ({manifest.path})"]
    if result["exported"]:
        human.append(f"     rules written to {result['exported']}")
    for key, label in (("restored", "restored"), ("deleted", "deleted"),
                       ("entries_restored", "entry restored"),
                       ("entries_removed", "entry removed")):
        human += [f"     {label}: {p}" for p in result[key]]
    for svc in result["services_removed"]:
        human.append(f"     uninstalled: {svc['name']}")
    cred = result["credential"] or {}
    if cred.get("revoked"):
        human.append(f"     credential {cred['id']} revoked")
    if result.get("repo_removed"):
        human.append(f"     repository {result['repo_removed']['repo_url']} removed from "
                     f"project {result['repo_removed']['project']}")
    for left in result["left"]:
        what = left.get("path") or left.get("entry")
        human.append(f"     LEFT {what}: written {left.get('sha256_written')}, now "
                     f"{left.get('sha256_now')} — {left['note']}")
    if project:
        human.append(f"     project {project} on {url} "
                     + ("archived; adopting here again brings it back"
                        if result["project"]["archived"] else
                        "kept, with its rules and history"))
    else:
        human.append(f"     no project was created on {url}")
    if result["manifest_removed"]:
        human.append(f"     manifest folder removed ({manifest.dir})")
    elif not any(f["step"] == "manifest folder" for f in result["failed"]):
        # What remains: the failed steps above, and the manifest that records the rest.
        human.append(f"     manifest kept: {result['manifest_kept']} — it still records "
                     "everything not yet put back")
    said = _text_output("\n".join(human))
    for f in result["failed"]:
        if f["step"] == "manifest folder":
            # Every other step finished and the manifest is marked undone; only the folder is left.
            said.problems.append(output_mod.Problem(
                f"FAILED {f['step']}: {f['error']}. The undo is complete, but its manifest "
                f"folder {manifest.dir} could not be removed", "delete it by hand"))
        else:
            said.problems.append(output_mod.Problem(
                f"FAILED {f['step']}: {f['error']}",
                _step(f"{PROG} adopt --undo", "again, once the failure is fixed")))
    _out({"ok": ok, **result}, said, args.as_json)
    return 0 if ok else 1


def cmd_swamp(args) -> int:
    """Wire this checkout to Swamp's Graphban adapter (GRPH-796).

    Mints a SECOND credential — the gate key — and puts it in the vault and nowhere else. The
    agent key `gban setup` writes into the MCP config must never carry `gate`: an agent that
    can attest its own completion turns the gate into theatre, and nothing errors when it does.
    """
    if args.act != "setup":
        return _refuse(args, f"`{PROG} swamp` has one act, setup.",
                       _step(f"{PROG} swamp setup", "wire this checkout to Swamp"))
    url = _server(args)
    client = authenticated(url, act="swamp setup")
    repo = Path.cwd()
    asked = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    try:
        project, how = _resolve_project(
            args, client, repo, asked, config.settings().get("project", ""))
    except setup_mod.Unresolved as exc:
        return _refuse(args, *_unresolved(args, exc))
    lines, code = swamp_mod.setup(client, url, project, repo,
                                  Path(args.adapter).expanduser(), init=not args.no_init,
                                  replace=args.replace)
    named = (f"{_project_label(args, project)} "
             f"({PROJECT_SOURCES['named'] if how == 'named' else how})")
    human = _checks_output(
        f"{PROG} swamp setup: {'wired' if code == 0 else 'did not finish for'} {named}.", lines)
    if code == 0:
        human.details.append(output_mod.Detail(
            "Gate key", "The gate key is in the vault and in no MCP config. Keep it that way: "
                        "an agent that can attest its own work is not gated."))
    _out({"lines": lines, "ok": code == 0, "project": project}, human, args.as_json)
    return code


def _key_projects(url: str, key: str) -> list[dict]:
    """The projects an API key can read, with their repositories, over MCP.

    `list_projects` does not say which repository a project owns, and `get_context` does, so
    each is asked: matching on the name alone could pick a project the remote contradicts.
    """
    call = codemap.mcp_caller(Client(url, api_key=key), "")
    rows = []
    for row in call("list_projects", {}).get("results") or []:
        ctx = call("get_context", {"project_id": row["id"]})
        rows.append({**row, "repo_url": ctx.get("repo_url")})
    return rows


def _no_key(args, *, note: str = "") -> int:
    if getattr(args, "project_unmatched", None):
        # A mistyped project has no stored key; minting one is not what fixes it (GRPH-3103).
        return _refuse(args, *_unmatched_project(*args.project_unmatched))
    return _refuse(args, f"no project-write API key. Set ${doctor_mod.SUPERVISOR_KEY_ENV} or "
                         f"${config.API_KEY_ENV}.{note}",
                   _step(f"{PROG} setup", "mint a key for this checkout"))


def _no_server(args) -> int:
    return _refuse(args, f"no server. Pass --server or set ${config.URL_ENV}.", NAME_A_SERVER)


def _project_line(args, project: str, how: str) -> None:
    out_mod.progress(f"{PROG}: project {_project_label(args, project)} ({how})")


def _writing_project(args, start: Path, url: str) -> tuple[str, str]:
    """`(project, how)` for a verb that WRITES what it read from the checkout at `start`
    (GRPH-2892): `code map`, its service, `stack map`, `scan`.

    A project named by flag or environment, else the one the checkout belongs to, by the rule
    `gban setup` uses. Unlike `_reading_project` there is no fall back to the default `gban
    login` stored: that is usually another repository's, and mapping onto it retires that
    project's nodes. Raises `setup.Unresolved` when the checkout names no project.

    The session lists the projects when there is one; an unattended box has only a key.
    """
    named = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    if named:
        return named, "named by --project or $" + config.PROJECT_ENV
    if not url:
        raise setup_mod.Unresolved("there is no server to ask which project this directory is")
    try:
        # The whole repository is mapped, so its top is the directory that decides.
        here = codemap_service.repo_toplevel(start)
    except codemap_service.Refused:
        here = start.resolve()
    stored = _stored_project()
    no_session = None
    if config.session().get("refresh_token"):
        try:
            return _resolve_project(args, authenticated(url), here, "", stored)
        except NoSession as exc:  # expired: a key may still answer
            no_session = exc
    key = ((os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
           or doctor_mod.resolve_supervisor_key("", start))
    if not key:
        raise setup_mod.Unresolved(
            f"no session{f' ({no_session})' if no_session else ''} and no API key to ask which "
            f"project this directory is. Name one with --project, or run `{PROG} login`")
    try:
        args.project_rows = _key_projects(url, key)
        return setup_mod.match_directory(args.project_rows, here, stored)
    except codemap.MapError as exc:
        raise setup_mod.Unresolved(f"could not list the projects this key can read: {exc}. "
                                   "Name one with --project") from exc


def cmd_code(args) -> int:
    """Build or refresh the code graph from HEAD (GRPH-1706)."""
    if args.act != "map":
        return _refuse(args, f"`{PROG} code` has one act, map.",
                       _step(f"{PROG} code map", "describe this checkout on the code graph"))
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    if getattr(args, "map_sub", None) == "service":
        return _code_map_service(args, start, url)
    if not url:
        return _no_server(args)
    try:
        project, how = _writing_project(args, start, url)
    except setup_mod.Unresolved as exc:
        return _refuse(args, str(exc), "name the project with --project")
    named = f"project {_project_label(args, project)} ({how})"
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args)
    if args.since:
        return _code_map_since(args, start, url, key, project, named)
    try:
        built = codemap.build(start)
        call = codemap.mcp_caller(Client(url, api_key=key), project)
        planned = codemap.plan(built, codemap.existing_map(call))
        details = [
            output_mod.Detail("HEAD", built["revision"]),
            output_mod.Detail("Plan", (
                f"{built['tracked']} tracked, {len(planned['nodes'])} to describe, "
                f"{planned['existing']} existing nodes, {planned['new']} new, "
                f"{planned['kept']} kept, "
                f"{len(planned['gone'])} gone, {len(planned['edges'])} edges")),
            output_mod.Detail("Symbols", codemap.symbol_line(planned["symbols"]))]
        if args.dry_run:
            out_mod.say(f"{PROG}: {named}: dry run, nothing written.", details=details,
                        stream=sys.stdout)
            return 0
        done = codemap.apply(call, built, planned)
    except codemap.MapError as exc:
        return _refuse(args, *_map_failed(args, exc),
                       result=f"{PROG} code map failed for {named}.")
    out_mod.say(f"{PROG}: {named}: described {done['nodes']} nodes and {done['edges']} edges at "
                f"{built['revision'][:12]}; marked {done['marked_stale']} stale.",
                details=details, stream=sys.stdout)
    return 0


def _code_map_service(args, start: Path, url: str) -> int:
    """`code map service install|status|uninstall|run` (GRPH-1821)."""
    svc = codemap_service
    try:
        if args.svc_act == "status":
            _status_say(svc.status_lines(start))
            return 0
        if args.svc_act == "uninstall":
            top = svc.repo_toplevel(start)
            removed = svc.uninstall(svc.service_id(top))
            out_mod.say(f"{PROG}: removed "
                        f"{', '.join(removed) if removed else 'nothing (not installed)'}.",
                        stream=sys.stdout)
            return 0
        top = svc.repo_toplevel(start)
        if args.svc_act == "install":
            kind = svc.host_kind()
            if svc.installed(svc.service_id(top), kind):
                _status_say(svc.status_lines(start, kind),
                            f"{PROG}: already installed for this repo; not adding another unit.")
                return 0
        try:
            project, how = _writing_project(args, start, url)
        except (setup_mod.Unresolved, Unreachable, Refused, NoSession) as exc:
            if args.svc_act == "run":
                # Nobody watches a unit: `service status` reads the log, so the refusal goes there.
                now = datetime.now()
                svc.append_log(svc.service_id(top), {
                    "outcome": "failed", "stage": "project", "reason": str(exc),
                    "ts": now.timestamp(), "at": now.isoformat(timespec="seconds")})
            if not isinstance(exc, setup_mod.Unresolved):
                raise
            return _refuse(args, str(exc), "name the project with --project")
        # stderr: `run` prints its record, one JSON line, on stdout.
        _project_line(args, project, how)
        key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
        if not key:
            key = doctor_mod.resolve_supervisor_key(project, start)
        if args.svc_act == "install":
            plan = svc.make_plan(start, url=url, project=project, hourly=args.hourly_at,
                                 nightly=args.nightly_at, kind=kind)
            for warning in svc.install(plan, key):
                out_mod.progress(f"{PROG}: warning: {warning}")
            out_mod.say(f"{PROG}: installed {plan.units[0]} (hourly at :{plan.hourly:02d}, "
                        f"nightly at {plan.nightly[0]:02d}:{plan.nightly[1]:02d}); key in "
                        f"{plan.env_file}.", stream=sys.stdout)
            return 0
        # run: what the unit executes. A failed run is a recorded outcome and exit 1.
        if not (url and key):
            return _refuse(args, "code map service run: no server or API key",
                           _step(f"{PROG} code map service install", "install the unit again"))
        nightly = svc.parse_nightly(args.nightly_at)
        call = codemap.mcp_caller(Client(url, api_key=key), project)
        rec = svc.record_run(svc.service_id(top), top, call, nightly,
                             stack_post=lambda r: stackmap.post_record(url, key, r),
                             project=project,
                             scan=lambda sha: scan_mod.run_scan(top, sha, call))
        out_mod.machine(json.dumps(rec, sort_keys=True))
        return 0 if rec["outcome"] == "ok" else 1
    except svc.Refused as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again",
                       result=f"{PROG} code map service stopped.")


def _status_say(lines: list[str], result: str = "") -> None:
    """`code map service status`: the first status line is the outcome, unless one is given."""
    rest = lines if result else lines[1:]
    out_mod.say(result or (lines[0] if lines else f"{PROG}: no status."),
                details=out_mod.rows(rest), stream=sys.stdout)


def _code_map_since(args, start: Path, url: str, key: str, project: str,
                    named: str) -> int:
    """`code map --since`: refresh from the pinned revision to origin's default branch (GRPH-1820)."""
    try:
        ref, target = codemap.default_target(start)
        call = codemap.mcp_caller(Client(url, api_key=key), project)
        # Reads the pin, not the map, and posts only what changed (GRPH-2177).
        result = codemap.refresh_since(start, call, target, dry_run=args.dry_run)
        if result["status"] == "current":
            out_mod.say(f"{PROG}: {named}: current at {target}.", stream=sys.stdout)
            return 0
        planned = result["planned"]
        if result["status"] == "full":
            built = result["built"]
            details = [
                output_mod.Detail("Full scan", f"{result['reason']}; fell back to a full scan "
                                               f"of {ref} {target}"),
                output_mod.Detail("Plan", (
                    f"target {target}: {built['tracked']} tracked, {len(planned['nodes'])} to "
                    f"describe, {len(planned['gone'])} gone, {len(planned['edges'])} edges")),
                output_mod.Detail("Symbols", codemap.symbol_line(planned["symbols"]))]
        else:
            c = planned["counts"]
            moved = (f"{planned['restamped']} re-stamped" if not planned.get("advance_from")
                     else "the rest advanced in one call")
            details = [output_mod.Detail("Plan", (
                f"target {target} (since {result['pinned'][:12]}): {c['added']} added, "
                f"{c['modified']} modified, {c['renamed']} renamed, {c['deleted']} deleted, "
                f"{planned['skipped']} skipped (binary), {len(planned['too_large'])} too large, "
                f"{moved}, {len(planned['gone'])} gone, {len(planned['edges'])} edges"))]
        if args.dry_run:
            out_mod.say(f"{PROG}: {named}: dry run, nothing written.", details=details,
                        stream=sys.stdout)
            return 0
        done = result["done"]
    except codemap.MapError as exc:
        return _refuse(args, *_map_failed(args, exc),
                       result=f"{PROG}: code map --since failed for {named}.")
    out_mod.say(f"{PROG}: {named}: described {done['nodes']} nodes and {done['edges']} edges at "
                f"{target[:12]}; marked {done['marked_stale']} stale.",
                details=details, stream=sys.stdout)
    return 0


def cmd_scan(args) -> int:
    """Run the installed scanners at a sha and record them (GRPH-1827)."""
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return _no_server(args)
    try:
        project, how = _writing_project(args, start, url)
        named = f"project {_project_label(args, project)} ({how}): "
    except setup_mod.Unresolved:
        # `scan.check_repo` compares the project with the checkout and refuses by naming both.
        project, named = _stored_project(), ""
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args)
    try:
        call = codemap.mcp_caller(Client(url, api_key=key), project)
        counts = scan_mod.run_scan(start, args.sha, call, dry_run=args.dry_run, timeout=args.timeout,
                                   project_named=_project_flag(args))
    except codemap.MapError as exc:
        return _refuse(args, *_map_failed(args, exc),
                       result=f"{PROG}: scan failed.")
    if "empty_reason" in counts:
        return _refuse(args, scan_mod.empty_reason_words(counts["empty_reason"]),
                       "install a scanner the reason names, then run the same command again",
                       result=f"{PROG}: scan planned nothing at {counts['sha']}.")
    if counts.get("dry_run"):
        out_mod.say(f"{PROG}: {named}dry run, nothing recorded at {counts['sha']}.",
                    stream=sys.stdout)
        return 0
    out_mod.say(f"{named}scans: {counts['recorded']} recorded, {counts['tool_missing']} tool_missing, "
                f"{counts['incomplete']} incomplete, {counts.get('failed', 0)} failed at "
                f"{counts['sha']}", stream=sys.stdout)
    return 0


def cmd_stack(args) -> int:
    """Build the app-topology record and, unless --dry-run, post it (GRPH-P55 §3).
    `export` downloads the current map (GRPH-3277). `snapshot` saves it (GRPH-3278)."""
    if args.act == "export":
        return cmd_stack_export(args)
    if args.act == "snapshot":
        return cmd_stack_snapshot(args)
    if args.act == "verify-specs":
        return cmd_stack_verify_specs(args)
    if args.act != "map":
        return _refuse(args, f"`{PROG} stack` has four acts, map, export, snapshot and verify-specs.",
                       _step(f"{PROG} stack map", "post this checkout's app map"))
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    project, unresolved = "", ""
    try:
        project, how = _writing_project(args, start, url)
        _project_line(args, project, how)
    except setup_mod.Unresolved as exc:
        unresolved = str(exc)
    except (Unreachable, Refused, NoSession) as exc:
        if not args.dry_run:  # a dry run needs no server
            raise
        unresolved = str(exc)
    try:
        record, warnings, coverage = stackmap.build_record(start, project_id=project)
    except stackmap.MapError as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again")
    for warning in warnings:
        out_mod.progress(f"{PROG}: {warning}")
    # Always. A three-node map that exits 0 is not a finished topology.
    out_mod.progress(f"{PROG}: {coverage}")
    text = stackmap.canonical(record)
    if args.dry_run:
        out_mod.machine(text, end="")
        if unresolved:
            out_mod.progress(f"{PROG}: the record names no project: {unresolved}")
        out_mod.say(f"{PROG}: dry run, nothing posted.", stream=sys.stderr)
        return 0
    if not project:
        return _refuse(args, f"`{PROG} stack map` needs a project to post: {unresolved}.",
                       f"pass --project, set ${config.PROJECT_ENV}, or add --dry-run to print "
                       "the record only")
    if not url:
        return _no_server(args)
    # The supervisor injects GBFLEET_API_KEY. resolve_supervisor_key does not read
    # it, so a seat that only has that variable would post with nothing.
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args, note=" The login session is not a key and is not sent.")
    # The record goes to stdout only after the server took it: a refused post must not
    # leave behind something that reads like a record that was sent (GRPH-1103).
    try:
        receipt = stackmap.post_record(url, key, record)
    except Refused as exc:
        try:
            reasons = json.loads(exc.detail)
        except ValueError:
            reasons = None
        if not isinstance(reasons, list):
            raise
        said = "; ".join(
            f"{r.get('path', '?')}: {r.get('reason', '')}" if isinstance(r, dict) else str(r)
            for r in reasons)
        return _refuse(args, said, "fix what the server names, then run the same command again",
                       result=f"{PROG}: the server refused the app map (HTTP {exc.status}).")
    receipt = receipt if isinstance(receipt, dict) else {}
    if receipt.get("coverage_posted") is False:
        # Stdout is what the server took, and an older server took it without coverage.
        text = stackmap.canonical({k: v for k, v in record.items() if k != "coverage"})
    out_mod.machine(text, end="")
    sha = str(receipt.get("mapped_sha") or record.get("mapped_sha") or "")[:7]
    said = [f"{k} {receipt[k]}" for k in ("mapped_at", "posted_by") if receipt.get(k)]
    details = []
    if receipt.get("coverage_posted") is False:
        details.append(output_mod.Detail(
            "Coverage", "this server does not store coverage yet; the coverage above was "
                        "not posted, so the Stack view cannot tell this map is partial"))
    out_mod.say(f"{PROG}: posted {receipt.get('project_id') or project} app map at {sha} to {url}"
                + (f" ({', '.join(said)})" if said else ""), details=details, stream=sys.stderr)
    return 0


def cmd_stack_export(args) -> int:
    """Download the current Stack map and print it (GRPH-3277)."""
    start = Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return _no_server(args)
    try:
        project, how = _writing_project(args, start, url)
        _project_line(args, project, how)
    except setup_mod.Unresolved as exc:
        return _refuse(args, f"`{PROG} stack export` needs a project: {exc}.",
                       "pass --project or set $" + config.PROJECT_ENV)
    except (Unreachable, Refused, NoSession) as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again")
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args, note=" The login session is not a key and is not sent.")
    fmt = getattr(args, "export_format", None) or "markdown"
    try:
        text = stackmap.fetch_export(url, key, project, fmt)
    except Refused as exc:
        return _refuse(args, str(exc.detail),
                       "fix what the server names, then run the same command again",
                       result=f"{PROG}: the server refused the stack export (HTTP {exc.status}).")
    except Unreachable as exc:
        return _refuse(args, str(exc), "start the server, then run the same command again")
    out_mod.machine(text, end="" if text.endswith("\n") else "\n")
    return 0


def cmd_stack_snapshot(args) -> int:
    """Save the current Stack map as the next version (GRPH-3278)."""
    start = Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return _no_server(args)
    try:
        project, how = _writing_project(args, start, url)
        _project_line(args, project, how)
    except setup_mod.Unresolved as exc:
        return _refuse(args, f"`{PROG} stack snapshot` needs a project: {exc}.",
                       "pass --project or set $" + config.PROJECT_ENV)
    except (Unreachable, Refused, NoSession) as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again")
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args, note=" The login session is not a key and is not sent.")
    try:
        saved = stackmap.post_snapshot(url, key, project)
    except Refused as exc:
        return _refuse(args, str(exc.detail),
                       "fix what the server names, then run the same command again",
                       result=f"{PROG}: the server refused the stack snapshot (HTTP {exc.status}).")
    except Unreachable as exc:
        return _refuse(args, str(exc), "start the server, then run the same command again")
    saved = saved if isinstance(saved, dict) else {}
    version = saved.get("spec_version") or saved.get("version") or ""
    out_mod.say(f"{PROG}: saved Stack snapshot {version}".rstrip(), stream=sys.stderr)
    out_mod.machine(json.dumps(saved, indent=2) + "\n")
    return 0


def cmd_stack_verify_specs(args) -> int:
    """Check each live spec's accepted commit against this repository (GRPH-3457)."""
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return _no_server(args)
    try:
        project, how = _writing_project(args, start, url)
        _project_line(args, project, how)
    except setup_mod.Unresolved as exc:
        return _refuse(args, f"`{PROG} stack verify-specs` needs a project: {exc}.",
                       "pass --project or set $" + config.PROJECT_ENV)
    except (Unreachable, Refused, NoSession) as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again")
    key = (os.environ.get(doctor_mod.SUPERVISOR_KEY_ENV) or "").strip()
    if not key:
        key = doctor_mod.resolve_supervisor_key(project, start)
    if not key:
        return _no_key(args, note=" The login session is not a key and is not sent.")
    try:
        found = stackmap.verify_spec_commits(url, key, project, start)
    except stackmap.MapError as exc:
        return _refuse(args, str(exc), "fetch origin, then run the same command again")
    except Refused as exc:
        return _refuse(args, str(exc.detail),
                       "fix what the server names, then run the same command again",
                       result=f"{PROG}: the server refused the spec commit check (HTTP {exc.status}).")
    except Unreachable as exc:
        return _refuse(args, str(exc), "start the server, then run the same command again")
    for f in found:
        out_mod.say(f"{PROG}: {f['slug']} {f['spec_version']} {f['result']}"
                    + (f" ({f['reason']})" if f["reason"] else ""), stream=sys.stderr)
    out_mod.machine(json.dumps(found, indent=2) + "\n")
    return 0


ADAPTER_ENV = "GBAN_ADAPTER"


def _until_with_adapter(rest: list[str]) -> list[str] | None:
    """`gbfleet until` requires --adapter; Triage's drain note shows the command without it.

    Fill it from the flag (already there), $GBAN_ADAPTER, the settings file's `adapter`, or
    `claude` when that binary is on PATH. Otherwise say which value is missing and how to set
    it, rather than letting argparse print usage. Only args before a `--` are ours to read.
    """
    own = rest[:rest.index("--")] if "--" in rest else rest
    if any(a == "--adapter" or a.startswith("--adapter=") for a in own):
        return rest
    adapter = (os.environ.get(ADAPTER_ENV) or config.settings().get("adapter") or "").strip()
    if not adapter and shutil.which("claude"):
        adapter = "claude"
    if not adapter:
        out_mod.fail(
            f"{PROG} fleet until did not start.",
            f"`{PROG} fleet until` needs --adapter (the agent vendor to run, e.g. claude) and "
            "none is configured.",
            f"pass --adapter with the vendor, set ${ADAPTER_ENV}, or add \"adapter\" to "
            f"{config.home() / config.SETTINGS_FILE}")
        return None
    return [rest[0], "--adapter", adapter, *rest[1:]]


def _repo_is_relative(value: str) -> bool:
    """Whether `--repo` is relative to this process, so the service would refuse it.

    `os.path.isabs`, not `Path.is_absolute`. On Windows pathlib says `/r` has no
    drive, so it is relative, and `Path("/r").resolve()` becomes `D:\\r`.
    `os.path.isabs("/r")` is true there, and that path is forwarded unchanged.
    """
    return bool(value) and not os.path.isabs(value)


def _absolute_service_repo(argv: list[str]) -> list[str]:
    """Replace a relative `--repo` after `--` with the checkout it names (GRPH-3720).

    `gbfleet service install` refuses a relative `--repo` before `install_args` can
    resolve it. A relative path stored in the unit is read later against the
    supervisor's working directory, not the checkout this command was typed in.
    Resolve here, while that checkout is still the process cwd, and forward the
    absolute path. An absolute `--repo` is left as written.
    """
    try:
        cut = argv.index("--")
    except ValueError:
        return argv
    head, tail = argv[:cut + 1], list(argv[cut + 1:])
    out: list[str] = []
    i = 0
    while i < len(tail):
        arg = tail[i]
        if arg == "--repo" and i + 1 < len(tail):
            value = tail[i + 1]
            if _repo_is_relative(value):
                value = str(Path(value).resolve())
            out.extend((arg, value))
            i += 2
            continue
        if arg.startswith("--repo="):
            value = arg.split("=", 1)[1]
            if _repo_is_relative(value):
                value = str(Path(value).resolve())
            out.append(f"--repo={value}")
            i += 1
            continue
        out.append(arg)
        i += 1
    return head + out


def cmd_fleet(args) -> int:
    """A subprocess, never an import (D5).

    Keeps `gban` free of the supervisor's dependencies, keeps the Apache-2.0 boundary intact,
    and leaves `gbfleet --help` authoritative about its own commands.
    """
    binary = doctor_mod.find_supervisor()
    if not binary:
        # At a terminal, offer to fix it here rather than making the person read a command,
        # copy it, run it and type this one again. Declined or unavailable, the message is
        # what it always was.
        if doctor_mod.offer_to_install():
            binary = doctor_mod.find_supervisor()
    if not binary:
        out_mod.fail(
            f"{PROG} fleet did not run.",
            "gbfleet is not installed here. `brew install asc-me/tap/gban` installs this "
            "client only — the supervisor is a separate package.",
            _step(doctor_mod.INSTALL_SUPERVISOR, "install gbfleet"))
        return EXIT_NO_SUPERVISOR
    # Only a LEADING `--` is ours to drop (`gban fleet -- ps`). Any later one belongs to
    # gbfleet: `service install --name X -- <until args>` splits on it, and stripping it
    # handed the until args to `service install` itself.
    rest = list(args.rest)
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if rest[:1] == ["until"]:
        rest = _until_with_adapter(rest)
        if rest is None:
            return EXIT_REFUSED
    argv = [binary, *rest]
    takes = _takes_server_flags(rest)
    reload_form = takes == "after--" and "--" not in argv
    if reload_form:
        # No until args: this is the reload form (`service install --name X`). Adding `--`
        # and the server flags would make it a fresh install that refuses for `--repo`.
        takes = ""
    url = config.resolve(args.server, config.URL_ENV, "url")
    if takes and url and "--server" not in argv:
        argv += ["--server", url]
    named = _named_project(args, rest)
    project = named or config.resolve(args.project, config.PROJECT_ENV, "project")
    if takes and not named:
        # No project was named. A command that takes one gets the directory's project first
        # and the login default only outside any matching checkout (GRPH-1660, GRPH-2687),
        # and says which. Machine-wide commands (`ps`, `service status`) take no project
        # and are left exactly as they were: no lookup, no line.
        project, source = _reading_project(args)
        stored = _stored_project()
        if source == "directory" and stored and stored != project:
            out_mod.progress(
                f"{PROG}: using project {_project_label(args, project)!r} (this directory), "
                f"not {stored!r} (the login default). Pass --project to choose.")
        elif project:
            _project_line(args, project, PROJECT_SOURCES[source])
    if takes and project and "--project" not in argv:
        argv += ["--project", project]
    # Its exit code, unchanged. `gban` adds nothing and explains nothing: the supervisor's
    # message is the one its own tests pin.
    #
    # The ENVIRONMENT goes through the same function `doctor` uses (GRPH-782). It used not
    # to, so the doctor certified a local half this command could not reproduce. The key
    # is resolved the same way too: env, then the setup-minted agent key, never the login
    # session — a doctor PASS that does not predict `gban fleet` is the original lie.
    key = doctor_mod.resolve_supervisor_key(project)
    source, fingerprint = doctor_mod.supervisor_key_source(project, key)
    if source:
        out_mod.progress(f"{PROG}: key from {source} (fingerprint {fingerprint})")
    # After the server flags, so the argv forwarded is the one the service plans.
    # Only `service install`: `until --repo .` runs in this process and `.` is right.
    if takes == "after--" and "--" in argv:
        argv = _absolute_service_repo(argv)
    return subprocess.run(argv, env=doctor_mod.child_environment(key)).returncode


# The gbfleet commands that take `--server` and `--project` (GRPH-2038). argparse refuses a
# flag a command does not declare, so appending them to `service status` or `ps` broke the
# command outright. A command missing here that needs them says so itself (`required`), and
# the caller can pass them by hand; a flag it never takes cannot be passed at all.
_SERVER_FLAG_COMMANDS = frozenset({
    ("up",), ("doctor",), ("surface",), ("mcp",), ("until",),
    ("drain", "create"), ("bench", "compare"), ("bench", "adopt"), ("bench", "run"),
    ("harness", "grid"), ("prd-coverage",), ("fleet-status",), ("decompose",),
})


def _takes_server_flags(rest: list[str]) -> str:
    """"yes" when the gbfleet command in `rest` takes the flags, "after--" when they belong
    to the `until` args after its `--` (`service install`), "" when it takes neither."""
    words = [a for a in rest[:2] if not a.startswith("-")]
    if tuple(words[:2]) == ("service", "install"):
        return "after--"
    if tuple(words[:1]) in _SERVER_FLAG_COMMANDS or tuple(words[:2]) in _SERVER_FLAG_COMMANDS:
        return "yes"
    return ""


def _named_project(args, rest: list[str]) -> str:
    """A project the caller named: `--project` (before or after `fleet`) or the environment."""
    for i, a in enumerate(rest):
        if a == "--":
            break
        if a == "--project" and i + 1 < len(rest):
            return rest[i + 1]
        if a.startswith("--project="):
            return a.split("=", 1)[1]
    return (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()


def _cwd_project(args, configured: str, client=None) -> str:
    """The project the cwd resolves to, or "" when it cannot be told (never fatal).

    Silent when there is no server or no session to ask: a reading verb then falls back to
    the stored default, and says so, rather than printing a login instruction it did not need.
    """
    try:
        if client is None:
            url = config.resolve(args.server, config.URL_ENV, "url")
            if not url or not config.session().get("refresh_token"):
                return ""
            client = authenticated(url)
        found, _ = _resolve_project(args, client, Path.cwd(), "", configured)
        return found
    except (SystemExit, Exception):
        return ""


def _project(args, act: str) -> str:
    project = config.resolve(args.project, config.PROJECT_ENV, "project")
    if not project:
        out_mod.fail(f"{PROG} {act} did not run.",
                     f"`{PROG} {act}` needs a project. Pass --project or set "
                     f"${config.PROJECT_ENV}.",
                     "name a default project once by passing --project to `gban login`")
        raise SystemExit(EXIT_REFUSED)
    return project


def _fleet_read(args, act: str) -> tuple[dict, str]:
    """The one read behind `seats`, `agents` and `keys` (D11).

    `GET /api/fleet` already returns the roster, the seats and the credentials together,
    because they are read together. Three verbs over one route is not three routes.
    """
    url, project = _server(args), _project(args, act)
    client = authenticated(url, act=act)
    return client.call("GET", f"/api/fleet?project_id={project}"), project


def cmd_seats(args) -> int:
    if args.act == "issue":
        url, project = _server(args), _project(args, "seats issue")
        out = authenticated(url, act="seats issue").call(
            "POST", "/api/fleet/seats",
            {"project_id": project, "roles": args.roles, "wave": args.wave})
        # The codes are returned ONCE, by the server, and nothing here stores them. A CLI
        # that helpfully wrote them to a file would be inventing a second credential at rest
        # that no route and no test knows about.
        human = output_mod.Output(
            result=f"{PROG}: {len(out.get('seats', []))} seats on {out.get('wave')}.",
            details=[output_mod.Detail(
                "Codes", "each code is shown once and is not stored anywhere; a file of them, one "
                         "per line, is what fleet up reads with --seats-file")]
            + out_mod.rows(f"  {s['code']}  {s['role']}" for s in out.get("seats", [])))
        _out(out, human, args.as_json)
        return 0
    if args.act == "revoke-unused":
        url, project = _server(args), _project(args, "seats revoke-unused")
        out = authenticated(url, act="seats revoke-unused").call(
            "POST", "/api/fleet/seats/revoke-unused",
            {"project_id": project, "wave": args.wave or None})
        _out(out, output_mod.Output(
            result=f"{PROG}: {out.get('revoked', 0)} unused seats revoked.",
            details=[output_mod.Detail(
                "Kept", "consumed seats are untouched: they record which agent took what")]),
             args.as_json)
        return 0
    fleet, project = _fleet_read(args, "seats")
    seats = fleet.get("seats", [])
    shown, hidden = out_mod.live_first(
        seats, live=lambda s: s.get("state") == "unused",
        recency=lambda s: s.get("expires_at"), show_all=args.show_all)
    live = sum(1 for s in seats if s.get("state") == "unused")
    rows = [f"{s.get('wave', ''):<10} {s.get('role', ''):<8} {s.get('state', '')}"
            + (f"  taken by {s['consumed_by']}" if s.get("consumed_by") else "")
            for s in shown]
    # Consumed and revoked seats are records the server only counts; no list shows them.
    records = (fleet.get("seats_collapsed") or {}).get("count") or 0
    noted = [out_mod.Detail("consumed or revoked, kept as records", str(records))] if records else []
    _out({"seats": seats},
         _live_list(args, project, "seats", f"{live} unused seats", rows, hidden,
                    hidden_words="expired or older", noted=noted),
         args.as_json)
    return 0


def _live_list(args, project: str, verb: str, result: str, rows: list[str], hidden: int, *,
               hidden_words: str, noted: list | None = None) -> "output_mod.Output":
    """`seats`, `agents` and `keys`: the rows shown, then a count of the rest and the flag
    that lists them (PRD-151, Output layout)."""
    head = f"{out_mod.project_label(project)}: {result}"
    if hidden:
        head += f", {len(rows)} shown"
    details = [out_mod.Detail(r.rstrip()) for r in rows] + list(noted or [])
    nxt = []
    if hidden:
        cmd = f"{PROG} {verb} --all" + (f" --project {args.project}" if args.project else "")
        nxt.append(out_mod.Step(cmd, f"list the {hidden} hidden ({hidden_words}) too"))
    return out_mod.Output(result=head + ".", details=details, next=nxt)


def _text_output(text: str) -> "output_mod.Output":
    """A report another module laid out, in the shared layout: its first line is the result,
    the rest are its details."""
    first, _, rest = text.strip("\n").partition("\n")
    return output_mod.Output(result=first, details=out_mod.rows([rest]))


def cmd_flow(args) -> int:
    """The Flow page in a terminal (GRPH-2986). Computes nothing: prints the server's read."""
    url, project = _server(args), _project(args, "flow")
    page = authenticated(url, act="flow").call(
        "GET", flow_mod.path(project, **{k: getattr(args, k) for k in flow_mod.PARAMS}))
    _out(flow_mod.view(page), _text_output(flow_mod.render(page, PROG)), args.as_json)
    return 0


def cmd_agents(args) -> int:
    if args.act == "role":
        url = _server(args)
        # No project in the path: the agent id already names one, and the server resolves it.
        # Asking for a project here would let a person name one the agent is not on.
        out = authenticated(url, act="agents role").call(
            "PUT", f"/api/fleet/agents/{args.agent_id}/role",
            {"role": args.role, "reason": args.reason})
        _out(out, output_mod.Output(
            result=f"{PROG}: {out.get('agent_id')} is now {out.get('active_role')}.",
            details=[output_mod.Detail(
                "Takes effect", out.get("takes_effect") or "on the agent's next poll")]),
             args.as_json)
        return 0
    fleet, project = _fleet_read(args, "agents")
    agents = list(fleet.get("agents", []))
    # The server folds old offline agents into a count; --all reads them back page by page.
    folded = (fleet.get("collapsed") or {}).get("count") or 0
    if args.show_all and folded:
        agents += _collapsed_agents(args, project, folded)
    shown, hidden = out_mod.live_first(
        agents, live=lambda a: a.get("state") != "offline",
        recency=lambda a: a.get("last_seen_at"), show_all=args.show_all)
    if not args.show_all:
        hidden += folded
    live = sum(1 for a in agents if a.get("state") != "offline")
    rows = []
    for a in shown:
        # WHAT IT COULD BE MOVED TO, next to what it is. Without the ceiling on the row,
        # `agents role` is a coin flip against a bound nothing shows (GRPH-780).
        ceiling = a.get("credential_roles") or []
        row = (f"{a.get('key') or a.get('id'):<12} {a.get('active_role', ''):<8} "
               f"{a.get('state', ''):<10} {a.get('credential') or ''}"
               + (f"  [{'|'.join(ceiling)}]" if len(ceiling) > 1 else ""))
        # THE LINE THIS VERB EXISTS FOR (criterion 8). A roster that says "idle worker" for an
        # agent being refused every call it makes is the thing that cost an afternoon and a
        # database query on Super-Arc.
        refusal = a.get("last_refusal") or {}
        if refusal.get("tool"):
            row += (f" — last refused {refusal['tool']} x{refusal.get('count', 1)}: "
                    f"{refusal.get('reason', '')}")
        rows.append(row)
    _out({"agents": agents},
         _live_list(args, project, "agents", f"{live} live agents", rows, hidden,
                    hidden_words="offline or older"),
         args.as_json)
    return 0


def _collapsed_agents(args, project: str, total: int) -> list[dict]:
    """Every agent `/api/fleet` folded into `collapsed.count`, read 500 at a time."""
    client = authenticated(_server(args), act="agents")
    got: list[dict] = []
    while len(got) < total:
        page = client.call("GET", f"/api/fleet/agents/collapsed?project_id={project}"
                                  f"&offset={len(got)}&limit=500")
        rows = page.get("agents") or []
        if not rows:
            break
        got += rows
    return got


#: What the server sends with each credential so `keys` can rank by use (GRPH-3092).
_KEY_RANK_FIELDS = ("created_at", "last_used")


def cmd_keys(args) -> int:
    if args.act == "mint":
        url, project = _server(args), _project(args, "keys mint")
        first, *also = args.role
        out = authenticated(url, act="keys mint").call(
            "POST", "/api/fleet/keys",
            {"project_id": project, "role": first, "also": also, "wave": args.wave,
             "label": args.label})
        ceiling = out.get("roles") or [out.get("role")]
        _out(out, output_mod.Output(
            result=f"{PROG}: {out.get('plaintext')}",
            details=[
                output_mod.Detail("Key", f"{out.get('role')} on {out.get('wave')}, shown once, "
                                         f"expires {out.get('expires_at')}"),
                output_mod.Detail("Roles", f"re-taskable within {', '.join(ceiling)}"
                                  if len(ceiling) > 1 else
                                  "one role only: an agent on this key cannot be re-tasked")]),
             args.as_json)
        return 0
    fleet, project = _fleet_read(args, "keys")
    creds = fleet.get("credentials", [])
    now = datetime.now().astimezone().isoformat()

    def live(c: dict) -> bool:
        exp = c.get("expires_at")
        return not c.get("revoked") and (not exp or _iso_after(exp, now))

    # Most recently USED first. A key nothing has used yet ranks by when it was made, so one
    # minted a minute ago is listed and one made last month and never used is not. A server
    # that sends neither stamp leaves its own order, newest made first.
    shown, hidden = out_mod.live_first(
        creds, live=live, recency=lambda c: c.get("last_used") or c.get("created_at"),
        show_all=args.show_all)
    rows = [f"{c.get('prefix', ''):<14} {c.get('name', ''):<20} {c.get('wave') or '-':<10}"
            + ("  REVOKED" if c.get("revoked") else "")
            + ("  EXPIRED" if not c.get("revoked") and not live(c) else "")
            + ("  all-in-one" if c.get("posture") == "single" else "")
            for c in shown]
    # `--json` keeps the fields it had: the two stamps were added to rank this list, and the
    # content of existing --json output is not this change's to alter (PRD-151 non-goals).
    _out({"credentials": [{k: v for k, v in c.items() if k not in _KEY_RANK_FIELDS}
                          for c in creds]},
         _live_list(args, project, "keys", f"{sum(1 for c in creds if live(c))} live credentials",
                    rows, hidden, hidden_words="revoked, expired or older"),
         args.as_json)
    return 0


def _iso_after(stamp: str, now: str) -> bool:
    """Whether ISO timestamp ``stamp`` is later than ``now``; an unreadable one counts as live."""
    try:
        a = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        b = datetime.fromisoformat(now)
        if a.tzinfo is None:
            a = a.replace(tzinfo=b.tzinfo)
        return a > b
    except ValueError:
        return True


def cmd_prd(args) -> int:
    """`prd export <id> --corpus` (GRPH-2768). One GET, then one file."""
    if args.act != "export" or not args.corpus:
        return _refuse(args, "prd has one act, export, and it takes --corpus.",
                       "run prd export again, naming the PRD's id and adding --corpus")
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    repo = playbooks.checkout(start)
    if repo is None:
        return _refuse(args, f"{start} is not a git checkout, so there is nowhere to write "
                             "the corpus.", "run it inside a checkout, or pass --repo")
    url = _server(args)
    client = authenticated(url, act="prd export")
    try:
        path = prd_mod.export_corpus(client, repo, args.prd_id)
    except prd_mod.ExportError as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again",
                       result=f"{PROG} prd export wrote nothing.")
    # Path stringifies with backslashes on Windows. The line is a repo path.
    out_mod.say(f"{PROG}: wrote {path.relative_to(repo).as_posix()} from the approved baseline.",
                stream=sys.stdout)
    return 0


def cmd_rules(args) -> int:
    repo = Path(args.repo) if args.repo else Path.cwd()
    if args.ci_template:
        out_mod.machine(rules_mod.ci_template(args.branch or rules_mod.default_branch(repo)),
                        end="")
        return 0
    url, project = _server(args), _project(args, "rules import")
    try:
        body = rules_mod.run_body(repo) if args.prose else rules_mod.import_body(repo)
    except rules_mod.Unreadable as exc:
        # Never an empty run: "could not look" must not read as "nothing to read".
        return _refuse(args, str(exc), "fix what it names, then run the same command again",
                       result=f"{PROG} rules import: no import run was opened.")
    if args.prose:
        run = authenticated(url, act="rules import").call(
            "POST", f"/api/projects/{project}/rules/import-runs", body)
        _out(dict(run, invocation=rules_mod.invocation(run)),
             rules_mod.summary(run, PROG), args.as_json)
        return 0
    if args.branch:
        body["branch"] = args.branch
    # The structured read and its rescan (GRPH-1953): the server compares with what is adopted.
    run = authenticated(url, act="rules import").call(
        "POST", f"/api/projects/{project}/rules/import-runs/scan", body)
    _out(dict(run, invocation=rules_mod.invocation(run)),
         rules_mod.import_summary(run, PROG), args.as_json)
    return EXIT_REFUSED if rules_mod.failed(run) else 0


def cmd_harness(args) -> int:
    """`harness serve|install|uninstall|status|test|list` (GRPH-P106 Bridge, GRPH-2762, GRPH-2764).

    `test` needs no session to run the prompt. Sending the result does, and a box that
    cannot be reached is printed as UNKNOWN rather than failing the line that showed
    the reply. `list` prints without a session; the tier map and `--rescan` name the
    server when they cannot be reached."""
    h = harness_mod
    try:
        if args.harness_act == "list":
            return h.list_command(server=args.server, project=args.project,
                                  rescan=args.rescan, as_json=args.as_json)
        if args.harness_act == "test":
            return h.test_command(args.name, server=args.server, project=args.project,
                                  as_json=args.as_json)
        if args.harness_act == "serve":
            return h.serve(port=args.port, hosts=args.host)
        if args.harness_act == "install":
            unit, warnings = h.install(port=args.port, hosts=args.host)
            for warning in warnings:
                out_mod.progress(f"{PROG}: warning: {warning}")
            out_mod.say(f"{PROG}: installed {unit}; bridge on port {h.stored_port()}, token in "
                        f"{h.state_path()}", stream=sys.stdout)
            return 0
        if args.harness_act == "uninstall":
            removed = h.uninstall()
            out_mod.say(f"{PROG}: removed "
                        f"{', '.join(removed) if removed else 'nothing (not installed)'}",
                        stream=sys.stdout)
            return 0
        out_mod.say(f"{PROG}: service {'installed' if h.installed() else 'not installed'}",
                    details=out_mod.rows(
                        f"{line['status']}  {line['name']}: {line['detail']}"
                        for line in doctor_mod.bridge_lines()), stream=sys.stdout)
        return 0
    except h.Refused as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again",
                       result=f"{PROG} harness stopped.")


def _confirm_delete(args) -> bool:
    if args.yes:
        return True
    if not sys.stdin.isatty():
        out_mod.fail(f"{PROG} server uninstall removed nothing.",
                     "--delete-data deletes the database; it needs a confirmation",
                     "pass --yes to confirm without a terminal")
        return False
    out_mod.progress(
        f"{PROG}: --delete-data deletes the database volume {server_mod.VOLUME}, the env file "
        f"(its password) and {server_mod.root()}. This cannot be undone.")
    try:
        answer = input("     type `delete` to confirm: ")
    except EOFError:
        return False
    return answer.strip() == "delete"


def _server_say(text: str) -> None:
    out_mod.progress(f"{PROG}: {text}")


def _server_stopped(args, exc) -> int:
    again = re.search(r"\brun `(gban server install)`", str(exc), re.IGNORECASE)
    return _refuse(args, str(exc),
                   _step(again.group(1), "install, or finish the install") if again else
                   "fix what it names, then run the same command again",
                   result=f"{PROG} server {args.server_act} stopped.", code=exc.code)


def cmd_server_lifecycle(args) -> int:
    """`server status / stop / start / uninstall` (GRPH-2126)."""
    say = _server_say
    act = args.server_act
    try:
        if act == "status":
            st = server_mod.status()
            _out(st, server_mod.status_layout(st), args.as_json)
            return 0 if st["healthy"] else 1
        if act == "stop":
            server_mod.stop()
            _out({"stopped": True}, output_mod.Output(
                result=f"{PROG}: stopped (data and env file untouched)"), args.as_json)
            return 0
        if act == "start":
            got = server_mod.start(say=say)
            _out({"started": True, **got}, output_mod.Output(
                result=f"{PROG}: running at {got['url']} "
                       f"(web {got['web']}, HTTPS {got['https']}, API {got['api']})"),
                 args.as_json)
            return 0
        got = server_mod.uninstall(delete_data=args.delete_data,
                                   confirm=lambda: _confirm_delete(args))
    except server_mod.Stop as exc:
        return _server_stopped(args, exc)
    human = output_mod.Output(result=f"{PROG}: removed the stack.",
                              details=out_mod.rows(f"removed {r}" for r in got["removed"]))
    if got["data_kept"]:
        human.details.append(output_mod.Detail(
            f"kept the data volume {got['volume']} and the env file {got['env_file']}"))
        human.next.append(_step(f"{PROG} server install", "reuse them"))
    else:
        human.details.append(output_mod.Detail("Deleted", "the data volume and the env file"))
    _out(got, human, args.as_json)
    return 0


def cmd_server(args) -> int:
    """`server install` (GRPH-P110). Installs only on this computer; never a remote host."""
    if args.server_act != "install":
        return cmd_server_lifecycle(args)
    opts = server_mod.Options(version=args.release, lan=args.lan, web_port=args.web_port,
                              api_port=args.api_port, https_port=args.https_port)
    try:
        res = server_mod.install(opts, say=_server_say)
    except server_mod.Stop as exc:
        return _server_stopped(args, exc)
    payload = {"ok": res.code == 0, "version": res.version, "url": res.web_url, "root": res.root,
               "bind": res.bind, "lan": opts.lan, "web_port": res.web_port,
               "api_port": res.api_port, "https_port": res.https_port, "helper": res.helper,
               "lines": res.lines, "adopt": None}
    if not res.adopt:
        folder = Path.cwd()
        payload["adopt_all"] = {"folder": str(folder), "unadopted": len(_folder_checkouts(folder))}
        _out(payload, server_mod.summary(res, opts, more=_adopt_all_next(folder)),
             args.as_json)
        return res.code
    if not args.as_json:
        beside = _sibling_words(Path(res.adopt))
        out_mod.emit(server_mod.summary(res, opts, more=_step(
            f"{PROG} adopt --all", f"or plan them all: {beside}") if beside else None))
    code, adopted = _install_hands_off_to_adopt(args, res)
    if args.as_json:
        payload["adopt"] = adopted
        payload["ok"] = payload["ok"] and code == 0
        _out(payload, None, True)
    return res.code or code


def _install_hands_off_to_adopt(args, res) -> tuple[int, dict | None]:
    """`gban adopt` for the checkout `server install` ran in (GRPH-2440), entered after its
    server and sign-in steps: the install stored the URL and the session, and the adopt is
    pointed at that URL, so neither step runs or prompts again. Without `--apply` it is the
    plan (or, on a terminal, whatever `gban adopt` alone does there); nothing in the repo is
    changed outside a manifest. Returns the adopt's exit code and, for `--json`, its document."""
    found = adopt_mod.current(Path(res.adopt))
    if found is not None:  # a re-run of the install in a repo already adopted: nothing to plan
        note = {"repo": res.adopt, "skipped": True, "manifest": str(found),
                "reason": "already adopted"}
        if not args.as_json:
            out_mod.say(f"{PROG}: {res.adopt} is already adopted (manifest {found}); "
                        "nothing to plan", stream=sys.stdout)
        return 0, note
    adopt_args = argparse.Namespace(
        server=res.web_url, project=args.project, as_json=args.as_json, apply=False,
        scope="user", no_install=False, no_permissions=False, no_report=False, undo=False,
        delete_project=False, yes=False, export=False)
    if not args.as_json:
        out_mod.progress(f"\n{PROG}: handing {res.adopt} to `{PROG} adopt`", stream=sys.stdout)
        return cmd_adopt(adopt_args), None
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cmd_adopt(adopt_args)
    try:
        doc = json.loads(buf.getvalue() or "null")
    except ValueError:
        doc = {"output": buf.getvalue()}
    return code, doc


def cmd_clean(args) -> int:
    """Prune merged local branches and finished worktrees (PRD GRPH-P120)."""
    start = Path(args.repo).expanduser() if args.repo else Path.cwd()
    try:
        roots = clean_mod.configured_roots(config.settings())
        data = clean_mod.run(start, apply=args.apply, base_ref=args.base, extra_roots=roots,
                             backup_dir=Path(args.backup_dir).expanduser() if args.backup_dir else None)
    except (clean_mod.CleanError, clean_worktrees.InvalidScratchpadRoot) as exc:
        return _refuse(args, str(exc), "fix what it names, then run the same command again",
                       result=f"{PROG} clean removed nothing.")
    if args.as_json:
        out_mod.machine(json.dumps(data, indent=2))
    else:
        flags = [w for flag, value in (("--repo", args.repo), ("--base", args.base),
                                       ("--backup-dir", args.backup_dir)) if value
                 for w in (flag, str(value))]
        out_mod.emit(clean_mod.layout(data, shlex.join([PROG, "clean", *flags, "--apply"])))
    return 0


def cmd_update(args) -> int:
    return 0  # the poll itself runs in main(), forced for this verb


COMMANDS = {"update": cmd_update, "login": cmd_login, "logout": cmd_logout, "whoami": cmd_whoami,
            "doctor": cmd_doctor, "setup": cmd_setup, "contribution": cmd_contribution, "adopt": cmd_adopt, "fleet": cmd_fleet, "mcp": mcp_mod.cmd_mcp, "seats": cmd_seats,
            "flow": cmd_flow, "agents": cmd_agents, "keys": cmd_keys, "swamp": cmd_swamp, "stack": cmd_stack, "code": cmd_code, "scan": cmd_scan,
            "clean": cmd_clean, "rules": cmd_rules, "prd": cmd_prd, "harness": cmd_harness,
            "server": cmd_server}


def _poll(args) -> None:
    """The hourly poll every command rides. Never fails the command itself."""
    if args.command == "adopt":
        # Adopt polls inside its manifest, after the snapshot; a poll here would write pack
        # files before anything recorded them.
        return
    if args.command in ("logout", "harness", "server", "mcp"):
        # `harness serve` runs under a service: it must not rewrite agent files on a start.
        # `gban mcp` is started by Grok/Codex in whatever repository they open (GRPH-2686):
        # the same rule, and a pack write there would land in every adopted checkout.
        return
    if args.command == "prd":
        # `prd export --corpus` writes one file (GRPH-2829). The pack would plant skills and the
        # receipt in the target checkout, which `git add -A` then commits.
        return
    if args.command == "clean" and not args.apply:
        return  # a dry run changes nothing, agent files included
    if getattr(args, "dry_run", False):
        # A dry run writes nothing (GRPH-2164): not the record, and not the agent files either.
        return
    if (args.command == "code" and getattr(args, "map_sub", None) == "service"
            and getattr(args, "svc_act", None) == "run"):
        # What the scheduled unit executes: an hourly service must not churn the checkout.
        return
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return
    try:
        # The checkout root, not the cwd: from `cli/` the receipt and the pack still land at
        # the top of the repository.
        repo = playbooks.checkout(Path.cwd())
        if repo is None:  # not in a checkout: there is nowhere the agent files belong
            # Not a failure, so only `update`, which asked for the poll, says it.
            result = {"note": "not inside a git checkout; nothing to refresh"}
        else:
            project = config.resolve(args.project, config.PROJECT_ENV, "project")
            result = playbooks.poll(url, repo, force=args.command == "update", project=project)
    except Exception as exc:  # a poll must not break the verb the person typed
        result = {"failed": True, "note": f"poll skipped: {exc}"}
    args.poll_result = result
    if args.command == "doctor":
        return  # doctor reports it as its own line, saying whether it looked just now
    if args.command != "update":
        # The poll line is shown only when the poll failed or changed something (PRD-151).
        changed = bool(result.get("written") or result.get("kept") or result.get("gone"))
        if not (result.get("failed") or changed):
            return
    if args.command == "update" or not args.as_json:
        if args.command == "update":
            out_mod.say(f"{PROG}: {result['note']}", stream=sys.stdout)
        else:
            out_mod.progress(f"{PROG}: {result['note']}")


#: Commands that never adopt a stored key (GRPH-2722): no session yet or none wanted
#: (`login`, `logout`), services and stdio servers that must not touch the network or print
#: on a start (`harness`, `server`, `mcp`), and `setup`, which mints a session-owned key itself.
NO_ADOPTION = ("login", "logout", "harness", "server", "mcp", "setup")


def _adopt_keys(args) -> None:
    """Adopt `supervisor.json` keys minted before owners. Never fails the command itself."""
    if args.command in NO_ADOPTION or getattr(args, "dry_run", False):
        return
    url = config.resolve(getattr(args, "server", None), config.URL_ENV, "url")
    if not url:
        return
    try:
        lines = setup_mod.adopt_stored_keys(url)
    except Exception as exc:  # noqa: BLE001 — adoption is a side job; the command still runs
        lines = [f"key adoption skipped: {exc}"]
    for line in lines:
        out_mod.progress(f"{PROG}: {line}")


#: Verbs that never resolve a named project through the session first: `login` makes the
#: session (and resolves its own), `logout` ends it, and `mcp` is a harness's long-lived server
#: that signs in with a key, never as a person.
_NO_PROJECT_LOOKUP = frozenset({"login", "logout", "mcp"})


def _resolve_named_project(args) -> None:
    """Turn a project NAMED by `--project` or `$GRAPHBAN_PROJECT` into its id (GRPH-3047).

    People type the tag they see on every item (`UNBD`), and every route takes the id
    (`unbound`). With a stored session the readable projects are listed once and the value is
    matched by `setup.find_named` — exact id first, then the tag in any case — and `args.project`
    becomes the id, so every verb after this one uses it. The rows are kept on `args` so output
    can name the project as `unbound (UNBD)`.

    `args.project` then holds a value from the environment too, so whether the FLAG was typed
    is kept apart, for the verbs that treat the flag as the person's word for this one run
    (`_project_flag`).

    Never fatal, and never a guess: no session, no server, or a value naming nothing leaves the
    value as typed. `gban setup` and `gban adopt` refuse an unknown value themselves, through
    `setup.resolve_project`, before any plan is printed.
    """
    args.project_flag = bool(args.project)
    args.project_rows = []
    args.project_unmatched = None
    named = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
    if not named or args.command in _NO_PROJECT_LOOKUP:
        return
    url = config.resolve(args.server, config.URL_ENV, "url")
    if not url:
        return
    try:
        # No stored session raises `NoSession` before any request is made.
        rows = authenticated(url).call("GET", "/api/projects")
    except Exception:  # noqa: BLE001 — a lookup that cannot run changes nothing
        return
    found = setup_mod.find_named(rows, named)
    if found is not None and found.get("id"):
        args.project = str(found["id"])
        args.project_rows = rows
    elif found is None and isinstance(rows, list):
        # Kept for the refusal: the server says only "project not found" (GRPH-3103).
        args.project_unmatched = (named, _named_by(args), rows)


def _project_flag(args) -> bool:
    """Whether `--project` itself was typed. `$GRAPHBAN_PROJECT` is not: it is set once for a
    shell, so it says nothing about THIS checkout — `scan` onto another repository's project
    and `adopt --all` both turn on the difference."""
    return bool(getattr(args, "project_flag", args.project))


def _named_by(args) -> str:
    """Which of the two named the project, as a person writes it."""
    return "--project" if _project_flag(args) else f"${config.PROJECT_ENV}"


def _unresolved(args, exc) -> tuple[str, str]:
    """`(why, fix)` for a project `_resolve_project` refused. The rows are the ones it just
    read: `adopt` can sign in after `_resolve_named_project` found no session to list with."""
    if isinstance(exc, setup_mod.UnknownProject):
        named = (args.project or os.environ.get(config.PROJECT_ENV) or "").strip()
        return _unmatched_project(named, _named_by(args), args.project_rows)
    return str(exc), "name the project with --project"


def _map_failed(args, exc) -> tuple[str, str]:
    """`(why, fix)` for a failed map or scan. Their calls go out on an API key, and the server
    answers one naming an unknown project with `project '<value>' is outside this key's …`."""
    unmatched = getattr(args, "project_unmatched", None)
    if unmatched and f"project {unmatched[0]!r} is outside this key's" in str(exc):
        return _unmatched_project(*unmatched)
    return str(exc), "fix what it names, then run the same command again"


def _resolve_project(args, client, here: Path, asked: str = "",
                     stored: str = "") -> tuple[str, str]:
    """`setup.resolve_project`, keeping the rows it read on `args` for `_project_label`."""
    rows = client.call("GET", "/api/projects")
    if args is not None:
        args.project_rows = rows
    return setup_mod.resolve_rows(rows, here, asked, stored)


def _project_label(args, project: str) -> str:
    """`unbound (UNBD)` when a list of projects this run read holds it, else the id as given."""
    return setup_mod.label_of(getattr(args, "project_rows", None), project)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # First: the poll picks a stored key by project id, so a tag must be the id by then.
    _resolve_named_project(args)
    _poll(args)
    _adopt_keys(args)
    try:
        return COMMANDS[args.command](args)
    except NoSession as exc:
        # Never a 401 traceback: the shared layout, with the one command that fixes it.
        _stopped(args, "the sign-in is not valid", _no_session_why(exc),
                 output_mod.Step(f"{PROG} login", "sign in again"))
        return EXIT_NO_SESSION
    except Unreachable as exc:
        _stopped(args, "the server could not be reached", str(exc) or "no answer from the server",
                 output_mod.Step(f"{PROG} doctor", "check the server address and your connection"))
        return EXIT_UNREACHABLE
    except Refused as exc:
        # The server's own words, unedited (D8). Its `hint` is already the machine-readable
        # next step, and re-wording it here would be a second definition of the rule.
        why, fix = str(exc.detail), (str(exc.hint) if exc.hint else
                                     "change what the server names, then run the same command again")
        unmatched = getattr(args, "project_unmatched", None)
        if unmatched and (exc.status, why) in _PROJECT_REFUSALS:
            why, fix = _unmatched_project(*unmatched)
        out_mod.fail(f"{_name(args)} was refused by the server.", why, fix)
        return EXIT_REFUSED


#: How the server refuses a project the caller cannot reach: the read routes, and the app map
#: post, which answers an unknown project as one the key may not write.
_PROJECT_REFUSALS = frozenset({
    (404, "project not found"),
    (403, "write access on the project is required to post an app topology"),
})


def _unmatched_project(value: str, source: str, rows) -> tuple[str, str]:
    """`(why, fix)` for a named project that is no readable project's id or tag."""
    known = sorted(setup_mod.label(p) for p in (rows if isinstance(rows, list) else [])
                   if isinstance(p, dict))
    listed = ", ".join(known[:output_mod.LIST_LIMIT])
    if len(known) > output_mod.LIST_LIMIT:
        listed += f", and {len(known) - output_mod.LIST_LIMIT} more"
    return (f"project not found: {value!r}, from {source}, is no project you can read",
            f"set {source} to a project's id or tag. You can read: {listed or 'none'}")


def _no_session_why(exc: NoSession) -> str:
    if exc.have_key and exc.act:
        return (f"`{PROG} {exc.act}` needs a signed-in session, not an API key; it acts as you "
                f"and an API key names an agent")
    return str(exc.why) or "session expired"


def _stopped(args, reason: str, why: str, step) -> None:
    """A command that stopped partway, printed in the shared layout (never a traceback)."""
    cmd = str(getattr(args, "command", "") or "command")
    out = output_mod.Output(
        result=f"{PROG} {cmd} stopped: {reason}.",
        problems=[output_mod.Problem(why, step)],
        details=[output_mod.Detail("Stopped at", f"contacting the server for {PROG} {cmd}")],
        next=[step])
    output_mod.emit(out, sys.stderr)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
