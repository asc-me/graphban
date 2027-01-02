"""The `gbfleet` command line entry point.

Commands land as the slices of PRD-22 do. `up` is here (GRPH-448); `stop`, `ps` and
`orphans` arrive with the stdio MCP server (GRPH-450).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from . import adopt as adopt_mod
from .adapters import (ADAPTERS, AdapterError, Tuning, checked_tuning, model_company, reports_tokens,
                       resolve)
from .client import (ALLOWED_TOOLS, Graphban, NotPermitted, ObservationRefused, ProtocolError,
                     ServerUnreachable, ToolFailed)
from . import doctor
from . import server_compat
from . import drain as drain_mod
from .drain_outcome import touchpoints_name_no_file
from . import service as service_mod
from . import surface as surface_mod
from . import teardown as teardown_mod
from .lock import RepoLocked, describe_holder
from .outage import RestartWait
from .seat import Seat, codes_from_text, parse_seat_line
from dataclasses import replace

from .spawn import Launch
from .state import NotARepository
from .lock import hold
from .mcp import Fleet, serve, read_preferences
from .mcp import RESOLVE_READS, Unresolved, resolve_project as resolve_project_here
from .state import repo_root
from .supervisor import (
    DEFAULT_MAX_WORKERS, Limits, Merger, Wave, resolve_wave_base, saved_host_id, up,
)
from .tiers import LaneTiers, TierTable
from . import matrix as matrix_mod
from .watchdog import STALL_AFTER_S
from . import spend as spend_mod
from . import watcher as watcher_mod
from .until import PLANNER_TOOLS, emit as emit_until, run as run_until
from .worktree import BaseBranchNotFound, Worktree, default_ref, remote_for

_DESCRIPTION = """\
Spawn and retire Graphban fleet members on this machine.

gbfleet holds no authority of its own: it can only launch a process holding a seat
the Graphban server issued, to do work the Graphban server arbitrates.
"""

#: Substituted into the child's argv. All of them are PATHS. Nothing carrying a
#: credential is ever passed as an argument, because argv is readable by every process
#: on the machine — the seat code lives in the instruction file and the API key in the
#: MCP config, both 0600. Declining to sandbox (D-k) is not the same as publishing a
#: live credential to `ps`.
PLACEHOLDERS = ("{seat_file}", "{instruction_file}", "{worktree}", "{branch}")

API_KEY_ENV = "GBFLEET_API_KEY"

#: `ALLOWED_TOOLS` stays two reads (P30 G5). Resume (D9) needs item status so a
#: salvage branch is reused without the caller injecting `items=`. `search_items`
#: is a read. `release_item` is the GRPH-850 reap verb: mcp/`up` construct this
#: client and pass it to `_reap_exited`, and without it a wall-clock death left
#: the row `in_progress` so `choose_resume` skipped the salvage. The supervisor
#: table is still two reads; this set is the CLI/MCP process. The server still
#: bounds `release_item` by role (the dead child's worker id).
#:
#: `get_context` is the GRPH-1012 base read. Step 2 of the three rules that name the ref a
#: child is cut from is the project's MEASURED `gitops.base_branch`, and `get_context` is
#: the only way to ask for it. A read, like the other two named here — and `ALLOWED_TOOLS`
#: above stays the supervisor's own two, which `test_supervisor.py` pins.
#:
#: `get_item_details` is the GRPH-1053 landed-commit read. `up` and `mcp` watch with this
#: set; `until`'s planner client already had the read and `up` did not, so a reap on `up`
#: could not see a fix already in the trunk and pushed the rework onto the branch that fix
#: uses. A read, same as `search_items`. `ALLOWED_TOOLS` stays the supervisor's own two.
SPAWN_READS: frozenset[str] = ALLOWED_TOOLS | frozenset(
    {"search_items", "release_item", "get_context", "get_item_details",
     # GRPH-1424: the reap reads `build.generated_files` for the undeclared-file hold.
     "get_rule_toggles"})

#: What `up --merge` needs beyond `SPAWN_READS` (GRPH-846): the item and its attestations,
#: the dependency rows, and ONE write — the receipt naming the merge commit. Only under the
#: flag; a plain `up` keeps the two-reads-plus-search client it has always had. `update_item`
#: on a supervisor is the widening PRD-22 §4 warns about, and it is here because the operator
#: asked for the merge by name and the receipt is the half that makes the merge visible to
#: the ledger. The server still bounds what that call may write by role.
MERGE_TOOLS: frozenset[str] = frozenset({"get_item_details", "related_work", "update_item"})
#: The scripting surface (GRPH-1977): `prd-coverage`, `fleet-status` and `decompose --preview`.
#: `decompose_prd` is held only so the preview can read; `Graphban.decompose_preview` always
#: sends `create=False`. No grill answer, `sign_off` or approval is reachable from here.
SCRIPTING_READS: frozenset[str] = frozenset({"prd_coverage", "fleet_status", "decompose_prd"})
#: `bench run` reads a reviewer's verdict off its scratch item and does nothing else there.
BENCH_VERDICT_READS: frozenset[str] = frozenset({"get_item_details"})

_MERGE_HELP = (
    "finish the merge for items whose fleet.sign_off attestation names a commit — the "
    "reviewer's sign-off is the handoff, not the moment this process watched the item "
    "leave review. Only when the PR head is the reviewed commit, CI attested suite_green "
    "on it, and the forge reports it MERGEABLE/CLEAN. Scoped to --prd or --line when given; hold "
    "deps bypass the scope. Default off (GRPH-846, GRPH-880)")



def _env_window() -> float | None:
    """`GBFLEET_REGISTRATION_WINDOW` as seconds, or None to use the adapter's own window
    (GRPH-1400). A value that is not a positive number is ignored rather than fatal: a bad
    environment variable should not stop a drain from starting."""
    raw = os.environ.get("GBFLEET_REGISTRATION_WINDOW", "").strip()
    try:
        value = float(raw) if raw else None
    except ValueError:
        return None
    return value if value and value > 0 else None


#: `until --max-children standing`: no total, only the guard on fruitless children (GRPH-2993).
STANDING = "standing"


def _max_children(raw: str) -> "int | str":
    """`--max-children` for `until`: a number, or `standing`."""
    if raw.strip().lower() == STANDING:
        return STANDING
    try:
        return int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{raw!r} is neither a number nor `{STANDING}`") from None


def until_limits(args) -> Limits:
    """The `Limits` an `until` argv asks for."""
    standing = args.max_children == STANDING
    return Limits(
        max_workers=args.max_workers,
        max_children=Limits.max_children if standing else args.max_children,
        standing=standing,
        child_wall_clock=args.child_wall_clock,
        quiet_after=args.quiet_after,
        registration_window=args.registration_window,
        subagents=args.subagents,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gbfleet",
        description=_DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # The version alone, last on the line: an installed `gban` reads the final word as the
    # version. The source commit is on the drain's start line and in `doctor` (GRPH-2916).
    parser.add_argument("--version", action="version", version=f"gbfleet {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    run = sub.add_parser(
        "up",
        help="run one wave: spawn a child per seat, wait, reap",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "The command after -- runs once per seat, with these substituted:\n"
            "  " + "  ".join(PLACEHOLDERS) + "\n\n"
            "Example:\n"
            "  gbfleet up --server https://cloud.agentldgr.dev --seats-file seats.txt \\\n"
            "      --adapter claude -- claude --mcp-config {seat_file} -p {instruction_file}\n\n"
            "The API key comes from $" + API_KEY_ENV + " and the seats from a file, never\n"
            "from argv: both are credentials, and argv is world-readable."
        ),
    )
    run.add_argument("--repo", default=".", help="repository to supervise (default: cwd)")
    run.add_argument("--server", required=True, help="Graphban base URL")
    run.add_argument("--project", default="", help="the Graphban project this fleet works; named on every call so a credential spanning several projects lands where the seats were minted (GRPH-718)")
    run.add_argument(
        "--seats-file", required=True, help="one enrolment code per line; '-' reads stdin"
    )
    run.add_argument(
        "--adapter",
        required=True,
        help="which vendor to run: " + ", ".join(sorted(ADAPTERS)) + ". Named, never "
        "inferred: a fleet whose composition nobody chose defeats the one thing the "
        "supervisor can enforce. With a trailing -- command, this is only a label.",
    )
    run.add_argument(
        "--binary",
        default=None,
        help="override the resolved path for --adapter (skips the PATH lookup, not the "
        "version check)",
    )
    run.add_argument(
        "--model", default="",
        help="the model each child runs (passed to the adapter); empty leaves the vendor's "
             "default. Ignored with a trailing -- command",
    )
    run.add_argument(
        "--mcp-server", action="append", default=[], metavar="NAME",
        help="share one of YOUR MCP servers with each child, by exact name (e.g. context7). "
             "Repeatable. Exact names only — no patterns — and an unknown name refuses the "
             "run. Unions with the repo's .gbfleet/servers. Sharing a server shares its "
             "credential")
    run.add_argument(
        "--allow", action="append", default=[], metavar="NAME",
        help="let children run this command despite the default deny-list (e.g. psql for "
             "local container checks). Repeatable")
    run.add_argument(
        "--deny", action="append", default=[], metavar="NAME",
        help="add a command to the deny-list children get a refusing stub for. Repeatable")
    run.add_argument("--wave", default="wave", help="wave name, used in branch names")
    run.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS)
    run.add_argument("--max-children", type=int, default=8)
    run.add_argument("--child-wall-clock", type=float, default=3600.0)
    run.add_argument("--registration-window", type=float, default=_env_window(),
        help="seconds a child gets to register before it is killed as never_registered (default: the adapter's own window, 240s for claude, else 90s; env GBFLEET_REGISTRATION_WINDOW)")
    run.add_argument("--workspace", default=None, help="where worktrees go")
    run.add_argument(
        "--debug",
        action="store_true",
        help=(
            "ask each vendor to write a debug log beside its stdout, and emit a per-poll "
            "reading of what every child is producing. Adapters with no debug flag "
            "(cursor-agent, gbagent) are named on the summary rather than passed over"
        ),
    )
    run.add_argument(
        "--quiet-after",
        type=float,
        default=Limits.quiet_after,
        help=(
            "seconds of no output before a child is REPORTED as quiet (default: "
            f"{Limits.quiet_after:.0f}). Nothing is stopped on it — a child inside one "
            "long tool call is legitimately silent"
        ),
    )
    run.add_argument("--merge", action="store_true", default=False, help=_MERGE_HELP)
    run.add_argument(
        "--base", default=None, metavar="BRANCH",
        help="cut children from origin/BRANCH instead of the remote's default ref (GRPH-847). "
             "Refuses at startup when the branch does not exist on the remote",
    )
    run.add_argument(
        "argv", nargs=argparse.REMAINDER, help="-- followed by the command to run per child"
    )

    review_test = sub.add_parser(
        "review-test",
        help="run one local test for the spec reviewer under its limits (no network, no "
             "secrets, temporary folder only, 5 minutes); arguments after `--` are the command",
        add_help=False,
    )
    # parse_args runs before review_test.main, so every option it documents is declared here;
    # one that is not is refused as an unrecognized argument before `main` sees it.
    review_test.add_argument(
        "--timeout", type=float, default=None, metavar="S",
        help="a shorter time limit in seconds; more than 300 is still 300",
    )
    review_test.add_argument("argv", nargs=argparse.REMAINDER)

    doc = sub.add_parser(
        "doctor",
        help="check everything that can be checked before a child is spawned",
        description=(
            "Answers the questions that otherwise cost a wave: does this repository "
            "commit a seat path, can a credential file be kept private on this "
            "filesystem, is the vendor binary in range, does the server accept this "
            "key. Reports PASS, FAIL and UNKNOWN — a check that could not run is not "
            "a check that passed."
        ),
    )
    doc.add_argument("--repo", default=".", help="repository to check (default: cwd)")
    doc.add_argument("--workspace", default=None, help="where worktrees would go")
    doc.add_argument("--adapter", default="", help="vendor you intend to run")
    doc.add_argument(
        "--model", default="",
        help=(
            "with --adapter qwen-code, run one minimal prompt and PASS only when "
            "Qwen Code's usage record names this model (GRPH-2662). Other adapters "
            "ignore it. An unreadable record is UNKNOWN, not PASS"
        ),
    )
    doc.add_argument("--server", default="", help="Graphban base URL")
    doc.add_argument("--project", default="", help="the Graphban project this fleet works; named on every call so a credential spanning several projects lands where the seats were minted (GRPH-718)")
    doc.add_argument("--matrix", default="", help="path to a preference matrix (PRD-37); default is the one shipped with gbfleet")
    doc.add_argument("--seats-file", default=None, help="seats file `up` would read")

    surf = sub.add_parser(
        "surface",
        help="compare the skills and MCP servers each harness would hand a child",
        description=(
            "Reads what a child of each installed harness actually loads — skills and "
            "MCP server names, never URLs or credentials — and prints where the lists "
            "differ. With --server, --project and $GBFLEET_API_KEY, stores the report "
            "for the Harness page. A harness that could not be read is 'not checked', "
            "not an empty list. `gbfleet doctor` runs this same check."
        ),
    )
    surf.add_argument("--repo", default=".", help="repository whose project skills count (default: cwd)")
    surf.add_argument("--server", default="", help="Graphban base URL; with --project, store the report")
    surf.add_argument("--project", default="", help="project the Harness page should show this on")

    stdio = sub.add_parser(
        "mcp",
        help="serve spawn/stop/ps/orphans over stdio, for a planner to drive",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Speaks JSON-RPC on stdin/stdout. There are no HTTP routes here and no\n"
            "credential: authentication is process ownership — the planner speaks over a\n"
            "pipe to a child it launched.\n\n"
            "`spawn` starts ONE child and takes no count. Mint a seat per child and call\n"
            "it once each; you already hold the Graphban server, so deciding how many is\n"
            "yours."
        ),
    )
    stdio.add_argument("--repo", default="", help="repository to supervise (default: the checkout around cwd)")
    stdio.add_argument("--server", required=True, help="Graphban base URL")
    stdio.add_argument("--project", default="", help="the Graphban project this fleet works; named on every call so a credential spanning several projects lands where the seats were minted (GRPH-718). Default: the project whose repository the checkout around cwd is (remote, then directory name); refused when none or several match (GRPH-2688)")
    stdio.add_argument("--matrix", default="", help="path to a preference matrix (PRD-37); default is the one shipped with gbfleet")
    stdio.add_argument("--workspace", default=None, help="where worktrees go")
    stdio.add_argument(
        "--mcp-server", action="append", default=[], metavar="NAME",
        help="share one of YOUR MCP servers with each child, by exact name (e.g. context7). "
             "Repeatable. Exact names only — no patterns — and an unknown name refuses the "
             "run. Unions with the repo's .gbfleet/servers. Sharing a server shares its "
             "credential")
    stdio.add_argument(
        "--allow", action="append", default=[], metavar="NAME",
        help="let children run this command despite the default deny-list (e.g. psql for "
             "local container checks). Repeatable")
    stdio.add_argument(
        "--deny", action="append", default=[], metavar="NAME",
        help="add a command to the deny-list children get a refusing stub for. Repeatable")
    stdio.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS)
    stdio.add_argument("--child-wall-clock", type=float, default=3600.0,
        help="per-child wall-clock cap in seconds (default 3600). A spawn can override per-child via child_wall_clock=...")
    stdio.add_argument("--registration-window", type=float, default=_env_window(),
        help="seconds a child gets to register before it is killed as never_registered (default: the adapter's own window, 240s for claude, else 90s; env GBFLEET_REGISTRATION_WINDOW)")
    stdio.add_argument(
        "--tier", action="append", default=[], metavar="NAME=ADAPTER[:MODEL[@EFFORT]]",
        help="what a tier means on this machine, e.g. cheap=gbagent:qwen3.6:35b-a3b-coding-mtp-det, "
             "frontier=claude:opus or s=claude:fable@high (tiers: cheap < frontier < s); repeatable. spawn(tier=...) resolves through it (PRD-36). "
             "Fixed for the life of the process",
    )

    svc = sub.add_parser(
        "service",
        help="run a drain under launchd / systemd --user / Task Scheduler, so it outlives "
             "your terminal",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Installs `gbfleet until` as a user-domain service. Everything after the "
            "subcommand is passed to `until` unchanged, so `gbfleet until --help` stays the "
            "authority on its own flags. `install --name X` with no arguments after it "
            "reloads the unit already written for X — the command `status` prints when "
            "that unit is installed but not loaded — and refuses when no such unit exists.\n\n"
            "`restart <name>` reloads that unit with bootout and bootstrap and returns "
            "in a few seconds, or once a busy drain has stopped its children (it waits up to "
            f"{service_mod.UNLOAD_WINDOW:.0f}s, then exits 1 and says the unit is not loaded). "
            "`launchctl kickstart -k` on a job in \"spawn scheduled\" "
            "hangs until ThrottleInterval (the poll) elapses, with no `until` process; "
            "do not use it.\n\n"
            "The API key is read from $" + API_KEY_ENV + " at install time and written to an "
            "owner-only file the unit references. It is NEVER put in the unit itself: a unit "
            "file is world-readable.\n\n"
            "User domain only — LaunchAgent, systemd --user, or Task Scheduler (schtasks) on "
            "Windows. A root / Session-0 installer is a different program with different "
            "failure modes, and even the server's has never been walked privileged."),
        epilog=(
            "Example:\n"
            "  gbfleet service install -- --repo /srv/graphban --server http://box:8080 \\\n"
            "      --project graphban --adapter claude --max-workers 2\n"
            "  gbfleet service status\n"
            "  gbfleet service restart <name>\n"
            "  gbfleet service uninstall\n"),
    )
    svc_do = svc.add_subparsers(dest="act", metavar="ACT")
    svc_install = svc_do.add_parser(
        "install", help="write the unit, load it, and check it is actually running",
        add_help=False)
    svc_install.add_argument(
        "--name", default=None,
        help=f"one service per name (default {service_mod.DEFAULT_NAME}, or the first free "
             f"{service_mod.DEFAULT_NAME}-N when {service_mod.DEFAULT_NAME} drains another "
             "repository or project), so two clones of a repository can each have a drain. "
             "A name given here that drains another repository or project is refused")
    svc_install.add_argument(
        "--dry-run", action="store_true",
        help="print the unit that WOULD be written and change nothing. Read it before you "
             "trust it; that is the whole point of a file on disk")
    svc_install.add_argument(
        "--every", type=int, default=service_mod.RESTART_SEC, metavar="SECONDS",
        help=f"how often the drain looks for work (default {service_mod.RESTART_SEC}s). "
             "`until` exits when the backlog is empty, so this is the polling interval — and "
             "every cycle registers one planner agent, which is why the default is minutes "
             "rather than seconds")
    svc_install.add_argument(
        "--on-notify", default=None, metavar="COMMAND",
        help="run COMMAND (split like a shell line, not run through one) once per drain notice, with the notice as JSON on "
             "stdin (prd, outcome, open, sent_at). A non-zero exit is logged and the drain "
             "carries on; a hook still running after 30s is killed")
    svc_install.add_argument(
        "--credential", default="", metavar="SERVICE",
        help="load the key file of an already-installed service (e.g. drain) instead of "
             f"writing <name>.env from ${API_KEY_ENV}. No key is copied, and uninstalling "
             "this unit never deletes the borrowed file")
    svc_install.add_argument(
        "--drain", default="", metavar="DRAIN",
        help="install a drain-record service (GRPH-2395): the unit runs `until --drain "
             "DRAIN`, which reads the record's scopes every cycle. Same as putting --drain "
             "after `--`")
    svc_install.add_argument("rest", nargs=argparse.REMAINDER,
                             help="arguments for `gbfleet until`")
    svc_restart = svc_do.add_parser(
        "restart",
        help="reload a drain without waiting on launchd's spawn throttle "
             "(not `launchctl kickstart -k`)")
    svc_restart.add_argument(
        "name", nargs="?", default=service_mod.DEFAULT_NAME,
        help=f"the service (default {service_mod.DEFAULT_NAME})")
    svc_status = svc_do.add_parser("status", help="installed? running? and with which PATH?")
    svc_status.add_argument(
        "--name", default=None,
        help="one drain. Without it, EVERY drain installed here — an operator who ran "
             "`--name nightly` and forgot has a service this program wrote and cannot see")
    svc_clear = svc_do.add_parser(
        "clear-spend",
        help="a person's act: stop finished children with no token report blocking a "
             "standing watcher's starts (GRPH-P115 D2). The watcher's notice names every "
             "attempt; one call clears all of them (GRPH-2737)")
    svc_clear.add_argument("--name", default=service_mod.DEFAULT_NAME,
                           help="the watcher service, as given to `install --name`")
    svc_clear.add_argument(
        "--list", action="store_true",
        help="print the unreported attempts in the last 24 hours and clear nothing")
    svc_clear.add_argument(
        "attempt", nargs="*",
        help="attempt ids the watcher's notice named; one call clears every id given")
    svc_remove = svc_do.add_parser(
        "uninstall",
        help="revoke the key minted for it (never a borrowed one, nor your own), then stop "
             "it and remove the unit AND the key file it wrote; exits 1, keeping the file, "
             "when that key could not be revoked")
    svc_remove.add_argument("--name", default=service_mod.DEFAULT_NAME)

    drn = sub.add_parser(
        "drain",
        help="create, remove, rekey or show the hosts of a drain",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "`create` clones a checkout for the PRD, mints a key limited to that PRD with your "
            "`gban` session, writes it to an owner-only file, and installs `gbfleet until` as a "
            "service (launchd / systemd --user). The key is named only by its id. Run with "
            "--dry-run first: it prints the same plan and the same `until` arguments, and "
            "writes, mints and installs nothing."),
        epilog=(
            "Example:\n"
            "  gbfleet drain create --prd GRPH-P96 --like drain --dry-run\n"
            "  gbfleet drain create --prd GRPH-P96 --like drain\n"),
    )
    drn_do = drn.add_subparsers(dest="act", metavar="ACT")
    drn_create = drn_do.add_parser(
        "create", help="checkout, minted PRD key, service — or, with --dry-run, the plan only")
    drn_create.add_argument("--prd", required=True, help="the PRD this drain works")
    drn_create.add_argument(
        "--like", default="", metavar="NAME",
        help="copy the `until` flags of this installed drain, read from its unit file. "
             "Explicit flags override them")
    drn_create.add_argument(
        "--repo", default="",
        help="an existing clean checkout of the same remote. Default: a new clone at "
             "<this checkout>-<prd lowercased>, marked as the drain's")
    drn_create.add_argument("--name", default="",
                            help="service name (default: the PRD id, lowercased)")
    drn_create.add_argument("--server", default="",
                            help="Graphban base URL (default: --like's, then `gban login`'s)")
    drn_create.add_argument("--project", default="", help="`until --project`")
    drn_create.add_argument("--adapter", default="", help="`until --adapter`")
    drn_create.add_argument("--tier", action="append", default=[], metavar="NAME=ADAPTER[:MODEL[@EFFORT]]",
                            help="`until --tier`; repeatable, replaces every copied --tier")
    drn_create.add_argument("--max-workers", type=int, default=None)
    drn_create.add_argument("--allow", action="append", default=[], metavar="NAME",
                            help="`until --allow`; repeatable, replaces every copied --allow")
    drn_create.add_argument("--merge", action="store_true", default=False, help=_MERGE_HELP)
    drn_create.add_argument("--every", type=int, default=service_mod.RESTART_SEC,
                            metavar="SECONDS", help="service restart interval")
    drn_create.add_argument("--dry-run", action="store_true",
                            help="print the plan; write no env file, mint no key, install nothing")
    drn_remove = drn_do.add_parser(
        "remove", help="uninstall the service, revoke its key (only by its recorded id), delete "
                       "its env file, and delete its checkout only when that is the drain's own "
                       "and holds nothing but caches")
    drn_remove.add_argument("name", help="the drain's service name")
    drn_rekey = drn_do.add_parser(
        "rekey", help="mint a new PRD-limited key, swap it in, restart, then revoke the old one "
                      "by its recorded id once the new one is in use (unless another drain "
                      "shares it)")
    drn_rekey.add_argument("name", help="the drain's service name")
    drn_status = drn_do.add_parser(
        "status",
        help="print one drain record's hosts, what each declares, and a run that "
             "has not joined it (GRPH-2600)",
    )
    drn_status.add_argument("record", help="the drain's name or id")
    drn_status.add_argument("--server", default="",
                            help="Graphban base URL (default: the server `gban login` recorded)")
    drn_status.add_argument("--project", default="", help="project id")

    until = sub.add_parser(
        "until",
        help="planner loop: mint, spawn, watch, until idle or a cap",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Planner-mode, in-process. Holds a planner key and the supervisor allowlist\n"
            "as two clients. Minting is just in time. Idle is no ready work, no unsigned\n"
            "review, and no live lease — not merely that the last child exited.\n\n"
            "Stdout: human lines, then one JSON object keyed on reason + exit."
        ),
    )
    until.add_argument(
        "--on", action="append", default=None, choices=watcher_mod.EVENTS,
        help="run as a standing watcher for one event instead of one drain: each cycle reads "
             "the server and starts `until --prd` for each approved, opted-in PRD with tasks "
             "and no drain running; `wait-decision` runs the answer skill on each open "
             "wait:decision, leaving it open when the sources do not decide; `stuck` starts one "
             "unstick child per stuck drain and reason; review-ready starts a review-only child "
             "for a review item nothing else owns (GRPH-P115 D1); ruling-wanted starts an "
             "arbiter, on a key limited to the question, for each question already handed to "
             "a person while the project's arbiter switch is on (GRPH-3110); target-moved "
             "fetches each contribution target branch at most every 30 minutes and records "
             "how far behind and whether a trial merge conflicts (GRPH-3561); spec-review starts a "
             "reviewer, on a key limited to one spec, for each spec waiting for its security "
             "review (GRPH-3468)")
    until.add_argument(
        "--all-projects", action="store_true",
        help="with --on ruling-wanted only: one watcher for every project on the server. It "
             "needs no --repo, takes the arbiter model from the server, and starts a child per "
             "wanted question in the server's order until the server's limit is reached "
             "(GRPH-3431). Not with --project or --model")
    until.add_argument(
        "--include-unopted", action="store_true",
        help="with --on prd-approved: also take approved PRDs with open work that have not "
             "been opted in to a standing watcher, on the same terms as opted-in ones (one "
             "drain per clone per cycle). A PRD a person turned off still holds, and this "
             "never turns on merging: a drain merges only when its PRD's opt-in says merge "
             "(GRPH-2585)")
    until.add_argument(
        "--cap", type=int, default=None, metavar="TOKENS",
        help="optional. A standing watcher's spend cap: tokens its children may spend in any "
             "rolling 24 hours, read from the server's attempt records. Omit it and only a "
             "limit the org or the deployment states applies; with none stated there is no "
             "spend cap. When both this and the org's limit are set, the lower of it and the "
             "org's limit binds. At the cap the watcher starts nothing, posts a notice naming "
             "which limit stopped it, and lets running children finish (GRPH-P115 D2)")
    until.add_argument(
        "--strict-spend", action="store_true",
        help="with --on: children that finish with no token report block new starts until a "
             "person clears every one of them with `gbfleet service clear-spend` (one call "
             "takes several attempt ids; `--list` shows the window and clears nothing). "
             "Without it (the default) that spend is unknown, counted as 0 toward the cap, "
             "and warned about once per attempt while work continues (GRPH-2713)")
    until.add_argument("--repo", default=".", help="repository to supervise (default: cwd)")
    until.add_argument("--server", required=True, help="Graphban base URL")
    until.add_argument("--project", default="", help="the Graphban project this fleet works; named on every call so a credential spanning several projects lands where the seats were minted (GRPH-718)")
    until.add_argument("--matrix", default="", help="path to a preference matrix (PRD-37); default is the one shipped with gbfleet")
    until.add_argument(
        "--seats-file", default=None,
        help="optional pre-minted enrolment codes, consumed before minting",
    )
    until.add_argument(
        "--adapter", default="",
        help="which vendor to run: " + ", ".join(sorted(ADAPTERS))
             + " (required except with --on target-moved, which starts no child)",
    )
    until.add_argument("--binary", default=None, help="override the resolved path for --adapter")
    until.add_argument(
        "--model", default="",
        help="the model --adapter runs when no --tier names one: every review child, and a "
             "build child at an unmapped tier. Empty leaves the vendor's default, and those "
             "children's sign-offs then read `model undeclared` (GRPH-3117). Ignored with a "
             "trailing -- command",
    )
    until.add_argument("--wave", default="wave", help="wave name, used in branch names")
    until.add_argument("--max-workers", type=int, default=DEFAULT_MAX_WORKERS)
    until.add_argument(
        "--subagents", type=int, default=None, metavar="N",
        help="tell each child it may start at most N vendor subagents (0 = none). Written "
             "into the instruction only; omitted leaves the instruction unchanged",
    )
    until.add_argument(
        "--request", choices=["cheap", "frontier"], default=None,
        help="tier to REQUEST on each delegation this loop writes (PRD-35/36); default follows "
             "the brief's suggestion. Observational: the child declares what it actually is",
    )
    until.add_argument(
        "--lane-tier", action="append", default=[], metavar="LANE=TIER",
        help="request every delegation in LANE (frontend, backend, mixed) at TIER (cheap, "
             "frontier or s), repeatable (GRPH-2913). Outranks --request for that lane; other "
             "lanes keep --request, else the brief's suggestion. A bounce's needs_tier and a "
             "block parent still outrank it. E.g. --lane-tier frontend=frontier",
    )
    until.add_argument(
        "--tier", action="append", default=[], metavar="NAME=ADAPTER[:MODEL[@EFFORT]]",
        help="what a tier means on this machine (PRD-36 D6), repeatable; cheap, frontier or s "
             "(e.g. s=claude:fable@high). When the requested tier is mapped here its adapter "
             "runs the child; otherwise --adapter does. An s delegation with no S cell here "
             "(no --tier s=..., no tier-s matrix row) runs as frontier and the drain says so once",
    )
    until.add_argument(
        "--prd", default="",
        help="scope the wave to ONE PRD's items. Without it the loop drains every ready item "
             "in the project, and `backlog` is no defence — backlog is claimable by design "
             "(GRPH-397). Needs a credential with the `fleet` tool tier to be advertised")
    until.add_argument(
        "--line", nargs="?", const="", default=None, metavar="LINE",
        help="drain the project's maintenance line (GRPH-1697): claims, reviews and exits on "
             "line items only. Bare `--line` is the project's line; a line id names it. "
             "Exclusive with --prd. Runs in its own clone: one supervisor lock per checkout, "
             "so do not start it on a checkout a --prd drain holds")
    until.add_argument(
        "--drain", default="", metavar="DRAIN",
        help="run the scopes a drain RECORD names (GRPH-2395): read at the start of every "
             "cycle, so a scope added with add_to_drain is run on the next cycle with no "
             "restart and no new key. Exclusive with --prd, --line and --seats. Without it, "
             "--prd and --line create or reuse their own one-scope record and run as before")
    until.add_argument(
        "--mcp-server", action="append", default=[], metavar="NAME",
        help="share one of YOUR MCP servers with each child, by exact name (e.g. context7). "
             "Repeatable. Exact names only — no patterns — and an unknown name refuses the "
             "run. Unions with the repo's .gbfleet/servers. Sharing a server shares its "
             "credential")
    until.add_argument(
        "--allow", action="append", default=[], metavar="NAME",
        help="let children run this command despite the default deny-list (e.g. psql for "
             "local container checks). Repeatable")
    until.add_argument(
        "--deny", action="append", default=[], metavar="NAME",
        help="add a command to the deny-list children get a refusing stub for. Repeatable")
    until.add_argument(
        "--budget", type=int, default=None, metavar="TOKENS",
        help="end the wave once the children that REPORT their usage have spent this many "
             "tokens. Refused up front when the adapter reports nothing, because a cap that "
             "can never be exceeded never fires")
    until.add_argument(
        "--dry-run", action="store_true",
        help="print what this wave WOULD delegate and exit, without minting a seat or cutting "
             "a worktree. The scoping bug existed for exactly as long as nobody could see the "
             "plan. With --on review-ready, prints which item would be reviewed and on what "
             "kind of seat; the other --on events refuse it")
    until.add_argument(
        "--acknowledge-reach", default=None, metavar="ITEM[,ITEM]",
        help="pass acknowledge_reach=true on the delegate call for these items only "
             "(comma-separated). A repo-only item whose text names credential UI is refused "
             "until the delegator says it read those lines; items not named are unchanged, "
             "and a run without this flag sends no acknowledge_reach (GRPH-1311). The dry "
             "run lists the same ids and does not delegate")
    until.add_argument(
        "--entitlement", action="append", default=[], metavar="ADAPTER=ID",
        help="an entitlement id the adapter runs on (PRD-62); repeatable. The wave declares it "
             "at register_agent and reports spawn_start, registered, limit_hit and spawn_failed "
             "for it. Off a capacity-routing plan the wave runs as it does without the flag",
    )
    until.add_argument(
        "--max-children", type=_max_children, default=Limits.max_children,
        metavar="N|standing",
        help="how many items this run may spawn children for, in total (default: 8). "
             "`standing` sets no total: the run goes on while there is ready work and stops "
             "spawning only after 8 exited children in a row delivered nothing, or 8 for one "
             "item. A standing watcher (--on prd-approved) passes `standing` to the drain it "
             "starts unless its own argv names a number")
    until.add_argument("--child-wall-clock", type=float, default=3600.0)
    until.add_argument("--registration-window", type=float, default=_env_window(),
        help="seconds a child gets to register before it is killed as never_registered (default: the adapter's own window, 240s for claude, else 90s; env GBFLEET_REGISTRATION_WINDOW)")
    until.add_argument("--workspace", default=None, help="where worktrees go")
    until.add_argument("--debug", action="store_true")
    until.add_argument(
        "--quiet-after", type=float, default=Limits.quiet_after,
        help="seconds of no output before a child is REPORTED as quiet",
    )
    until.add_argument(
        "--stall-after", type=float, default=STALL_AFTER_S, metavar="SECONDS",
        help="exit non-zero with a `stall` event when nothing has progressed for this long "
             "and no child is live, so the service manager restarts the process; 0 disables "
             "(GRPH-1179). `kill -USR1 <pid>` dumps every thread's stack to the log",
    )
    until.add_argument(
        "--on-notify", default=None, metavar="COMMAND",
        help="run COMMAND once per drain notice with the notice as JSON on stdin "
             "(`gbfleet service install --on-notify` sets this)")
    until.add_argument("--merge", action="store_true", default=False, help=_MERGE_HELP)
    until.add_argument(
        "--allow-outside-review", action="store_true", default=False,
        help="with --on review-ready, also review outside items (request_review: a pull "
             "request built somewhere else), each in a throwaway container with no home "
             "folder, no GitHub login and no Docker socket; needs Docker 28+ and the claude "
             "adapter (GRPH-3053). Without it an outside item is never reviewed here")
    until.add_argument(
        "--prd-merge", dest="merge_prds", default="", metavar="PRD[,PRD...]",
        help="with --drain --merge, land only these PRDs' items for the whole process; the "
             "record's other PRDs open PRs and stop. Frozen at spawn. Named so it does not "
             "share a prefix with --merge: --merg stays --merge")
    until.add_argument(
        "--follow-watcher-merge", action="store_true", default=False,
        help="with --drain --merge, re-read each PRD scope's watcher_merge every cycle and "
             "land only the ones that are on. A PRD added or turned off while this process "
             "runs is picked up on the next cycle. A standing watcher passes this instead of "
             "a frozen --prd-merge list (GRPH-2729)")
    until.add_argument(
        "--base", default=None, metavar="BRANCH",
        help="cut children from origin/BRANCH instead of the remote's default ref, and "
             "target PRs at that branch. For PRDs whose slices are sequential (S1→S2→S3): "
             "each slice lands on the integration branch and unblocks the next. Refuses at "
             "startup when the branch does not exist on the remote (GRPH-847)",
    )
    until.add_argument(
        "argv", nargs=argparse.REMAINDER, help="-- followed by the command to run per child"
    )

    td = sub.add_parser(
        "teardown",
        help="remove a FINISHED drain: service, key file, seats, worktrees, workspace, clone",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Reads the clone, server, PRD and wave out of the installed unit, then refuses —\n"
            "naming each cause and deleting nothing — while the PRD has next, backlog,\n"
            "in_progress or review items, a PR from one of the clone's branches is still open,\n"
            "the service is mid-run, a local branch has a commit on no remote, the clone or\n"
            "any registered worktree (inside or outside <clone>-gbfleet/) has uncommitted\n"
            "work, a process has the clone open, or the repository lock is held. Unknown is a\n"
            "refusal too. `.gbfleet/servers` and uv.lock drift do not block.\n\n"
            "There is no --force: push or discard, then run it again.\n\n"
            "Then, in order: retire the wave's seats, revoke the key minted for this drain (a\n"
            "borrowed key, or one gbfleet has no record of minting, is never revoked),\n"
            "uninstall the service (unit + key file; the file is kept if the revoke fails),\n"
            "reap every registered worktree, delete <clone>-gbfleet/ and the clone."
        ),
    )
    td.add_argument("--name", required=True, help="the service name the drain was installed as")
    td.add_argument("--prd", default="",
                    help="the PRD that must be finished (default: the drain's own --prd)")
    td.add_argument("--dry-run", action="store_true",
                    help="print the plan and every refusal; change nothing")
    td.add_argument("--keep-clone", action="store_true",
                    help="do everything except delete the clone itself")

    chk = sub.add_parser(
        "check-touchpoints",
        help="run the PR touchpoint gate from inside a checkout, before moving an item to review",
        description=(
            "Lists files this checkout changed since the trunk that no declared touchpoint covers\n"
            "(the supervisor withholds the PR for those) and prints the update_item call that\n"
            "declares them. A file the project's build.generated_files rule ignores is not\n"
            "listed; while that rule is observing, the built-in list is used, matching the\n"
            "supervisor. With no seat to read the rule from, the built-in list is used and\n"
            "the output says the project's rule was not read. Exit 1 when any are outside;\n"
            "0 when the gate would pass."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    chk.add_argument("--declared", nargs="*", default=[],
                     help="the item's declared touchpoints (get_item_details)")
    chk.add_argument("--item", default="", help="the item id, for the printed update_item call")
    chk.add_argument("--path", default=".", help="the checkout to measure (default: here)")

    pre = sub.add_parser(
        "prereview",
        help="before moving an item to review: trunk conflicts, the bandit scan CI runs, and "
             "the quick checks the repo declares",
        description=(
            "Fetches the trunk and runs `git merge-tree --write-tree` of HEAD against it, then\n"
            "runs bandit (at each component's [tool.bandit] config) on the python files this\n"
            "checkout changed (GRPH-2903), then each `[[prereview.check]]` in .gbagent.toml\n"
            "whose `paths` a changed file matches (GRPH-3208). Exit 1 names the conflicted\n"
            "files, each finding as file:line rule, or each failing check with the lines it\n"
            "printed; fix them before update_item status=review. Exit 2 when a check could\n"
            "not run: that is not clean, say so in the item's evidence. 0 when clean."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pre.add_argument("--path", default=".", help="the checkout to check (default: here)")
    pre.add_argument("--base", default="",
                     help="the trunk ref, e.g. origin/main (default: the remote's HEAD)")

    pc = sub.add_parser(
        "piece",
        help="hand a block's pieces to subagents, from the block parent's worktree (plan, run)",
        description=(
            "For a block parent. Reads the block the drain left in this checkout.\n"
            "`plan` prints which pieces would run together and at which tier, and starts\n"
            "nothing. `run` starts one subagent per piece on its tier's lane (cheap unless\n"
            "the piece is marked higher), runs pieces whose touchpoints do not collide at\n"
            "the same time and the rest one after another, commits each finished piece with\n"
            "its Block-Piece line, and stops the subagents running when a file outside\n"
            "their pieces' paths changes. `run` exits 0 when every piece it was asked for\n"
            "is done, 1 when any came back or was not started, 2 when it could not run."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pc_do = pc.add_subparsers(dest="act", metavar="ACT")
    for name, text in (("plan", "print the order and tiers; start nothing"),
                       ("run", "start the subagents and wait for every piece")):
        one = pc_do.add_parser(name, help=text)
        one.add_argument("pieces", nargs="*", metavar="PIECE",
                         help="piece ids (default: every piece that may go to a subagent "
                              "and is not done)")
        one.add_argument("--path", default=".", help="the block's worktree (default: here)")
        one.add_argument("--tier", action="append", default=[], metavar="PIECE=TIER",
                         help="run this piece's subagent at TIER (cheap, frontier or s)")
        if name == "run":
            one.add_argument("--note", action="append", default=[], metavar="PIECE=TEXT",
                             help="the parent's notes for this piece's brief")
            one.add_argument("--widen", action="append", default=[], metavar="PIECE=PATH",
                             help="add PATH to this piece's paths for this run")
            one.add_argument("--wall-clock", type=float, default=None, metavar="SECONDS",
                             help="stop a subagent that runs longer (default 1800)")

    qled = sub.add_parser(
        "qwen-ledger",
        help="back-fill unreported qwen-code tokens from Qwen's usage ledger",
        description=(
            "A qwen-code child stopped before it finished `-o json` recorded no tokens,\n"
            "while ~/.qwen/usage still has every call (GRPH-2715). This reads the last N\n"
            "days of those attempts and posts the sums through the normal attempt path\n"
            "when exactly one session was written for that worktree during the attempt.\n"
            "Zero sessions, or more than one, are printed and not posted — a guess would\n"
            "store a number, and a zero would say the run was free.\n\n"
            "With no --attempts, the list comes from the server (attempts whose tokens are\n"
            "still null). --attempts is a JSONL file and wins over that list. --home is\n"
            "Qwen's runtime directory (default ~/.qwen; tests set it so a developer home\n"
            "is not read)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    qled.add_argument("--days", type=int, default=7,
                      help="how many days back to fill (default 7)")
    qled.add_argument("--attempts", default="",
                      help="JSONL of attempts; otherwise ask the server")
    qled.add_argument("--home", default="",
                      help="Qwen runtime directory (default ~/.qwen)")
    qled.add_argument("--server", default="", help="Graphban base URL")
    qled.add_argument("--project", default="", help="Graphban project id")

    rec = sub.add_parser(
        "recover",
        help="rebase a salvaged-but-real branch onto the trunk and propose it for one item",
        description=(
            "The route back for work left on a salvage branch (GRPH-1022). No wave ever proposes\n"
            "a salvage (GRPH-926); this is a person naming the item a branch's work belongs to.\n"
            "The branch is judged by every commit since it left the trunk, not by its tip: one\n"
            "whose commits name more than one item is refused, naming them. The source branch\n"
            "is never moved — its commits are replayed onto the trunk on gb/recover--<item>,\n"
            "which is pushed and opened as a draft PR. With no --branch, lists every unattended\n"
            "gb/ branch that carries a salvage anywhere in its history."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rec.add_argument("--branch", default="", help="the branch to recover")
    rec.add_argument("--item", default="", help="the item its work belongs to")
    rec.add_argument("--repo", default=".", help="the clone (default: here)")
    rec.add_argument("--base", default="",
                     help="the trunk ref to rebase onto (default: the remote's default branch)")
    rec.add_argument("--dry-run", action="store_true",
                     help="judge the branch and print what would be replayed; change nothing")

    arb = sub.add_parser(
        "arbiter",
        help="set up the whole-server arbiter on this machine (setup)",
        description=(
            "`gbfleet arbiter setup --server URL` reads the watcher's key from a hidden prompt\n"
            "or standard input (never an argument), checks it, the server and the arbiter\n"
            "model's harness, installs the one `arbiter` service and checks in once."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    arb_do = arb.add_subparsers(dest="act")
    arb_setup = arb_do.add_parser("setup", help="install the whole-server arbiter watcher here")
    arb_setup.add_argument("--server", default="", help="the Graphban server URL")

    ent = sub.add_parser(
        "entitlement",
        help="register the accounts this machine can launch (add, list, remove)",
        description=(
            "A local file outside any worktree: name, vendor, kind and launch handle per record,\n"
            "and no secret field. For api_key the handle is an environment-variable NAME."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ent_do = ent.add_subparsers(dest="act", metavar="ACT")
    ent_add = ent_do.add_parser("add", help="add a record")
    ent_add.add_argument("--json", default="", help="the record as a JSON object (overrides flags)")
    ent_add.add_argument("--name", default="")
    ent_add.add_argument("--vendor", default="")
    ent_add.add_argument("--kind", default="")
    ent_add.add_argument("--handle", default="")
    ent_do.add_parser("list", help="print name, vendor, kind and handle")
    ent_rm = ent_do.add_parser("remove", help="delete one record, leaving the others")
    ent_rm.add_argument("name")

    bench = sub.add_parser("bench", help="bench suites: manifest checks (validate)")
    bench_do = bench.add_subparsers(dest="act", metavar="ACT")
    bench_val = bench_do.add_parser(
        "validate",
        help="check that every task in a suite manifest discriminates",
        description=(
            "Build task: the check must fail at base_sha and pass at the reference solution.\n"
            "Review task: the planted-defect ref must make a check red, the clean ref green.\n"
            "One line per task; exit 1 if any task does not discriminate."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bench_val.add_argument("manifest", help="the suite manifest (TOML)")
    bench_val.add_argument("--repo", default=None,
                           help="the suite's git repository (default: here; for the shipped "
                                "template, a fixture repo built for this check)")
    bench_do.add_parser("list", help="name the shipped template suite, its version and task count")
    bench_har = bench_do.add_parser(
        "harvest",
        help="propose candidate tasks from the repo's merge history (writes nothing to the server)",
        description="Each merge's added or modified test files run 3 times at the first parent "
                    "(all red) and 3 times at the merge (all green). Dropped merges are listed "
                    "with flaky, green_at_parent, red_at_merge or no_tests.",
    )
    bench_har.add_argument("--repo", default=".", help="the git repository (default: here)")
    bench_har.add_argument("--branch", default="HEAD", help="the default branch to scan")
    bench_har.add_argument("--since", default="180d", help="how far back, e.g. 180d, 4w")
    bench_har.add_argument("--limit", type=int, default=50, help="most merges to scan")
    bench_har.add_argument("--sabotage-items", default="",
                           help="comma-separated item ids with a red sabotage: ranked first")
    bench_har.add_argument("--reviews", metavar="PAIRS", nargs="?", const="-", default=None,
                           help="build review tasks from our own send-backs: PAIRS is a JSON file "
                                "of {sent_back, signed_off, title?, item?}; with no file, the "
                                "pairs come from the server (--server, --project; --limit caps "
                                "how many are tried). A pair is kept only when the fix's test is "
                                "red on the first commit and green on the second")
    bench_har.add_argument("--server", default=None, help="Graphban base URL (--reviews with no file)")
    bench_har.add_argument("--project", default=None, help="project id (--reviews with no file)")
    bench_cmp = bench_do.add_parser("compare", help="show two baseline runs side by side")
    bench_cmp.add_argument("runs", nargs=2, metavar="RUN", help="two run ids (or record ids)")
    bench_cmp.add_argument("--server", required=True, help="Graphban base URL")
    bench_cmp.add_argument("--project", required=True, help="project id")
    bench_ad = bench_do.add_parser("adopt", help="post chosen harvested candidates to the repo suite")
    bench_ad.add_argument("ids", nargs="+", help="candidate ids from `bench harvest`, or review task "
                          "ids from `bench harvest --reviews` (both tasks of a pair go in together)")
    bench_ad.add_argument("--repo", default=".", help="the git repository (default: here)")
    bench_ad.add_argument("--server", required=True, help="Graphban base URL")
    bench_ad.add_argument("--project", required=True, help="project id")
    bench_ad.add_argument("--capability", default=None, help="PRD-41 capability leaf for every task (default: labelled from the files each merge changed; "
                          "a candidate with more than two such labels is refused unless you pass this, "
                          "which is your own choice of one label)")
    bench_ad.add_argument("--expected-version", type=int, default=None,
                          help="suite version to write against (default: read the current one)")
    bench_run = bench_do.add_parser(
        "run", help="run an adapter against a bench suite and post the baseline",
        description="Per build task: a worktree at base_sha with the check's tests held out, "
                    "a child under ordinary supervision, then the check with the tests restored.",
    )
    bench_run.add_argument("--suite", choices=("template", "repo", "all"), required=True)
    bench_run.add_argument("--adapter", required=True, help="vendor[:model]")
    bench_run.add_argument("--task", default=None,
                           help="run only this task id of the suite (a bench request's unit of work)")
    bench_run.add_argument("--quick", action="store_true",
                           help="plan only the suite's fixed quick sample and post it as a quick "
                                "baseline (GRPH-P113): template tasks marked quick = true and "
                                "repo-suite rows adopted with quick: true")
    bench_run.add_argument("--repeats", type=int, default=None, metavar="N",
                           help="run each task N times (default 3 for a full run, 1 for --quick)")
    bench_run.add_argument("--dry-run", action="store_true",
                           help="list tasks, adapter, model and estimated spend; spawn nothing")
    bench_run.add_argument("--repo", default=".", help="the git repository (default: here)")
    bench_run.add_argument("--server", required=True, help="Graphban base URL")
    bench_run.add_argument("--project", required=True, help="project id")
    bench_run.add_argument("--binary", default=None, help="path to the vendor binary")
    bench_run.add_argument("--turns", default="",
                           help="gbagent: the turn budget, passed as the adapter's tuning")
    bench_run.add_argument("--window", default="",
                           help="gbagent: the model's context window in tokens (adapter tuning)")
    bench_run.add_argument("--workspace", default=None, help="where worktrees go")
    bench_run.add_argument("--child-wall-clock", type=float, default=3600.0)
    bench_run.add_argument("--registration-window", type=float, default=None)

    harn = sub.add_parser("harness", help="read the Harness page's numbers (grid)")
    harn_do = harn.add_subparsers(dest="act", metavar="ACT")
    harn_grid = harn_do.add_parser(
        "grid",
        help="print the grid's cells with n, layer and the baseline column",
        description="Reads the project's Harness grid with $GBFLEET_API_KEY. The baseline is "
                    "its own column: never pooled with the natural or probe rate.",
    )
    harn_grid.add_argument("--server", required=True, help="Graphban base URL")
    harn_grid.add_argument("--project", required=True, help="project id")

    roster = sub.add_parser(
        "harnesses",
        help="print the harness roster this fleet starts",
        description=(
            "The list of harnesses this fleet can start: adapter name, binary, display "
            "name, vendor line, and the install and sign-in commands. `gban` reads "
            "`gbfleet harnesses --json` for the machine report, and this list wins over "
            "the copy gban ships, because it is what starts the children."
        ),
    )
    roster.add_argument("--json", action="store_true", help="print the roster as JSON")

    for name, text in (
        ("prd-coverage", "print a PRD's spec-to-task coverage (prd_coverage)"),
        ("fleet-status", "print who is working this project (fleet_status)"),
        ("decompose", "preview a PRD's decomposition; --preview is required, nothing is filed"),
    ):
        sp = sub.add_parser(name, help=text, description=text)
        if name != "fleet-status":
            sp.add_argument("prd_id", help="the PRD id, e.g. GRPH-P96")
        if name == "decompose":
            sp.add_argument("--preview", action="store_true",
                            help="required: show what decomposition would file, file nothing")
        sp.add_argument("--json", action="store_true", help="print the tool's result as JSON")
        sp.add_argument("--server", required=True, help="Graphban base URL")
        sp.add_argument("--project", required=True, help="project id")

    sub.add_parser(
        "gc",
        help="reap the child worktrees of repositories whose supervisor is gone",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Walks the state directory rather than one --repo, because the trees that need\n"
            "this belong to the clone nobody starts a supervisor on again: reap runs inside\n"
            "the supervisor that owns a repository, and a clone that is never re-opened keeps\n"
            "every worktree it ever cut.\n\n"
            "Where a repository's lock is NOT held, every recorded worktree whose pid is dead\n"
            "is reaped — through the same reap a supervisor runs, so removal is never forced.\n"
            "A tree reap will not remove is printed and left IN THE RECORD, so the next pass\n"
            "still sees it. A repository whose lock is held is not touched at all, and no\n"
            "checkout is ever deleted: that checkout is another agent's supervisor, and one\n"
            "lock per repository is what lets two agents work at once.\n\n"
            "Exits 1 when something is still on disk this pass could not remove, so a\n"
            "scheduled gc is an alarm rather than a no-op. `up`, `until` and `mcp` run the\n"
            "same sweep at startup; this is for reading it on its own."
        ),
    )
    return parser


def read_seats(source: str, server: str, api_key: str) -> list[Seat]:
    """One seat per line: `CODE [item=GRPH-nn] [role=reviewer]` (`seat.parse_seat_line`).
    Raises ValueError on a mistyped line, and `up` exits 2 on it before any worktree."""
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    seats: list[Seat] = []
    for line in codes_from_text(text):
        code, fields = parse_seat_line(line)
        seats.append(Seat(code=code, server_url=server, api_key=api_key,
                          role=fields.get("role", "worker"), item=fields.get("item")))
    return seats


def with_foreign_variables_stripped(launch, entitlement, records=None):
    """Strip every OTHER stored record's API-key variable from what the child inherits."""
    from . import entitlements as ent_mod

    records = ent_mod.load() if records is None else records
    foreign = ent_mod.foreign_variables(entitlement, records)
    keep = set(launch.env)  # a variable the selection itself set is never stripped
    unset = sorted({*launch.env_unset, *(v for v in foreign if v not in keep)})
    return replace(launch, env_unset=tuple(unset))


def make_adapter_factory(name: str, binary: str | None, model: str = "",
                         tuning: "Tuning | None" = None, entitlement=None):
    """Resolve the named vendor NOW, so a bad one refuses before any worktree exists.

    The version check happens here rather than after launch, because a mismatch that
    surfaces as a child which starts, misbehaves and never registers costs a full
    registration window and blames the wrong component.
    """
    found = resolve(name, binary=binary, model=model, tuning=tuning)
    # GRPH-831: and the arguments this adapter refuses to guess, asked HERE — where the
    # vendor is resolved and before any worktree exists — for the same reason the version is.
    # Asked at spawn instead, the operator has already paid for a worktree and a seat.
    checked_tuning(found.adapter, tuning or Tuning())

    def factory(seat: Seat, tree: Worktree, instruction_file: Path,
                debug_file: Path | None = None) -> Launch:
        launch = found.adapter.launch(
            seat, tree, instruction_file, found.binary, model, tuning,
            debug_file=debug_file,
        )
        if entitlement is not None:
            # Selects the record's handle or refuses; never falls back to the default login.
            launch = found.adapter.select_entitlement(launch, entitlement)
            launch = with_foreign_variables_stripped(launch, entitlement)
        return replace(launch, binary_version=found.version)

    # The version the supervisor stamps on natural attempts; `bench run` posts the same one.
    factory.binary_version = found.version
    return factory


def make_launch_factory(adapter: str, template: list[str]):
    """A factory from a literal argv template, for stand-ins and probes.

    It takes `debug_file` and does nothing with it, on purpose. A template is not a
    vendor and has no flags to add, so `debug_path` stays None — which is the same answer
    `cursor-agent` and `gbagent` give, and makes the supervisor report the gap rather
    than pretend the child is writing a debug log somewhere.
    """

    def factory(seat: Seat, tree: Worktree, instruction_file: Path,
                debug_file: Path | None = None) -> Launch:
        seat_path = tree.path / ".cursor" / "mcp.json"
        values = {
            "{seat_file}": str(seat_path),
            "{instruction_file}": str(instruction_file),
            "{worktree}": str(tree.path),
            "{branch}": tree.branch,
        }
        return Launch(
            adapter=adapter,
            argv=[_substitute(part, values) for part in template],
            seat_path=seat_path,
            config=seat.mcp_config(),
            instruction="",  # already on disk; see supervisor._instruction_file
        )

    return factory


def _substitute(part: str, values: dict[str, str]) -> str:
    for token, value in values.items():
        part = part.replace(token, value)
    return part


def report(wave: Wave, out=None) -> None:
    """Say what happened, including the parts that are absences.

    Every line answers a question somebody would otherwise infer from a length or a
    silence — how many seats went unused, whether a proposal of zero meant anything,
    whether a branch carries a credential the worker committed itself.
    """
    # Resolved here rather than as a default: `out=sys.stdout` in the signature binds
    # whatever stdout was at IMPORT, so an in-process redirect gets nothing while the
    # summary goes somewhere nobody is reading (found in `doctor`, same shape).
    out = sys.stdout if out is None else out
    if wave.lock and wave.lock.takeover:
        print(f"took over a lock: {wave.lock.takeover.describe()}", file=out)

    # WHAT THE CHILDREN WERE CUT FROM, and which of the three rules named it (GRPH-1012).
    # First, because everything below is a diff against this ref — and because the two
    # readings of `origin/main` are different facts an operator acts on differently: the
    # project measured that as its trunk, or nobody measured anything and it is merely the
    # remote's default. `source` is printed alongside so the note cannot be read as one
    # when it says the other.
    if wave.base is not None:
        print(f"BASE {wave.base.describe()} [{wave.base.source}]", file=out)
    elif wave.spawned:
        # Children were cut and nothing records the base they were cut from. Not printed for
        # a wave that spawned nothing: there was no cut to explain, and a line that claims
        # otherwise is noise an operator learns to skip past.
        print("BASE unrecorded: this wave cut children without resolving a base", file=out)

    if wave.before:
        note = (
            "  (no live agents yet — this describes the server's ignorance, not the work)"
            if wave.before.uninformative
            else ""
        )
        print(f"server proposed {wave.before.workers}w/{wave.before.reviewers}r{note}", file=out)
        print(f"  {wave.before.rationale}", file=out)

    for branch in wave.resumed:
        print(f"RESUMED {branch}", file=out)
    for miss in wave.resume_misses:
        print(f"RESUME MISS {miss}", file=out)
    for taken in wave.remote_taken:
        print(f"BRANCH TAKEN {taken}", file=out)
    print(f"spawned {len(wave.spawned)}", file=out)
    # GRPH-1024. Always, zero included. `spawned 0` beside `HELD IN BASE 0` is nothing
    # to do. `spawned 0` beside a count is the queue that used to exit idle with no line.
    print(f"HELD IN BASE {len(wave.in_base)}", file=out)
    for item_id, why in sorted(wave.in_base.items()):
        print(f"  {item_id}: {why}", file=out)
    # GRPH-2701. A path under a directory this repo has, that names no file. Printed
    # here because the observe log already said "another repo" for hours and nobody
    # running the pass saw it.
    for row in wave.touchpoints_missing:
        print(f"{row.get('item')}: {touchpoints_name_no_file(row.get('paths') or [])}",
              file=out)
    for child in wave.spawned:
        latency = (
            f"{child.registration_latency:.1f}s"
            if child.registration_latency is not None
            else "NEVER REGISTERED"
        )
        print(
            f"  {child.adapter} pid={child.pid} agent={child.agent_id} registered={latency}",
            file=out,
        )

    for reaped in wave.reaped:
        extra = ""
        if reaped.salvage and reaped.salvage.credential_in_history:
            extra = f"  !! seat in branch history: {reaped.salvage.credential_in_history}"
        print(f"  reaped {reaped.branch}: {reaped.disposition.value}{extra}", file=out)
        if reaped.reason:
            print(f"    {reaped.reason}", file=out)
    # GRPH-2261. A spawned child with no reap line is named, never left to the count.
    from .supervisor import unreaped as _unreaped
    for branch, why in _unreaped(wave).items():
        print(f"UNREAPED {branch}: {why}", file=out)

    # Both silences, and they are different claims about different evidence. `silent` is
    # what this machine saw: the child's own log files stopped growing, which needs no
    # network and no vendor cooperation. `quiet` is what the SERVER saw: no heartbeat
    # inside the presence TTL, which a partition produces just as readily as a stuck
    # child. Printing one and not the other would let a fleet look healthy from whichever
    # side happened to be reported.
    #
    # `quiet` was populated by the supervisor and printed by nothing at all until
    # GRPH-579 — the field existed, its docstring said it was there so an operator would
    # not have to work it out afterwards, and no output surface ever mentioned it.
    # THE PARTITION, CHECKED AGAINST WHAT HAPPENED (GRPH-785). `collided` first: it is the
    # failure itself, observed, and needs no declaration to be right. `undeclared` is the
    # cause the failure usually has. Both were computed at reap and printed by nothing,
    # which is the shape GRPH-579 already caught once on `quiet`.
    for path, branches in sorted(wave.collided.items()):
        print(f"COLLIDED {path}: changed on {', '.join(branches)}", file=out)
    for branch, paths in sorted(wave.undeclared.items()):
        shown = ", ".join(paths[:5]) + (f" (+{len(paths) - 5} more)" if len(paths) > 5 else "")
        print(f"UNDECLARED {branch}: changed {len(paths)} file(s) no touchpoint covers — "
              f"{shown}", file=out)
    # GRPH-1025: which declaration each undeclared check compared against. Normally the item
    # as it stood at reap; a branch named here used the delegation-time snapshot, which a
    # child that widened its own touchpoints would fail through no fault of its own.
    for branch, why in sorted(wave.declared_unread.items()):
        print(f"DECLARATION unread {branch}: compared against delegation-time snapshot ({why})",
              file=out)
    # HOW STALE the reviewer's diff is (GRPH-786). The supervisor is the only party that
    # can answer it: the server has no git, and the reviewer sees a branch with no
    # indication of what it is a diff against. When the missed commits share no file
    # with the branch and the merge is clean, the line says so (GRPH-1087) — the same
    # sentence that goes in the PR body. A behind branch with no such note was refused.
    for branch, (behind, ref) in sorted(wave.stale.items()):
        line = f"BEHIND {branch}: cut from a base {behind} commit(s) behind {ref}"
        note = wave.behind_clean.get(branch)
        if note:
            line += f"; {note}"
        print(line, file=out)
    if wave.stale_unmeasured:
        print(f"BEHIND unmeasured: {wave.stale_unmeasured}", file=out)
    # GRPH-1053. A push that could not check whether a commit of the item is already in
    # the trunk is not "nothing had landed". The field was stored and the report never
    # mentioned it, so the wave read as a clean publish.
    if wave.landed_unmeasured:
        print(f"LANDED unmeasured: {wave.landed_unmeasured}", file=out)
    # THE REVIEWER'S OTHER PRECONDITION (GRPH-987). `BEHIND` says the diff is against a stale
    # world; this says there was no diff to read at all — an item in `review` whose branch never
    # reached the remote. A bounce for that is not a verdict on the work, but it is recorded as
    # one against the builder's vendor and model, so the exposure is printed where an operator
    # can see it rather than left to be inferred from the bounce_reason.
    for branch, items in sorted(wave.review_unreadable.items()):
        print(f"REVIEW UNREADABLE {branch}: {', '.join(items)} in review, branch not on the "
              f"remote — a bounce here is not the builder's", file=out)
    if wave.review_unmeasured:
        print(f"REVIEW UNREADABLE unmeasured: {wave.review_unmeasured}", file=out)
    for branch, (asked, ran) in sorted(wave.substituted.items()):
        print(f"SUBSTITUTED {branch}: asked for {asked}, {ran} answered — the measured cell "
              f"belongs to {ran}", file=out)
    # GRPH-2662. Once per run, not once per child: the first usage record that disagreed
    # with its request wrote this, and later children do not replace it.
    if wave.model_notice:
        print(f"NOTICE {wave.model_notice}", file=out)
    for line in wave.lease_moved:
        print(f"LEASE MOVED {line}", file=out)
    # GRPH-2675. Claims the server's offline sweep cleared while this wave ran. The holder
    # may have been a live builder gone quiet, so the count is printed where a planner sees
    # it, not left to read as ordinary in_progress/next churn.
    if wave.requeued_offline:
        print(f"REQUEUED {len(wave.requeued_offline)} claim(s) cleared by the offline sweep",
              file=out)
        for line in wave.requeued_offline:
            print(f"  {line}", file=out)
    for key, seconds in sorted(wave.silent.items()):
        print(f"QUIET {key}: wrote nothing for {seconds:.0f}s (local)", file=out)
    for key, seconds in sorted(wave.quiet.items()):
        print(f"QUIET {key}: no heartbeat for {seconds:.0f}s (server)", file=out)
    for gap in wave.debug_gaps:
        print(f"NO DEBUG {gap}", file=out)

    if wave.unused_seats:
        print(f"{wave.unused_seats} seat(s) never redeemed", file=out)
    # Immediately after the count, because it is the answer to the question the count
    # raises. "3 seats never redeemed" with no reason reads as a bug in the fleet.
    # One line per seat: the count cannot say which enrolment, and a wave that
    # stopped can have a different reason than a full machine.
    for line in wave.unredeemed:
        print(f"UNREDEEMED {line}", file=out)
    for gate in wave.gated:
        print(f"NO ROOM {gate}", file=out)
    for failure in wave.failures:
        print(f"FAILED {failure}", file=out)
    for give_up in wave.give_ups:
        print(f"STUCK {give_up}", file=out)
    # WHAT BECAME OF EACH MERGE (GRPH-846). Four lines for four outcomes, because a merge
    # the forge refused, a merge that is armed and waiting, and an item left alone because
    # its head moved are different facts a person acts on differently.
    # GRPH-P57 D1: every line names the release ref it used, so drift between boxes shows.
    for item_id, got in sorted(wave.merged.items()):
        ref = f" [{got.release}]" if got.release else ""
        if got.ok:
            print(f"MERGED {item_id}: {got.commit[:12]} {got.url}".rstrip() + ref, file=out)
        elif got.pending:
            print(f"MERGE PENDING {item_id}: {got.reason}{ref}", file=out)
        elif got.skipped:
            print(f"MERGE SKIPPED {item_id}: {got.reason}{ref}", file=out)
        else:
            print(f"MERGE HELD {item_id}: {got.reason}"
                  + (f" (checked: {', '.join(got.checked)})" if got.checked else "") + ref,
                  file=out)


def _acknowledge_reach(text: str | None) -> set[str] | None:
    """`--acknowledge-reach ITEM[,ITEM]` as a set of item ids (GRPH-1311).

    None when the flag was not given, which is what keeps the delegate call unchanged.
    A flag that names nothing is an error: it would otherwise be indistinguishable from
    omitting the flag.
    """
    if text is None:
        return None
    ids = {part.strip() for part in str(text).split(",") if part.strip()}
    if not ids:
        raise ValueError("--acknowledge-reach needs one or more item ids")
    return ids


def _refusal_notice(client, args, tag: str, hook):
    """How a watcher says the server refused a start (GRPH-2290, P115 D2).

    A watcher-scoped `refused` drain notice, posted to the watcher's own project rather than the
    PRD's: a PRD outside the project resolves in no project this key can write, so a notice
    keyed on the PRD would 404 and alert no one. The server keeps one live notice per watcher
    and PRD, so a refusal repeated every cycle is one alert. When the server refuses the notice
    as well (a revoked key cannot post either), the box's `--on-notify` hook is told instead, and
    the error is raised so the cycle logs that the notice did not land.
    """
    def notify(prd: str, why: str) -> None:
        whole = prd == watcher_mod.ALL_PRDS
        text = (f"watcher {tag.rstrip('-')} could not list PRDs: {why}" if whole
                else f"watcher {tag.rstrip('-')} could not start {prd}: {why}")[:400]
        try:
            client.post_drain_notice(
                outcome="refused", watcher=tag, prd=None if whole else prd, text=text,
                **({"project_id": args.project} if args.project else {}))
        except Exception:
            if hook:
                try:
                    hook({"event": "watcher_refused", "watcher": args.on,
                          "prd": None if whole else prd, "message": text})
                except Exception as exc:  # noqa: BLE001 - the server's refusal is the one to log
                    print(f"watcher: --on-notify failed: {exc}", file=sys.stderr)
            raise
    return notify


def _spend_gate(directory, gate):
    """The spend gate, held while a finished child's attempt is not on the server.

    The hold is checked first. The cycle hooks stay on this callable: `open_cycle`
    reads `begin_cycle` and `start_line` off whatever `watch` is given, and a bare
    lambda would keep the first limits read for the life of the process. An org
    limit that appears later would then never pause a silent adapter (GRPH-2749).
    """
    def check() -> str:
        return watcher_mod.owed_attempts(directory) or gate()

    for name in ("begin_cycle", "start_line"):
        hook = getattr(gate, name, None)
        if hook is not None:
            setattr(check, name, hook)
    return check


def _restart_wait(client: Graphban) -> RestartWait:
    """A watcher's wait for a restarting server (GRPH-3024): its log is stdout. Flushed, since
    the line has to be readable while the wait it announces is going on. A timed-out read is
    waited out too (GRPH-3058): exiting on one stops the drain the watcher started."""
    return RestartWait(lambda: client.server_info(),
                       lambda _event, detail: print(f"watcher: {detail}", flush=True),
                       timeouts=True)


def _watch_all_projects(args, api_key: str) -> int:
    """`--on ruling-wanted --all-projects` (GRPH-3431): the whole-server arbiter watcher."""
    from . import arbiter_server

    client = Graphban(base_url=args.server, api_key=api_key,
                      allowed=watcher_mod.WATCHER_TOOLS)
    raw = (os.environ.get(service_mod.SERVICE_EVERY_ENV) or "").strip()
    every = int(raw) if raw.isdigit() and int(raw) > 0 else service_mod.RESTART_SEC
    template = [a for a in (args.argv or []) if a != "--"]
    try:
        return arbiter_server.run(
            client, directory=watcher_mod.state_dir(args.on), server=args.server,
            watcher_key=api_key, template=template, binary=args.binary, every=every)
    except (ToolFailed, NotPermitted, ServerUnreachable, ObservationRefused) as exc:
        print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


def _branch_counts_directory() -> Path:
    """Where every watcher caches target branch counts (GRPH-3717).

    Not `state_dir`: that directory is one per watcher event, and the six-hour limit
    is per target. The GitHub login is shared, so the refresh is too.
    """
    from . import upstream_sync

    return upstream_sync.branch_counts_cache_dir()


def _watch(args, api_key: str) -> int:
    """A standing watcher (GRPH-P115 D1): cycle until no drain it started is still running.

    It must not exit while a drain runs: the service manager would kill the drain with the
    watcher's cgroup. `watcher.watch` holds the process until they finish.
    """
    directory = watcher_mod.state_dir(args.on)
    hook = service_mod.hook_for(args.on_notify)
    gate_client = Graphban(base_url=args.server, api_key=api_key, allowed=watcher_mod.WATCHER_TOOLS,
                           project_id=args.project)
    tag = watcher_mod.wave_tag(args.on)
    # The vendor is what reports. `vendor:model` is how `--adapter` is written.
    vendor = (args.adapter or "").partition(":")[0]
    # The cap notice is a drain notice on the server (GRPH-2289): everyone on the project sees
    # it, and the watcher reads its own latest one back instead of remembering it.
    gate = spend_mod.gate(
        lambda since: gate_client.get_watcher_attempts(since, tag), args.cap, directory,
        limits=lambda: gate_client.get_spend_limits(),
        latest=lambda: gate_client.get_cap_notice(tag),
        post=lambda condition, text: gate_client.post_drain_notice(
            outcome="cap", watcher=tag, condition=condition, text=text,
            **({"project_id": args.project} if args.project else {})),
        notice=lambda text: (print(f"watcher: {text}"), hook and hook(
            {"event": "watcher_spend_cap", "watcher": args.on, "message": text}))[0],
        # The per-pass unknown-spend count repeats every check; it is a log line, never a
        # hook push (GRPH-2713 bounce: `notice` fires --on-notify on every start check).
        log=lambda text: print(f"watcher: {text}"),
        strict=args.strict_spend,
        # A silent adapter under a ceiling pauses in the gate. Forgetting `reports`
        # counts its window as zero and spends past the limit unseen (GRPH-2749).
        reports=reports_tokens(vendor), adapter=vendor)
    def paused() -> bool:
        return tag in gate_client.get_paused_watchers()

    def announce(kind: str, subject: str) -> None:
        # One visible notice per start and per finish (GRPH-2292). Best-effort: a notice that
        # does not land is logged, never a reason to stop the watcher.
        try:
            gate_client.post_drain_notice(
                outcome=f"watcher_{kind}", watcher=tag, condition=subject, text="",
                **({"project_id": args.project} if args.project else {}))
        except Exception as exc:  # noqa: BLE001
            print(f"watcher: the {kind} notice for {subject} did not land: {exc}")

    if args.on == watcher_mod.REVIEW_READY:
        return _watch_reviews(args, api_key, directory, gate, paused, announce)
    # The arbiter's watcher also retires the seat of a refused arbiter key (GRPH-3214).
    tools = watcher_mod.WATCHER_TOOLS | (
        watcher_mod.ARBITER_TOOLS
        if args.on in (watcher_mod.RULING_WANTED, watcher_mod.SPEC_REVIEW) else frozenset())
    client = Graphban(base_url=args.server, api_key=api_key, allowed=tools,
                      project_id=args.project)
    argv = list(args._argv)
    raw = (os.environ.get(service_mod.SERVICE_EVERY_ENV) or "").strip()
    every = int(raw) if raw.isdigit() and int(raw) > 0 else service_mod.RESTART_SEC
    template = [a for a in (args.argv or []) if a != "--"]
    record = None  # the prd-approved watcher's one drain record (GRPH-2729); others keep none
    if args.on == watcher_mod.STUCK:
        if not args.project:
            client.close()
            print(f"gbfleet until --on {args.on}: --project is required: the server keeps "
                  "each drain's unstick seat and Response Needed per project", file=sys.stderr)
            return 2
        ucommand: list[str] | None = None
        # The vendor whose result record the child's stdout is read as at reap (GRPH-2309).
        uvendor = args.adapter
        if not template:
            # Frontier by default (GRPH-P115 D1); `--request cheap` names another tier, and a
            # `--tier NAME=ADAPTER[:MODEL]` lane for it wins over the vendor's default model.
            lane = watcher_mod.unstick_adapter(args.adapter, args.tier,
                                               args.request or watcher_mod.UNSTICK_TIER)
            uvendor = lane
            try:
                ucommand = watcher_mod.answer_command(lane, args.binary, event=args.on)
            except AdapterError as exc:
                client.close()
                print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
                return 2
        view = watcher_mod.ServiceStuckView(
            client, minter=watcher_mod.Minter(
                client, label=f"gbfleet until --on {args.on} ({args.adapter})",
                worktree=str(args.repo)))
        def start(drain, reason, code, prd):
            client.post_seat_launch(code, {})  # GRPH-3348: this machine is the child's host
            return watcher_mod.spawn_unstick(
                template, directory, drain, reason, code, prd, ucommand,
                seat_id=view.seat_ids.get(code, ""), adapter=uvendor)
    elif args.on == watcher_mod.WAIT_DECISION:
        command: list[str] | None = None
        if not template:
            try:
                command = watcher_mod.answer_command(args.adapter, args.binary)
            except AdapterError as exc:
                client.close()
                print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
                return 2
        minter = watcher_mod.Minter(client, label=f"gbfleet until --on {args.on} ({args.adapter})",
                                    worktree=str(args.repo))

        def start(wait: str):
            # One seat per answer child, on this watcher's tag (GRPH-2309): its attempt, and
            # so its tokens, reach the spend cap's window.
            code, seat_id = minter.answer_seat(wait)
            client.post_seat_launch(code, {})  # GRPH-3348: this machine is the child's host
            return watcher_mod.spawn_answer(template, directory, wait, command, code=code,
                                            seat_id=seat_id, adapter=args.adapter)
    elif args.on == watcher_mod.TARGET_MOVED:
        # No child: the standing watcher only fetches and records target movement each cycle.
        start = lambda rec: None  # noqa: E731
    elif args.on == watcher_mod.SPEC_REVIEW:
        if not args.project:
            client.close()
            print(f"gbfleet until --on {args.on}: --project is required: the specs waiting for "
                  "a review are per project", file=sys.stderr)
            return 2
        # GRPH-3468. The arbiter's model and command rules: `--adapter vendor:model` as given,
        # otherwise `--request TIER` through a `--tier` lane or the vendor's model for it.
        lane = (args.adapter if ":" in args.adapter and not args.request
                else watcher_mod.unstick_adapter(args.adapter, args.tier,
                                                 args.request or watcher_mod.UNSTICK_TIER))
        model = lane.partition(":")[2] or lane
        scommand: list[str] | None = None
        if not template and lane.partition(":")[0] not in watcher_mod.GRANT_VENDORS:
            client.close()
            print(f"gbfleet until --on {args.on}: adapter {lane.partition(':')[0]!r} has no "
                  "default reviewer command that can be limited to the reviewer's tools (it "
                  f"knows {', '.join(sorted(watcher_mod.GRANT_VENDORS))}); pass the command "
                  "after `--`, with {prompt}, {mcp_config} and {seat_file}", file=sys.stderr)
            return 2
        if not template:
            try:
                scommand = watcher_mod.answer_command(lane, args.binary, event=args.on)
            except AdapterError as exc:
                client.close()
                print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
                return 2
        sminter = watcher_mod.Minter(client, label=f"gbfleet until --on {args.on} ({lane})",
                                     worktree=str(args.repo))

        def start(slug: str, version: str):
            code, seat_id, key = sminter.spec_review_credentials(slug, project=args.project)
            client.post_seat_launch(code, {})  # the child's host is this machine
            return watcher_mod.spawn_spec_review(
                template, directory, slug, version, scommand, code=code, seat_id=seat_id,
                key=key, server=args.server, watcher_key=api_key, adapter=lane, model=model)
        view = watcher_mod.SpecReviewServerView(client, project=args.project)
    elif args.on == watcher_mod.RULING_WANTED:
        if not args.project:
            client.close()
            print(f"gbfleet until --on {args.on}: --project is required: the arbiter switch and "
                  "the questions it is started for are per project", file=sys.stderr)
            return 2
        # GRPH-3110. The same model, tier and cap options as the other watchers: an
        # `--adapter vendor:model` is used as given; otherwise `--request TIER` (frontier by
        # default) through a `--tier` lane or the vendor's model for it. Both tries use it.
        lane = (args.adapter if ":" in args.adapter and not args.request
                else watcher_mod.unstick_adapter(args.adapter, args.tier,
                                                 args.request or watcher_mod.UNSTICK_TIER))
        model = lane.partition(":")[2] or lane
        acommand: list[str] | None = None
        if not template and lane.partition(":")[0] not in watcher_mod.ARBITER_GRANT_VENDORS:
            client.close()
            print(f"gbfleet until --on {args.on}: adapter {lane.partition(':')[0]!r} has no "
                  "default arbiter command that can be limited to the arbiter's tools (it "
                  f"knows {', '.join(sorted(watcher_mod.ARBITER_GRANT_VENDORS))}); pass the "
                  "command after `--`, with {prompt}, {mcp_config} and {seat_file}",
                  file=sys.stderr)
            return 2
        if not template:
            try:
                acommand = watcher_mod.answer_command(lane, args.binary, event=args.on)
            except AdapterError as exc:
                client.close()
                print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
                return 2
        aminter = watcher_mod.Minter(client, label=f"gbfleet until --on {args.on} ({lane})",
                                     worktree=str(args.repo))

        def start(wait: str, n: int, version: str = "", *, search: bool = False):
            # The seat and the key limited to this one question are minted with the watcher's
            # own key, here; the child gets only the question's key (GRPH-3109's refusals keep
            # `gbfleet up` and its start-up reads off that key, so the child is a bare run).
            # A refused key retires the seat minted for it (GRPH-3214).
            code, seat_id, key = aminter.arbiter_credentials(wait, project=args.project)
            client.post_seat_launch(code, {})  # GRPH-3348: this machine is the child's host
            return watcher_mod.spawn_arbiter(
                template, directory, wait, acommand, code=code, seat_id=seat_id, key=key,
                server=args.server, watcher_key=api_key, adapter=lane, model=model, n=n,
                question_version=version, search=search)
        view = watcher_mod.ArbiterServerView(client, project=args.project)
    else:
        # GRPH-2729. One drain record the watcher owns, and one `until --drain` child for every
        # eligible PRD on it. The child re-reads each PRD's watcher_merge every cycle.
        record = watcher_mod.ServerRecord(
            client, watcher_mod.drain_record_name(args.on),
            label=f"gbfleet until --on {args.on} ({args.adapter})")
        start = lambda rec: watcher_mod.spawn_drain(  # noqa: E731
            argv, directory, rec, args.on)
    if args.on not in (watcher_mod.STUCK, watcher_mod.RULING_WANTED, watcher_mod.SPEC_REVIEW):
        view = watcher_mod.ServerView(client)
    def target_cycle():
        return watcher_mod.target_report_cycle(
            client, repo=args.repo, directory=directory, event=args.on,
            counts_directory=_branch_counts_directory())

    try:
        watcher_mod.watch(
            view, directory=directory, every=every,
            busy=lambda: watcher_mod.clone_busy(args.repo, directory), event=args.on,
            start=start, notify=_refusal_notice(client, args, tag, hook),
            # A finished child whose attempt has not landed is spend the cap cannot see yet.
            gate=_spend_gate(directory, gate),
            settle=lambda: watcher_mod.report_attempts(directory, gate_client.post_attempt),
            paused=paused, announce=announce,
            report=lambda: gate_client.post_watcher_report(watcher=tag, event=args.on,
                                                           every=every),
            targets=target_cycle,
            unopted=bool(getattr(args, "include_unopted", False)),
            record=record if args.on == watcher_mod.PRD_APPROVED else None,
            outage=_restart_wait(client))
    except (ToolFailed, NotPermitted, ServerUnreachable, NotARepository,
            ObservationRefused) as exc:
        print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


#: What `until --on review-ready --merge` holds for its merger (GRPH-2359): `up --merge`'s set
#: plus `bounce` and `get_prd` (the PRD's "Watcher may merge" box, GRPH-3529). A watcher's merges are of items no drain owns, so a moved head or a conflict
#: must go back to its author from here — without `bounce` the merger's refusal left the item
#: `done` with its PR open and the watcher waiting on it for ever.
REVIEW_MERGE_TOOLS: frozenset[str] = SPAWN_READS | MERGE_TOOLS | frozenset({"bounce", "get_prd"})


def _review_merge_hooks(args, api_key: str, mint, directory, log=print) -> tuple[dict, Graphban]:
    """The merger `--on review-ready --merge` drives, as hooks for `watch_reviews`.

    Built as `up --merge` builds its own: a `base` resolved like a wave's, so a merge is
    recorded only once its commit is on the default branch (GRPH-1348). `discover=False`:
    only items this watcher's own reviewers finished are handed over — the merger's own
    discovery walks every done item, which is a drain's scope, not the watcher's. The bounce
    goes out as the watcher's registered agent. `directory` holds the watcher's merge records,
    so a restarted watcher still merges what an earlier one's reviewers took (GRPH-2376).
    Raises `BaseBranchNotFound`.
    """
    merge_client = Graphban(base_url=args.server, api_key=api_key, allowed=REVIEW_MERGE_TOOLS,
                            project_id=args.project)
    repo = Path(args.repo)
    try:
        chosen = resolve_wave_base(repo, merge_client, base_branch=getattr(args, "base", "") or "")
    except BaseBranchNotFound:
        merge_client.close()
        raise
    merger = Merger(repo, merge_client, enabled=True, remote=remote_for(repo),
                    base=chosen.ref, discover=False, follow_prd_box=True)
    return (watcher_mod.merge_hooks(merger, Wave(), directory=Path(directory), log=log,
                                    agent_id=mint.register),
            merge_client)


def _watch_reviews(args, api_key: str, directory, gate, paused=lambda: False,
                   announce=lambda kind, subject: None) -> int:
    """`--on review-ready`: one review-only seat and one `gbfleet up` child per review item."""
    allow_outside = bool(getattr(args, "allow_outside_review", False))
    if allow_outside and args.adapter.partition(":")[0] != "claude":
        print(f"gbfleet until --on {args.on}: --allow-outside-review runs the claude adapter "
              f"only (the container is handed one Claude access token), not {args.adapter}",
              file=sys.stderr)
        return 2
    tools = watcher_mod.WATCHER_TOOLS | (watcher_mod.OUTSIDE_TOOLS if allow_outside
                                         else frozenset())
    client = Graphban(base_url=args.server, api_key=api_key, allowed=tools,
                      project_id=args.project)
    merge_client = None
    try:
        vendor, model, up_args = watcher_mod.reviewer_up_args(
            args.adapter, repo=args.repo, server=args.server, project=args.project,
            binary=args.binary)
    except AdapterError as exc:
        # Refused once, here: an adapter the child cannot launch would otherwise mint a seat
        # for a child that dies at once, every poll interval.
        client.close()
        print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
        return 2
    raw = (os.environ.get(service_mod.SERVICE_EVERY_ENV) or "").strip()
    every = int(raw) if raw.isdigit() and int(raw) > 0 else service_mod.RESTART_SEC

    mint = watcher_mod.Minter(client, label=f"gbfleet until --on {args.on} ({args.adapter})",
                              worktree=str(args.repo))

    if getattr(args, "dry_run", False):
        # GRPH-3654. One read-only cycle. The clone's lock and the spend gate are not asked:
        # nothing is started, and "what would it review?" is asked while a watcher runs.
        seat_key = watcher_mod.SeatKeyMint(client, mint, project=args.project or "")
        try:
            watcher_mod.review_cycle(
                watcher_mod.ReviewServerView(client), adapter=vendor, model=model,
                directory=directory, mint=mint, start=lambda item, code: None,
                seat_key=seat_key, start_bound=lambda item, code, key: None,
                allow_outside=allow_outside, outside_gate=seat_key.gate,
                start_outside=(lambda row, code: None) if allow_outside else None,
                dry_run=True)
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            print(f"gbfleet until --dry-run: {exc}", file=sys.stderr)
            return 1
        finally:
            client.close()
        return 0

    merge_hooks: dict = {}
    if args.merge:
        try:
            merge_hooks, merge_client = _review_merge_hooks(args, api_key, mint, directory)
        except BaseBranchNotFound as exc:
            client.close()
            print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
            return 2

    # GRPH-3626. The key one reviewer holds when it can do no more than its one item: bound
    # to the review-only seat just minted and to the item (GRPH-3087), asked on this
    # watcher's credential. An outside reviewer's container always holds one; a task with no
    # PRD or line gets one too, so its seat cannot reach any other row.
    seat_key = watcher_mod.SeatKeyMint(client, mint, project=args.project or "")

    outside: dict = {}
    if allow_outside:
        def note(item: str, why: str) -> None:
            client.call("update_item", id=item, agent_id=mint.register(), evidence=[
                {"kind": "note", "detail": f"outside review not started: {why}"}])

        # The watcher's own key (`api_key`, which can mint seats) is never the fallback: a
        # mint that fails raises, `spawn_outside_reviewer` starts nothing and revokes the
        # seat, and a server that cannot mint one is refused at the gate after.
        def start_outside(row: dict, code: str):
            wave = seat_key.wave(row)
            # GRPH-3117. Said here: the container's key is not the seat's minter, so
            # the server refuses a launch the container records about itself. GRPH-3348:
            # posted even with no named model, so the host this container runs on is stored.
            client.post_seat_launch(code, matrix_mod.declaration(vendor, model) if model else {})
            # Retiring the seat's wave revokes the seat, and the key bound to it dies with
            # the seat: the server refuses its next call.
            return watcher_mod.spawn_outside_reviewer(
                row, code, repo=Path(args.repo), directory=Path(directory),
                server=args.server, model=model, seat_key=seat_key, watcher_key=api_key,
                revoke=lambda: client.call("retire_wave", agent_id=mint.register(), wave=wave),
                refused=lambda why: note(str(row["id"]), why))

        outside = {"allow_outside": True, "outside_gate": seat_key.gate,
                   "start_outside": start_outside, "note": note}

    def start_reviewer(item: str, code: str):
        client.post_seat_launch(code, {})  # GRPH-3348: this machine is the reviewer's host
        return watcher_mod.spawn_reviewer(up_args, directory, item, code)

    def start_bound(item: str, code: str, key: str):
        # The bound key cannot record the launch (GRPH-3117), so the model is declared here.
        client.post_seat_launch(code, matrix_mod.declaration(vendor, model) if model else {})
        return watcher_mod.spawn_reviewer(up_args, directory, item, code, key=key)

    try:
        watcher_mod.watch_reviews(
            watcher_mod.ReviewServerView(client), adapter=vendor, model=model,
            directory=directory, every=every, mint=mint,
            busy=lambda: watcher_mod.clone_busy(args.repo, directory), gate=gate,
            start=start_reviewer, seat_key=seat_key, start_bound=start_bound,
            targets=lambda: watcher_mod.report_target_reads(
                client, repo=args.repo, directory=_branch_counts_directory()),
            paused=paused, announce=announce, outage=_restart_wait(client), **merge_hooks,
            **outside)
    except (ToolFailed, NotPermitted, ServerUnreachable, NotARepository) as exc:
        print(f"gbfleet until --on {args.on}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
        if merge_client is not None:
            merge_client.close()
    return 0


#: GRPH-2552. Seconds `until --dry-run` waits for its read-only plan before it says the plan did
#: not return and exits non-zero. Only the dry run has a deadline.
DRY_RUN_DEADLINE_S = 120.0


#: Fingerprints of service keys that need no adoption (already owned, or dead on the server),
#: so a service restarting every few minutes asks once per key, not once per run (GRPH-2722).
SETTLED_KEYS_FILE = "settled-keys.json"


def _key_print(key: str) -> str:
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _settled_keys() -> list[str]:
    try:
        loaded = json.loads((service_mod.CONFIG_DIR / SETTLED_KEYS_FILE).read_text("utf-8"))
    except (OSError, ValueError):
        return []
    return [str(x) for x in loaded] if isinstance(loaded, list) else []


def _settle_key(key: str) -> None:
    have = _settled_keys()
    mark = _key_print(key)
    if mark in have:
        return
    try:
        service_mod.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (service_mod.CONFIG_DIR / SETTLED_KEYS_FILE).write_text(
            json.dumps((have + [mark])[-200:]), "utf-8")
    except OSError:
        pass  # only a cache: the next run asks the server again


def _file_holds_key(path: Path, key: str) -> bool | None:
    """True if `path` contains `key`, False if it does not, None if it cannot be read.

    An unreadable file is a copy we cannot rule out — treating it as absent would swap
    the key those callers still hold."""
    try:
        if not path.is_file():
            return False
        return key in path.read_text(encoding="utf-8")
    except OSError:
        return None


def _harness_config_paths(repo: Path | None) -> list[Path]:
    """Harness files `gban setup` writes a supervisor key into, user and repo."""
    home = Path.home()
    paths = [
        Path(os.environ.get("CLAUDE_CONFIG_PATH") or (home / ".claude.json")),
        Path(os.environ.get("GROK_CONFIG_PATH") or (home / ".grok" / "config.toml")),
        (Path(os.environ["CODEX_HOME"]) if os.environ.get("CODEX_HOME")
         else home / ".codex") / "config.toml",
        home / ".cursor" / "mcp.json",
    ]
    if repo is not None:
        paths.extend([
            repo / ".mcp.json",
            repo / ".cursor" / "mcp.json",
            repo / ".grok" / "config.toml",
            repo / ".grok" / "mcp.json",
        ])
    return paths


def _other_copies(api_key: str, *, except_env: Path, repo: Path | None = None) -> list[str]:
    """Where else on this machine `api_key` is written: `supervisor.json`, other gbfleet
    `*.env` files, and harness configs. Swapping only this service's env file would leave
    those on a superseded key (GRPH-2722). Copies on OTHER machines are not visible from
    here: the server keeps the old key valid while anything still calls with it (GRPH-2812)."""
    from .client import gban_home

    found: list[str] = []
    supervisor = gban_home() / "supervisor.json"
    held = _file_holds_key(supervisor, api_key)
    if held is True:
        found.append("supervisor.json")
    elif held is None:
        found.append("supervisor.json (unreadable)")

    try:
        env_files = sorted(service_mod.CONFIG_DIR.glob("*.env"))
    except OSError:
        env_files = []
        found.append(f"{service_mod.CONFIG_DIR} (unreadable)")
    except_resolved = except_env.resolve() if except_env.exists() else except_env
    for env_path in env_files:
        try:
            same = env_path.resolve() == except_resolved
        except OSError:
            same = env_path == except_env
        if same:
            continue
        held = _file_holds_key(env_path, api_key)
        if held is True:
            found.append(f"drain {env_path.stem}")
        elif held is None:
            found.append(f"drain {env_path.stem} (unreadable)")

    for path in _harness_config_paths(repo):
        held = _file_holds_key(path, api_key)
        if held is True:
            found.append(f"a harness config ({path})")
        elif held is None:
            found.append(f"a harness config ({path}, unreadable)")
    return found


def _record_adoption_failure(server: str, key: str, error: str) -> None:
    from .client import LedgerSession, NoSession, ServerUnreachable, ToolFailed

    try:
        LedgerSession.open(server).report_adoption_failure(key, error)
    except (NoSession, ServerUnreachable, ToolFailed):
        pass  # the run carries on with the old key; the next start tries again


def _adopt_service_key(args, api_key: str) -> str:
    """GRPH-2722: a service's key minted before owners is swapped for one owned by this
    machine's `gban` session, in place, as `until` starts.

    Only when this run is an installed service whose env file holds the key it was started
    with — the file decides which key is used, so a key exported by hand is left alone.
    The successor is written into that file only after its first successful call, and this
    run continues on it; a failed swap keeps the old key and is retried on the next start.
    A key that is also written into `supervisor.json`, another drain env, or a harness
    config is not swapped: the copies would be left on a superseded key. One held by another
    machine is safe to swap: the server revokes it only once it goes unused (GRPH-2812).
    Never fails the run."""
    name = os.environ.get(service_mod.SERVICE_NAME_ENV, "").strip()
    server = (getattr(args, "server", "") or "").strip()
    if not name or not server or _key_print(api_key) in _settled_keys():
        return api_key
    try:
        kind = service_mod.host().kind
        path = (service_mod.credential_path(name, kind) if kind
                else service_mod.env_path_for(name))
    except Exception:  # noqa: BLE001 — a host we cannot read is a run without adoption
        return api_key
    if drain_mod._read_key(path) != api_key:
        return api_key

    repo_arg = (getattr(args, "repo", "") or "").strip()
    repo = Path(repo_arg).resolve() if repo_arg else None
    copies = _other_copies(api_key, except_env=path, repo=repo)
    if copies:
        error = (f"this key is also written into {', '.join(copies)}; run `gban setup` "
                 "there to replace it, then reload the drains")
        _record_adoption_failure(server, api_key, error)
        print(f"gbfleet until: key adoption failed: {error}", file=sys.stderr)
        return api_key

    from types import SimpleNamespace

    from .client import adopt_in_place

    def write(new_key: str) -> None:
        for warning in service_mod.write_env(SimpleNamespace(env_path=path), new_key):
            print(f"WARNING {warning}", file=sys.stderr)

    result = adopt_in_place(server, api_key, write)
    if result.state in ("owned", "dead"):
        _settle_key(api_key)
    elif result.state == "adopted":
        _settle_key(result.key)
        print(f"gbfleet until: adopted this service's key (minted before owners) for this "
              f"machine's session; {path} now holds the new key", file=sys.stderr)
    elif result.state in ("failed", "unsaved"):
        print(f"gbfleet until: key adoption {result.state}: {result.detail}", file=sys.stderr)
    if result.key != api_key:
        os.environ[API_KEY_ENV] = result.key
    return result.key


def _log_by_line() -> None:
    """Write stdout a line at a time (GRPH-3224).

    A service's stdout is a file, which Python buffers in blocks: a watcher's log gained nothing
    while it ran, and SIGTERM threw the buffered lines away. Set here and not in the unit file,
    so a service installed before this has it too. stderr is always written by line.
    """
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:  # absent on a stream a caller put in stdout's place
        reconfigure(line_buffering=True)


def _until(args) -> int:
    """Planner loop. Two clients, one key: minting never goes through ALLOWED_TOOLS."""
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet until: ${API_KEY_ENV} is not set", file=sys.stderr)
        return 2
    if not args.on and not args.adapter:
        print("gbfleet until: --adapter is required", file=sys.stderr)
        return 2
    if not args.dry_run:  # adoption mints a key; a dry run mints nothing (GRPH-3654)
        api_key = _adopt_service_key(args, api_key)

    if args.all_projects and not args.on:
        print("gbfleet until: --all-projects needs --on ruling-wanted", file=sys.stderr)
        return 2
    if args.strict_spend and not args.on:
        print("gbfleet until: --strict-spend needs --on: it changes a standing watcher's "
              "spend hold, and a plain drain has none", file=sys.stderr)
        return 2
    if args.on:
        # Neither install nor a run requires --cap (GRPH-2746, GRPH-2750): the
        # deployment and org limits bind, and with none stated there is no ceiling.
        problem = service_mod.watcher_refusal(
            args.on, args.cap, args.adapter, cap_required=False)
        if problem:
            print(f"gbfleet until: {problem}", file=sys.stderr)
            return 2
        args.on = args.on[0]
        if args.dry_run and args.on != watcher_mod.REVIEW_READY:
            # GRPH-3654. The other watchers have no read-only pass; running them would mint.
            print(f"gbfleet until: --dry-run with --on {args.on} is not supported; only --on "
                  f"{watcher_mod.REVIEW_READY} has a dry run", file=sys.stderr)
            return 2
        if args.all_projects:
            why = None
            if args.on != watcher_mod.RULING_WANTED:
                why = "--all-projects applies only to --on ruling-wanted"
            elif args.project:
                why = ("--all-projects and --project cannot be combined: one is every project "
                       "on the server, the other is one")
            elif args.model or ":" in args.adapter or args.request or args.tier:
                why = ("--all-projects takes the arbiter model from the server (the admin's "
                       "setting); --model, --adapter VENDOR:MODEL, --request and --tier cannot "
                       "name one")
            elif args.prd or args.line is not None or args.drain:
                why = "--on cannot be combined with --prd, --line or --drain"
            if why:
                print(f"gbfleet until: {why}", file=sys.stderr)
                return 2
            return _watch_all_projects(args, api_key)
        if args.include_unopted and args.on != watcher_mod.PRD_APPROVED:
            print(f"gbfleet until: --include-unopted applies only to --on "
                  f"{watcher_mod.PRD_APPROVED}", file=sys.stderr)
            return 2
        template = [a for a in (args.argv or []) if a != "--"]
        if (args.on in (watcher_mod.STUCK, watcher_mod.WAIT_DECISION)
                and not template):
            # A malformed --tier is skipped here and reported later with its own message.
            # Catalog lookup is not done: an unavailable model must not hide the vendors.
            bad = watcher_mod.unsupported_prompt_adapters(args.adapter, args.tier)
            if bad:
                print(f"gbfleet until: --on {args.on} has no default command for "
                      f"{', '.join(bad)}; it can start only "
                      f"{', '.join(sorted(watcher_mod.PROMPT_ADAPTERS))}. Use a supported "
                      "adapter and tier, or pass the command after `--`.", file=sys.stderr)
                return 2
        if args.model and args.on != watcher_mod.PRD_APPROVED:
            # Those watchers start their own children from `--adapter VENDOR:MODEL`; a second
            # place to name the model would be dropped in silence. A template after `--`
            # skips the default-command check, so this path still must not recommend
            # `--adapter VENDOR:MODEL` for a vendor the watcher cannot start (GRPH-3381).
            vendor = args.adapter.partition(":")[0]
            if vendor in watcher_mod.PROMPT_ADAPTERS:
                print(f"gbfleet until: --on {args.on} takes its model as --adapter "
                      f"{vendor}:{args.model}, not --model", file=sys.stderr)
            else:
                print(f"gbfleet until: --on {args.on} does not take --model", file=sys.stderr)
            return 2
        if args.prd or args.line is not None or args.drain:
            print("gbfleet until: --on cannot be combined with --prd, --line or --drain",
                  file=sys.stderr)
            return 2
        return _watch(args, api_key)
    if args.include_unopted:
        print(f"gbfleet until: --include-unopted needs --on {watcher_mod.PRD_APPROVED}",
              file=sys.stderr)
        return 2
    if args.line is not None and args.prd:
        print("gbfleet until: --prd and --line cannot be combined", file=sys.stderr)
        return 2
    if args.drain and (args.prd or args.line is not None):
        # GRPH-2395. The record is the scope; a flag beside it would be a second answer.
        print("gbfleet until: --drain takes its scopes from the drain record; it cannot be "
              "combined with --prd or --line", file=sys.stderr)
        return 2
    if args.drain and args.seats_file:
        print("gbfleet until: --drain cannot be combined with --seats: a pre-minted seat "
              "carries no scope, so its child could claim past every scope in the record",
              file=sys.stderr)
        return 2
    if args.merge_prds and not args.drain:
        print("gbfleet until: --prd-merge names the PRDs of a shared drain record to land; "
              "it needs --drain (a --prd run already has one scope)", file=sys.stderr)
        return 2
    if args.merge_prds and not args.merge:
        print("gbfleet until: --prd-merge needs --merge: it narrows which PRDs a merging "
              "drain lands, and without --merge nothing is merged", file=sys.stderr)
        return 2
    if args.follow_watcher_merge and not args.drain:
        print("gbfleet until: --follow-watcher-merge re-reads each PRD on a shared drain "
              "record; it needs --drain", file=sys.stderr)
        return 2
    if args.follow_watcher_merge and not args.merge:
        print("gbfleet until: --follow-watcher-merge needs --merge: it chooses which PRDs "
              "a merging drain lands, and without --merge nothing is merged", file=sys.stderr)
        return 2
    if args.follow_watcher_merge and args.merge_prds:
        print("gbfleet until: --follow-watcher-merge re-reads each PRD's watcher_merge "
              "every cycle; it cannot be combined with a frozen --prd-merge list",
              file=sys.stderr)
        return 2
    if args.subagents is not None and args.subagents < 0:
        print("gbfleet until: --subagents must be 0 or more", file=sys.stderr)
        return 2
    try:
        acknowledge = _acknowledge_reach(args.acknowledge_reach)
    except ValueError as exc:
        print(f"gbfleet until: {exc}", file=sys.stderr)
        return 2
    template = [a for a in (args.argv or []) if a != "--"]
    try:
        factory = (
            make_launch_factory(args.adapter, template)
            if template
            else make_adapter_factory(args.adapter, args.binary, args.model)
        )
    except AdapterError as exc:
        print(f"gbfleet until: {exc}", file=sys.stderr)
        return 2

    try:
        tiers = TierTable.parse(args.tier)
        lane_tiers = LaneTiers.parse(args.lane_tier)
    except ValueError as exc:
        print(f"gbfleet until: {exc}", file=sys.stderr)
        return 2

    pool: list[Seat] = []
    if args.seats_file:
        try:
            pool = read_seats(args.seats_file, args.server, api_key)
        except ValueError as exc:
            print(f"gbfleet until: {exc}", file=sys.stderr)
            return 2

    entitlements: dict[str, list[str]] = {}
    for pair in args.entitlement or []:
        adapter_name, _, ent_id = pair.partition("=")
        if not adapter_name.strip() or not ent_id.strip():
            print(f"gbfleet until: --entitlement wants ADAPTER=ID, got {pair!r}", file=sys.stderr)
            return 2
        entitlements.setdefault(adapter_name.strip(), []).append(ent_id.strip())

    planner = Graphban(base_url=args.server, api_key=api_key, allowed=PLANNER_TOOLS, project_id=args.project)
    supervisor = Graphban(base_url=args.server, api_key=api_key, allowed=ALLOWED_TOOLS, project_id=args.project)
    if args.dry_run and args.drain:
        print("gbfleet until: --dry-run with --drain is not supported yet; dry-run each "
              "scope with --prd or --line", file=sys.stderr)
        planner.close()
        supervisor.close()
        return 2
    if args.dry_run:
        # BEFORE the lock and before anything is minted (GRPH-819). A dry run that acquired the
        # repository would stop being one, and a planner asking "what would this take?" while a
        # wave runs is exactly who needs to ask.
        from . import until as until_mod

        # GRPH-1348. A real run refuses this key in `_preflight_observations`. A dry run
        # used to say nothing, so `service install` stored a key that cannot record a cut.
        # The warning does not change the exit: the plan is still the answer.
        #
        # GRPH-2552. Every read below runs on a daemon thread with a deadline. An unscoped plan
        # once held one connection to the ledger for twelve minutes and printed nothing. Past
        # the deadline the command says the plan did not return and exits non-zero; the
        # abandoned thread is a daemon, so it does not keep the process alive. A real `until`
        # has no such deadline: only this read-only plan is cut off.
        outcome: dict = {}

        def _read_plan() -> None:
            try:
                _print_observations_warning(until_mod.observations_role_warning(supervisor))
                # GRPH-950: the base the loop would measure dependencies against, resolved the
                # way the loop resolves it but without the fetch — a dry run changes nothing,
                # refs too.
                repo = Path(args.repo)
                remote = remote_for(repo)
                base = ""
                if args.base and remote:
                    from .worktree import resolve_base, BaseBranchNotFound
                    try:
                        base = resolve_base(repo, remote, args.base)
                    except BaseBranchNotFound:
                        base = ""
                elif remote:
                    base = default_ref(repo, remote)
                outcome["base"] = base
                try:
                    plan_host = saved_host_id()
                except OSError:
                    plan_host = ""
                outcome["plan"] = until_mod.plan(planner, args.prd or None, args.max_workers,
                                                 repo=repo, base=base, line=args.line,
                                                 acknowledge_reach=acknowledge,
                                                 host=plan_host, wave=args.wave or "wave")
            except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread below
                outcome["error"] = exc

        import threading
        reader = threading.Thread(target=_read_plan, name="gbfleet-dry-run-plan", daemon=True)
        reader.start()
        reader.join(DRY_RUN_DEADLINE_S)
        if reader.is_alive():
            print(f"gbfleet until --dry-run: the plan did not return within "
                  f"{DRY_RUN_DEADLINE_S:g}s and was abandoned; nothing was locked, minted or "
                  f"spawned. Scope the plan with --prd or --line and try again.",
                  file=sys.stderr)
            return 1
        try:
            if "error" in outcome:
                raise outcome["error"]
            got = outcome["plan"]
            dry_base = outcome["base"]
        except until_mod.ConfigError as exc:
            print(f"gbfleet until --dry-run: {exc}", file=sys.stderr)
            return 2
        except (ToolFailed, NotPermitted, ServerUnreachable) as exc:
            print(f"gbfleet until --dry-run: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(got, indent=1, sort_keys=True))
        seeds = got["would_delegate"]
        print(f"\nwould delegate {len(seeds)}: {', '.join(str(x) for x in seeds) or 'nothing'}",
              file=sys.stderr)
        if got["clusters_held"]:
            print(f"{got['clusters_held']} cluster(s) held by another agent and not counted",
                  file=sys.stderr)
        for row in got.get("dependency_holds") or []:
            print(f"{row['item']} held: {row['waiting_on']}", file=sys.stderr)
        for row in got.get("outside_repo") or []:
            print(f"{row['item']} skipped: none of its touchpoints is in {dry_base} "
                  f"({', '.join(row['missing'])})", file=sys.stderr)
        for row in got.get("touchpoints_missing") or []:
            print(f"{row['item']}: {touchpoints_name_no_file(row.get('paths') or [])}",
                  file=sys.stderr)
        if got["capped_by_max_workers"]:
            print(f"capped at --max-workers {args.max_workers}; "
                  f"{got['clusters_free']} clusters are free", file=sys.stderr)
        return 0
    from . import until as until_mod
    if not args.drain and (args.prd or args.line is not None):
        # GRPH-2395, GRPH-2594. A `--prd` / `--line` run creates or reuses its one-scope
        # record, best effort, and prints the sentence. When the scope is already in
        # another record the sentence is `joined <record>` and `run` joins that record;
        # this call still passes no `--drain`.
        note = until_mod.ensure_scope_record(
            planner, prd=args.prd or None, line=args.line if not args.prd else None,
            name=os.environ.get(until_mod._SERVICE_NAME_ENV, ""))
        print(f"gbfleet until: {note}", file=sys.stderr)
    try:
        result = run_until(
            Path(args.repo),
            factory,
            planner,
            supervisor,
            api_key=api_key,
            server=args.server,
            adapter=args.adapter,
            model="" if template else args.model,
            seats=pool,
            wave_name=args.wave,
            limits=until_limits(args),
            workspace=Path(args.workspace) if args.workspace else None,
            debug=args.debug,
            request=args.request,
            prd=args.prd or None,
            line=args.line,
            budget=args.budget or None,
            shared=_shared_servers(args),
            tiers=tiers,
            lane_tiers=lane_tiers,
            launch_for=lambda name, model="", entitlement=None, tuning=None: make_adapter_factory(
                name, None, model, tuning, entitlement=entitlement),
            matrix=matrix_mod.load(Path(args.matrix)) if args.matrix else matrix_mod.load(),
            merge=bool(args.merge),
            merge_prds=(frozenset(p.strip() for p in args.merge_prds.split(",") if p.strip())
                        if args.merge_prds else None),
            follow_watcher_merge=bool(args.follow_watcher_merge),
            base_branch=args.base,
            entitlements=entitlements,
            stall_after=args.stall_after,
            acknowledge_reach=acknowledge,
            on_notice=service_mod.hook_for(args.on_notify),
            # GRPH-2395. The record names the scopes; `run` reads it every cycle.
            **({"drain": args.drain} if args.drain else {}),
        )
    except RepoLocked as exc:
        print(f"gbfleet until: {exc}", file=sys.stderr)
        return 3
    except NotARepository as exc:
        print(f"gbfleet until: {exc}", file=sys.stderr)
        return 2
    finally:
        planner.close()
        supervisor.close()

    emit_until(result)
    return result.exit


def _serve_stdio(args) -> int:
    """Hold the repository and serve the local surface until stdin closes.

    The lock is held for the whole process (D-h): a second supervisor on this repository
    refuses to start rather than exceeding --max-workers between them, which is what
    makes that cap correct rather than approximate.
    """
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet mcp: ${API_KEY_ENV} is not set", file=sys.stderr)
        return 2

    # No `--repo`: the checkout around the directory the harness started us in (GRPH-2688).
    repo = Path(args.repo or ".")
    try:
        root = repo_root(repo)
    except NotARepository as exc:
        print(f"gbfleet mcp: {exc}", file=sys.stderr)
        return 2

    # GRPH-928: when a user-level MCP config outranks the repo's .mcp.json, this process
    # starts with --repo pointing at a DIFFERENT repository than the session's cwd. The
    # planner then sees fleet tools for the wrong project and believes they work. Refuse
    # rather than silently serve the wrong repo — the fix is to remove the shadowing entry
    # from the user config, not to guess which repo was meant.
    try:
        cwd_root = repo_root(Path.cwd())
    except NotARepository:
        cwd_root = None
    if cwd_root is not None and root.resolve() != cwd_root.resolve():
        print(
            f"gbfleet mcp: --repo {root} does not match this session's cwd ({Path.cwd()}).\n"
            f"     A user-level MCP config (~/.claude.json or ~/.grok/config.toml) is likely "
            f"shadowing the repo's .mcp.json.\n"
            f"     Remove the gbfleet entry for {root.name} from the user config, or start "
            f"this session from inside {root}.",
            file=sys.stderr,
        )
        return 2

    project = (args.project or "").strip()
    if not project:
        # GRPH-2688. The global harness entry (Grok, Codex) names no project, so the one
        # entry serves every adopted repository: the project is the one whose repository
        # this checkout is. Unresolved refuses, exactly as `gban setup` does — serving some
        # other project's fleet because it happened to be the key's default is the
        # shadowing GRPH-928 refuses above, arrived at by a different road.
        resolver = Graphban(base_url=args.server, api_key=api_key, allowed=RESOLVE_READS)
        try:
            project, how = resolve_project_here(resolver, root)
        except Unresolved as exc:
            print(f"gbfleet mcp: {exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # unreachable server, refused key: still no project
            print(f"gbfleet mcp: could not resolve a project for {root} ({exc}). "
                  f"Name one with --project", file=sys.stderr)
            return 2
        finally:
            resolver.close()
        print(f"gbfleet mcp: project {project} — {how} (from this directory)", file=sys.stderr)
    client = Graphban(base_url=args.server, api_key=api_key, allowed=SPAWN_READS, project_id=project)

    workspace = Path(args.workspace) if args.workspace else root.parent / f"{root.name}-gbfleet"
    try:
        tiers = TierTable.parse(args.tier)
    except ValueError as exc:
        print(f"gbfleet stdio: {exc}", file=sys.stderr)
        return 2
    try:
        with hold(root) as acquired:
            fleet = Fleet(
                repo=root,
                workspace=workspace,
                client=client,
                launch_for=lambda name, model="", tuning=None: make_adapter_factory(name, None, model, tuning),
                lock=acquired,
                limits=Limits(max_workers=args.max_workers, child_wall_clock=args.child_wall_clock,
                          registration_window=args.registration_window),
                tiers=tiers,
                matrix=matrix_mod.load(Path(args.matrix)) if args.matrix else matrix_mod.load(),
                shared=_shared_servers(args),
            )
            fleet.profile, fleet.policy, pref_note, fleet.measured, fleet.cap_measured, tier_map = read_preferences(client)
            print(f"gbfleet mcp: {pref_note}", file=sys.stderr)
            _apply_tier_map(fleet, tier_map)
            # GRPH-1012: the ref every child this process cuts, resolved ONCE here and
            # fetched, so `spawn` cannot inherit whatever branch this checkout happens to be
            # standing on. A base the remote does not have is printed and left UNRESOLVED
            # rather than exiting: the MCP client has already opened a handshake and dying
            # here breaks it (GRPH-881), while `spawn` then refuses as a tool error naming
            # it — which is where a planner can actually read the reason.
            try:
                fleet.base = resolve_wave_base(root, client)
                print(f"gbfleet mcp: base {fleet.base.describe()}", file=sys.stderr)
            except BaseBranchNotFound as exc:
                print(f"gbfleet mcp: base unresolved — {exc}", file=sys.stderr)
            # GRPH-1011. The same sweep `gc` runs, over EVERY repository this state
            # directory names rather than only this one — the trees that need it belong to
            # the clone nobody starts a supervisor on again. Inside the lock, so this
            # repository answers "held" to the sweep's own try-acquire and is skipped by the
            # rule that protects every other live supervisor.
            for line in adopt_mod.sweep().lines:
                print(f"gbfleet mcp: gc: {line}", file=sys.stderr)
            if acquired.takeover:
                leftover, _occupied, notes = adopt_mod.recover(root, workspace)
                fleet.children.extend(leftover)
                for child in leftover:
                    tail = child.branch.rsplit("-", 1)[-1]
                    if tail.isdigit():
                        fleet.started = max(fleet.started, int(tail))
                for note in notes:
                    print(f"gbfleet mcp: {note}", file=sys.stderr)
            serve(fleet)
    except RepoLocked as exc:
        # GRPH-881: instead of exiting, attach read-only. The MCP client (Grok) auto-starts
        # this process at session start; exiting before initialize breaks the handshake.
        # A planner holding `mcp` must still see the running wave and be able to stop children,
        # while spawn refuses as a tool error naming the holder.
        return _serve_attached(root, workspace, client, exc, args)
    finally:
        client.close()
    return 0


def _serve_attached(root: Path, workspace: Path, client: Graphban,
                    exc: RepoLocked, args) -> int:
    """Serve MCP read-only, attached to the holder's children (GRPH-881).

    The lock is held by another supervisor. We do NOT take it. We read the holder's
    children.json, attach to live pids, and serve ps/stop/orphans while spawn refuses.
    """
    holder = exc.holder
    who = describe_holder(holder) if holder else "unknown holder"
    print(f"gbfleet mcp: attached read-only to {root} held by {who}", file=sys.stderr)

    try:
        tiers = TierTable.parse(args.tier)
    except ValueError as exc_tier:
        print(f"gbfleet mcp: {exc_tier}", file=sys.stderr)
        return 2

    children = _load_holders_children(root)
    print(f"gbfleet mcp: observing {len(children)} live child(ren)", file=sys.stderr)

    fleet = Fleet(
        repo=root,
        workspace=workspace,
        client=client,
        launch_for=lambda name, model="", tuning=None: make_adapter_factory(name, None, model, tuning),
        lock=None,
        limits=Limits(max_workers=args.max_workers, child_wall_clock=args.child_wall_clock,
                          registration_window=args.registration_window),
        tiers=tiers,
        matrix=matrix_mod.load(Path(args.matrix)) if args.matrix else matrix_mod.load(),
        shared=_shared_servers(args),
        attached_holder=holder,
        # GRPH-1011: attach mode is STATED here, not read off `holder`. `holder` is None
        # whenever the lock file was empty, and an empty lock file is not an unheld one —
        # a gc sweep holds the flock for the length of its pass and deliberately writes no
        # record (see `lock.sweep_hold`). Inferring read-only from a parseable holder let an
        # `mcp` started during any sweep serve as a FULL supervisor without the lock.
        attached=True,
    )
    fleet.children.extend(children)
    fleet.profile, fleet.policy, pref_note, fleet.measured, fleet.cap_measured, tier_map = read_preferences(client)
    print(f"gbfleet mcp: {pref_note}", file=sys.stderr)
    _apply_tier_map(fleet, tier_map)
    serve(fleet)
    return 0


def _load_holders_children(root: Path) -> list:
    """Read the holder's children.json and attach to live pids. Dead children are skipped.

    Does NOT salvage: we are observers, not owners. The holder manages those trees.
    """
    path = adopt_mod.children_path(root)
    loaded = adopt_mod.load(path)
    if isinstance(loaded, adopt_mod.UnadoptableFile):
        return []
    attached = []
    for snap in loaded:
        verdict = adopt_mod.classify(snap)
        if verdict.fate == "attached":
            try:
                attached.append(adopt_mod.attach(snap))
            except OSError:
                pass
    return attached


def _apply_tier_map(fleet: Fleet, tier_map) -> None:
    """Layer this deployment's tier map onto the packaged matrix, once, at wave start.

    Fixed for the life of the process like the tier table beside it (PRD-36 D16): a map that
    could change mid-wave would make "what did that child run" unanswerable from the record
    afterwards. An unreachable server leaves the packaged matrix in place — `read_preferences`
    already said so in the note printed beside this call, and `tier_map.reachable` keeps the
    two states apart for anything that reads the fleet later.
    """
    fleet.tier_map = tier_map
    if fleet.matrix is None:
        return
    fleet.matrix, notes = tier_map.apply(fleet.matrix)
    for note in notes:
        print(f"gbfleet mcp: {note}", file=sys.stderr)


def _shared_servers(args) -> dict:
    """The servers named with `--mcp-server`, resolved before anything is spawned (GRPH-816).

    Resolved HERE rather than per child so a typo refuses the run instead of the fourth
    worktree, and so the refusal reaches a terminal rather than a child's stderr.

    Unions with the project's `.gbfleet/servers` (GRPH-998), read from the repository ROOT:
    `--repo` may be a subdirectory, and reading beside it would find nothing and grant nothing
    — a mis-pointed flag passing as a project that listed no servers.

    The files are the ones the child harness loads (GRPH-1038): `~/.grok/config.toml` and
    then `~/.claude.json` for `--adapter grok` (grok merges both; its own stanza wins),
    `~/.claude.json` for claude, and Claude's file again for an adapter with no known
    user-level config. A command with no `--adapter` (stdio `mcp`) stays
    on that default. Passing the paths in here, rather than inside `grants`, is the call
    a wave actually makes — a correct `source_for` that this function never asks is a
    check that still refuses grok for a missing Claude server.
    """
    from . import mcpshare

    try:
        root = repo_root(Path(getattr(args, "repo", ".") or "."))
    except NotARepository as exc:
        print(f"gbfleet: {exc}", file=sys.stderr)
        raise SystemExit(2)
    try:
        adapter = getattr(args, "adapter", "") or ""
        return mcpshare.grants(
            list(getattr(args, "mcp_server", []) or []),
            root,
            mcpshare.source_for(adapter),
        )
    except mcpshare.ShareRefused as exc:
        print(f"gbfleet: {exc}", file=sys.stderr)
        raise SystemExit(2)


def _list_unreported(name: str, event: str, argv: list[str], kind: str) -> int:
    """Print the window's unreported attempts. Writes nothing, including on a failed read:
    a list that could not be fetched is not an empty window."""
    server = service_mod.value_of(argv, "--server") or ""
    if not server:
        print(f"gbfleet service: {name!r} names no --server, so the unreported attempts "
              "cannot be listed; nothing was cleared", file=sys.stderr)
        return 2
    key = teardown_mod.read_key(service_mod.credential_path(name, kind))
    if not key:
        print(f"gbfleet service: no API key for {name!r}; the window cannot be listed "
              "and nothing was cleared", file=sys.stderr)
        return 2
    project = service_mod.value_of(argv, "--project") or ""
    client = Graphban(base_url=server, api_key=key, project_id=project,
                      allowed=watcher_mod.WATCHER_TOOLS)
    try:
        now = datetime.now(timezone.utc)
        try:
            rows = client.get_watcher_attempts(
                now - spend_mod.WINDOW, watcher_mod.wave_tag(event))
            found = spend_mod.unreported_attempts(
                rows, now=now, skip=spend_mod.cleared(watcher_mod.state_dir(event)))
        except (ObservationRefused, TypeError, ValueError, KeyError) as exc:
            print(f"gbfleet service: the window could not be read ({exc}); nothing was cleared",
                  file=sys.stderr)
            return 1
    finally:
        client.close()
    print(spend_mod.format_unreported(found, name=name))
    return 0


def _clear_spend(name: str, attempts: list[str], *, list_only: bool = False) -> int:
    """`gbfleet service clear-spend --name N ATTEMPT...` (GRPH-2288, GRPH-2737): read the
    watcher's event from its installed unit and clear every named unreported child in one
    write. `--list` prints the window and clears nothing."""
    found = service_mod.host()
    if not found.kind:
        print(f"gbfleet service: {found.why}", file=sys.stderr)
        return 1
    argv = service_mod.until_args_of(name, found.kind)
    event = service_mod.value_of(argv or [], "--on")
    if not event:
        print(f"gbfleet service: {name!r} is not an installed standing watcher (no `--on` in "
              "its unit); nothing to clear", file=sys.stderr)
        return 2
    ids = [a.strip() for a in attempts if a.strip()]
    if list_only and ids:
        print("gbfleet service: --list prints the window and clears nothing; "
              "pass attempt ids without --list", file=sys.stderr)
        return 2
    if list_only:
        return _list_unreported(name, event, argv or [], found.kind)
    if not ids:
        print("gbfleet service: name the attempt ids the watcher's notice gave, "
              "or pass --list to see them", file=sys.stderr)
        return 2
    written = spend_mod.clear_unreported(watcher_mod.state_dir(event), *ids)
    if len(written) == 1:
        print(f"{name}: attempt {written[0]} cleared; the watcher's next cycle may start work "
              "if nothing else blocks it")
    else:
        print(f"{name}: attempts {', '.join(written)} cleared; the watcher's next cycle may "
              "start work if nothing else blocks it")
    return 0


def _service(args) -> int:
    """`gbfleet service …`. Every refusal is printed and returns 2; nothing half-writes."""
    act = getattr(args, "act", None)
    if not act:
        print("gbfleet service: no action given. Try `gbfleet service --help`.",
              file=sys.stderr)
        return 2

    if act == "restart":
        try:
            done = service_mod.restart(args.name)
        except service_mod.Refused as exc:
            print(f"gbfleet service: {exc}", file=sys.stderr)
            return 2
        print(done.line())
        # Running, still spawn-scheduled with a next start, or idle after a clean
        # exit is the answer. Unknown is not success: the supervisor did not say.
        if done.accepted:
            return 0
        return 1

    if act == "status":
        found = service_mod.host()
        if not found.kind:
            print(f"gbfleet service: {found.why}", file=sys.stderr)
            return 1
        names = [args.name] if args.name else service_mod.installed_names(found.kind)
        if not names:
            print(f"no drain installed ({found.kind})")
            return 0
        code = 0
        for one in names:
            state = service_mod.status(one, kind=found.kind)
            _service_status(state)
            # A unit file with no job will not restart. Exit 0 here read as a
            # drain between cycles (GRPH-1852). Any other not-running state
            # still exits 0: last exit is the signal, and idle is success.
            if state.not_loaded:
                code = 1
        return code

    if act == "clear-spend":
        return _clear_spend(args.name, list(args.attempt or []), list_only=bool(args.list))

    if act == "uninstall":
        # GRPH-2395. A `--prd` / `--line` unit's one-scope drain record is released with the
        # unit (best effort, one line), so its scope can join another drain afterwards.
        from . import drain as drain_mod
        found = service_mod.host()
        if found.kind:
            drain_mod.release_record(args.name, found.kind)
        try:
            # GRPH-2697: the key minted for this service is revoked before its file goes.
            done = service_mod.uninstall_revoking(args.name)
        except service_mod.Refused as exc:
            print(f"gbfleet service: {exc}", file=sys.stderr)
            return 2
        for line in done.lines:
            print(line)
        for path in done.removed:
            print(f"removed {path}")
        if not done.removed:
            print(f"nothing to remove for {args.name!r}")
        for problem in done.problems:
            print(f"gbfleet service: {problem}", file=sys.stderr)
        return 0 if done.ok else 1

    rest = [a for a in (args.rest or []) if a != "--"]
    if getattr(args, "drain", "") and rest and "--drain" not in rest \
            and not any(a.startswith("--drain=") for a in rest):
        # In front: anything after a child command template belongs to that template.
        rest = ["--drain", args.drain, *rest]
    # No until arguments is not "nothing to run" when that name already has a unit.
    # Status tells the operator to run exactly `install --name X`, and that command
    # has to load the unit as written (GRPH-1872). A name with no unit still falls
    # through to the refusal inside this branch.
    if not rest:
        if args.name is None:
            args.name = service_mod.DEFAULT_NAME
        return _reload_named_service(args)
    try:
        plan = service_mod.make_plan(rest, name=args.name, every=args.every,
                                      on_notify=args.on_notify,
                                      credential=args.credential)
    except service_mod.Refused as exc:
        print(f"gbfleet service: {exc}", file=sys.stderr)
        return 2

    if plan.renamed:
        print(f"name  {plan.name} ({service_mod.DEFAULT_NAME} is installed for another "
              f"repository or project; use --name {plan.name} with status and uninstall)")
    if args.dry_run:
        _print_observations_warning(_observations_warning_for_plan(plan))
        print(f"# would write {plan.unit_path}")
        if plan.credential:
            print(f"# loads {plan.env_path} (borrowed from {plan.credential}; not written)")
        else:
            print(f"# and {plan.env_path} (owner-only, ${service_mod.API_KEY_ENV})")
        print(service_mod.render(plan).decode("utf-8", "replace"))
        return 0

    try:
        done = service_mod.install(plan, os.environ.get(API_KEY_ENV, ""))
    except service_mod.Refused as exc:
        print(f"gbfleet service: {exc}", file=sys.stderr)
        return 2
    role = _observations_warning_for_plan(plan)
    if role:
        done.warnings.append(role)

    print(f"runs  {plan.binary} until {' '.join(plan.until_args)}")
    print(f"every {plan.every}s (one planner registration per cycle)")
    print(f"wrote {plan.unit_path}")
    if plan.credential:
        print(f"loads {plan.env_path} (borrowed from {plan.credential}; not written, and "
              "uninstall leaves it)")
    else:
        print(f"wrote {plan.env_path} (owner-only)")
    print(f"logs  {plan.log_path}")
    # Named because it is a consequence nobody expects: the lock is per git COMMON DIR, so a
    # running drain refuses every interactive `gbfleet up` on this clone for as long as it
    # runs. Two drains want two clones, not two worktrees.
    print(f"holds the repo lock for {plan.common_dir} while it runs")
    for warning in done.warnings:
        print(f"WARNING {warning}", file=sys.stderr)
    if done.running:
        print(f"{plan.name}: running")
        return 0
    # Accepted is not running — but for THIS service, not running is usually correct. `until`
    # exits when there is no ready work, so a healthy drain is idle for most of every cycle,
    # and reporting that as a failed install would train an operator to ignore the one case
    # that matters. The last exit code is what separates them.
    if done.state is not None and done.state.idle:
        print(f"{plan.name}: ran and exited 0 — that is what `until` does when there is no "
              f"ready work. Next run in {plan.every}s")
        return 0
    if done.state is not None and done.state.unsettled:
        # GRPH-1698: exited 0 but not idle — unready line work, or no reason in the log yet.
        # Not idle, and not a crash either: say which, and do not fail the install.
        print(f"{done.state.line()}. Next run in {plan.every}s")
        return 0
    if done.state is not None and done.state.not_loaded:
        # GRPH-2790. No job at all, so there is no last exit and no log to send anyone to.
        print(service_mod.not_loaded_line(plan.name, plan.kind, plan.unit_path, done.detail),
              file=sys.stderr)
        return 1
    code = "unknown" if done.state is None or done.state.last_exit is None \
        else done.state.last_exit
    # GRPH-1312: the err log's last line is the drain's own reason; the loader's output
    # (`done.detail`) is launchctl/systemctl talking, and usually says nothing.
    why = ((done.state.reason if done.state is not None else "")
           or service_mod.err_reason(plan.name) or done.detail
           or "the supervisor gave no reason")
    print(f"{plan.name}: NOT running, last exit {code} — {why}", file=sys.stderr)
    print(f"        {plan.err_path} is where it said why", file=sys.stderr)
    return 1


def _drain(args) -> int:
    """`gbfleet drain create|remove|rekey|status` (GRPH-1974, GRPH-1976, GRPH-2600)."""
    act = getattr(args, "act", None)
    if act == "remove":
        return drain_mod.remove(args.name)
    if act == "rekey":
        return drain_mod.rekey(args.name)
    if act == "status":
        return _drain_status(args)
    if act != "create":
        print("gbfleet drain: no action given. Try `gbfleet drain create --help`.",
              file=sys.stderr)
        return 2
    opts = drain_mod.Options(
        prd=args.prd, like=args.like, repo=args.repo, name=args.name, server=args.server,
        project=args.project, adapter=args.adapter, tier=list(args.tier),
        max_workers=args.max_workers, allow=list(args.allow), merge=args.merge,
        every=args.every, dry_run=args.dry_run)
    return drain_mod.create(opts, show_status=_service_status)


def _drain_status(args) -> int:
    """`gbfleet drain status <record>`: the same hosts `fleet_status.drains[]` lists."""
    from .client import gban_url

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet drain status: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    server = (args.server or "").strip() or gban_url()
    if not server:
        print("gbfleet drain status: pass --server (no server recorded by `gban login`)",
              file=sys.stderr)
        return 2
    client = Graphban(server, api_key, allowed=SCRIPTING_READS, project_id=args.project or "")
    try:
        code, text = drain_mod.record_status(client, args.record)
    except (ToolFailed, NotPermitted, ServerUnreachable, ProtocolError) as exc:
        print(f"gbfleet drain status: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    print(text, file=sys.stderr if code else sys.stdout)
    return code


def _reload_named_service(args) -> int:
    """`install --name X` with no `until` arguments: load the unit already on disk.

    Does not render a new unit: that would need the `until` arguments the operator was
    not given. It does rewrite the unit's `<name>.env` from the key now in
    `$GBFLEET_API_KEY` (GRPH-2297 D2), so a reload picks up a rotated key.
    """
    try:
        if args.dry_run:
            path = service_mod.installed_unit_path(args.name)
            print(f"# would load {path} without rewriting it")
            return 0
        # Called only for its raise: no unit on disk is a named refusal before any write.
        service_mod.installed_unit_path(args.name)
        # D2: a reload rewrites the unit's key file from the key now resolved, so a drain
        # whose key drifted picks up the new one. The unit file itself is not touched.
        for warning in service_mod.refresh_env(args.name, os.environ.get(API_KEY_ENV, "")):
            print(f"WARNING {warning}", file=sys.stderr)
        state = service_mod.reload_installed(args.name)
    except service_mod.Refused as exc:
        print(f"gbfleet service: {exc}", file=sys.stderr)
        return 2
    print(f"loaded {state.unit_path} (existing arguments unchanged)")
    _service_status(state)
    # Still not loaded means the supervisor did not take the unit. A job we could
    # not ask about is the same failure: reporting success would hide it.
    if state.not_loaded or state.running is None:
        return 1
    if state.running or state.idle or state.unsettled:
        return 0
    return 1


def _print_observations_warning(text: str) -> None:
    if text:
        print(f"WARNING {text}", file=sys.stderr)


def _observations_warning_for_plan(plan) -> str:
    """Warn when the key this unit would store cannot record observations (GRPH-1348).

    No server or no key is "", not a warning: the probe cannot be asked, and a warning
    for a flag the operator did not pass would be a guess. The probe stays out of
    `service.install` so a unit test that writes a plan does not dial the network.
    """
    from .until import observations_role_warning

    server = service_mod._value_of(plan.until_args, "--server")
    key = os.environ.get(API_KEY_ENV, "")
    if not server or not key:
        return ""
    project = service_mod._value_of(plan.until_args, "--project")
    client = Graphban(base_url=server, api_key=key, project_id=project or "")
    return observations_role_warning(client)


def _service_status(state) -> None:
    """One drain, and the two facts that are invisible from anywhere else."""
    print(state.line())
    for text in service_mod.notice_lines(state.notice):
        print(text)
    for text in service_mod.stage_lines(getattr(state, "stage_totals", None)):
        print(text)
    if state.kind == "systemd":
        # Printed whatever the answer, because "no" here is the difference between a service
        # that survives your logout and one that does not, and it is invisible from every
        # other reading.
        answer = {True: "yes", False: "NO — services stop at your last logout "
                                      "(`loginctl enable-linger`)",
                  None: "could not ask"}[state.linger]
        print(f"  linger: {answer}")
    if state.kind == "schtasks" and state.logon_policy:
        # Named, not guessed (GRPH-852): InteractiveToken ≈ LaunchAgent.
        print(f"  logon:  {state.logon_policy}")
    if not state.installed:
        return
    if state.env_path is not None:
        # The file, never its contents (GRPH-2293).
        whose = (f"borrowed from {state.credential}" if state.credential
                 else "its own")
        print(f"  key:    {state.env_path} ({whose})")
    if state.path_env:
        print(f"  PATH:   {state.path_env}")
    else:
        print("  PATH:   EMPTY — this service cannot find any vendor CLI")


def _surface(args) -> int:
    """Print the discrepancy report, and store it when a project was named."""
    inventory = surface_mod.scan(Path(args.repo))
    print(surface_mod.render(inventory), end="")
    api_key = os.environ.get(API_KEY_ENV)
    if not (args.server and api_key and args.project):
        print(
            "\nnot stored. Pass --server, --project and set "
            f"${API_KEY_ENV} to put this on the Harness page.",
            file=sys.stderr,
        )
        return 0
    posted = Graphban(args.server, api_key, project_id=args.project).post_surface(
        project_id=args.project, host=surface_mod.host_name(), harnesses=inventory["harnesses"],
    )
    if posted is None:
        print("\nnot stored: the ledger did not accept the report", file=sys.stderr)
        return 1
    print(f"\nstored for {args.project} from {surface_mod.host_name()}")
    return 0


#: GRPH-1823. Printed when check-touchpoints could not read `build.generated_files`
#: and fell back to the built-in list. The supervisor logs the same fact; this command
#: is the only place the child looks, so a missing sentence would read as "the project
#: allows exactly these files".
RULE_UNREAD = "the project's generated-files rule was not read"

#: Seat files that carry the graphban URL and key inside the checkout. Claude's seat
#: is a temp file outside the tree; with neither URL nor key here the command says
#: the rule was not read rather than guessing a server.
_SEAT_SPECS = (
    (".grok/config.toml", "toml"),
    (".cursor/mcp.json", "json"),
    (".grok/mcp.json", "json"),
    (".agents/mcp_config.json", "json"),
)


def _base_of_mcp(url: str) -> str:
    """The Graphban base URL. A seat stores the MCP endpoint, which already ends in `/api/mcp`."""
    url = url.strip().rstrip("/")
    suffix = "/api/mcp"
    if url.endswith(suffix):
        url = url[: -len(suffix)].rstrip("/")
    return url


def _header_key(headers: object) -> str:
    if not isinstance(headers, dict):
        return ""
    for name, value in headers.items():
        if str(name).lower() == "x-api-key" and isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _pair_from_spec(spec: object) -> tuple[str, str] | None:
    if not isinstance(spec, dict):
        return None
    # Antigravity's seat (`.agents/mcp_config.json`) writes `serverUrl` and the
    # binary refuses `url` / `httpUrl`. Skipping `serverUrl` returns no pair for
    # that file, and check-touchpoints then holds a generated file the supervisor
    # lets through.
    raw = spec.get("serverUrl") or spec.get("url") or spec.get("httpUrl") or ""
    if not isinstance(raw, str) or not raw.strip().startswith(("http://", "https://")):
        return None
    key = _header_key(spec.get("headers"))
    base = _base_of_mcp(raw)
    if not key or not base:
        return None
    return base, key


def _credentials_in(doc: object, *, toml: bool) -> tuple[str, str] | None:
    if not isinstance(doc, dict):
        return None
    servers = doc.get("mcp_servers") if toml else (doc.get("mcpServers") or doc.get("mcp_servers"))
    if not isinstance(servers, dict):
        return None
    # The seat's own entry. A shared server can also send an API-key header, and
    # using that would read some other project's rule — or none.
    return _pair_from_spec(servers.get("graphban"))


def seat_credentials(checkout: Path) -> tuple[str, str] | None:
    """`(base URL, api key)` from a seat file in `checkout`, or None.

    The child is told to run check-touchpoints with no server flag. The seat the
    supervisor wrote into the worktree is the pair it already uses to reach the
    ledger. A key with no server, or a file that does not parse, is not that pair.
    """
    import tomllib

    root = Path(checkout)
    for rel, kind in _SEAT_SPECS:
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
            doc = tomllib.loads(text) if kind == "toml" else json.loads(text)
        except (OSError, UnicodeError, ValueError):
            continue
        found = _credentials_in(doc, toml=kind == "toml")
        if found:
            return found
    return None


def _generated_decision(client) -> tuple[tuple[str, ...], str]:
    """Paths the hold ignores, and why the project's rule was not read (or "").

    The same split `_note_touchpoints` makes. An observing rule was read and still
    ignores only the built-in list. `generated_paths` is not this split: it returns
    the configured list even while the rule is observing, which would let a file
    through that the supervisor still holds.
    """
    from .supervisor import DEFAULT_GENERATED, _generated_rule

    configured, observing, why = _generated_rule(client)
    # Same line as `_note_touchpoints`. An unread rule already came back as the
    # built-in list; an observing one still has to be swapped for it here.
    allowed = DEFAULT_GENERATED if observing else configured
    return allowed, why


def _recover(args) -> int:
    """`gbfleet recover` (GRPH-1022). Exit 0 proposed (or listed / dry run), 1 refused."""
    from . import supervisor as sup
    from . import worktree as wt_mod

    repo = Path(args.repo).resolve()
    if not args.branch:
        remote = wt_mod.remote_for(repo)
        base = args.base or (wt_mod.default_ref(repo, remote) if remote else "")
        if not base:
            print("gbfleet recover: no trunk to judge against; pass --base", file=sys.stderr)
            return 2
        rows = [o for o in wt_mod.orphans(repo, base=base) if o.salvaged]
        for o in rows:
            print(f"{o.branch}\t{o.commit[:12]}\tsalvage of "
                  f"{', '.join(o.item_keys) or '(no item named)'}\t{o.subject}")
        if not rows:
            print(f"no unattended gb/ branch carries a salvage beyond {base}")
        return 0
    got = sup.recover_branch(repo, args.branch, args.item, base=args.base,
                             dry_run=args.dry_run)
    if got.reason:
        print(f"gbfleet recover: {args.branch}: {got.reason}", file=sys.stderr)
        return 1
    if got.dry_run:
        print(f"{args.branch} -> {args.item}: would replay {len(got.commits)} commit(s), "
              f"{len(got.salvages)} of them salvage")
        return 0
    print(f"{args.branch} -> {got.recovered}: {got.url}")
    return 0


def _prereview(args) -> int:
    """`gbfleet prereview` (GRPH-2903). 0 clean, 1 something to fix, 2 a check did not run."""
    from . import worktree as wt_mod

    got = wt_mod.prereview(Path(args.path), args.base)
    print(prereview_report(got))
    if got.blocked:
        return 1
    return 2 if got.not_run else 0


def prereview_report(got) -> str:
    """What the child reads. Every line names a file, or a check that did not run."""
    lines: list[str] = []
    if got.conflicts:
        lines.append(f"prereview: HEAD conflicts with {got.ref} in {len(got.conflicts)} file(s); "
                     f"merge {got.ref} in and resolve before moving to review: "
                     + ", ".join(got.conflicts))
    if got.findings:
        lines.append(f"prereview: bandit has {len(got.findings)} finding(s) CI's scans_clean "
                     "would fail; fix each or add `# nosec <rule>` with its reason:")
        lines.extend(f"  {f}" for f in got.findings)
    failed = getattr(got, "failed", [])
    if failed:
        names = list(dict.fromkeys(f.split(": ", 1)[0] for f in failed))
        lines.append(f"prereview: declared check(s) CI would fail: {', '.join(names)}; fix each "
                     "and commit:")
        lines.extend(f"  {f}" for f in failed)
    for why in got.not_run:
        lines.append(f"prereview: NOT RUN — {why}")
    if not lines:
        lines.append(f"prereview: merges clean into {got.ref}; no bandit findings")
    # GRPH-3208: which declared checks passed and which no change called for. A repo that
    # declares none prints exactly what it printed before.
    if getattr(got, "passed", []):
        lines.append(f"prereview: declared checks passed: {', '.join(got.passed)}")
    if getattr(got, "skipped", []):
        lines.append(f"prereview: declared checks skipped, no changed path calls for them: "
                     f"{', '.join(got.skipped)}")
    return "\n".join(lines)


def _check_touchpoints(args) -> int:
    from . import touchpoints as tp_mod
    from .supervisor import is_generated

    try:
        measured = tp_mod.measure_checkout(args.path)
    except ValueError as exc:
        print(f"gbfleet check-touchpoints: {exc}", file=sys.stderr)
        return 2

    client = None
    try:
        creds = seat_credentials(Path(args.path))
        if creds is not None:
            base, key = creds
            # The default allowlist is the supervisor's two reads and does not include
            # this one. Passing it is what makes the read happen; omitting it falls
            # back to the built-in list and says so.
            client = Graphban(
                base_url=base, api_key=key, allowed=frozenset({"get_rule_toggles"}),
            )
        allowed, why = _generated_decision(client)
    finally:
        if client is not None:
            client.close()

    # GRPH-2958: a file declared only by `file::symbol` is judged by the symbols changed in it,
    # as the supervisor's gate judges it. Read only when such a declaration is there.
    symbols = (tp_mod.checkout_symbols(args.path)
               if any("::" in d for d in args.declared or []) else None)
    missing = tp_mod.gate_missing(
        measured, args.declared, ignore=lambda path, paths=allowed: is_generated(path, paths),
        symbols=symbols,
    )
    foreign, theirs = tp_mod.foreign_in_checkout(args.path, args.item or "")
    said = gate_report(missing, item_id=args.item, foreign=foreign, theirs=theirs)
    text = said or "touchpoint gate: every changed file is covered by a declared touchpoint"
    if why:
        text = f"{text}\n{RULE_UNREAD} ({why})"
    # GRPH-2916. The same words a supervisor's hold uses, so the two can be compared.
    base = tp_mod.checkout_base(args.path)
    text += f"\nmeasured from {base[:12]}" if base else "\nmeasured from HEAD: no trunk ref"
    print(text)
    return 1 if said else 0


def _pairs(flags: list[str], what: str) -> list[tuple[str, str]]:
    out = []
    for flag in flags or []:
        key, sep, value = flag.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise ValueError(f"{what} {flag!r}: expected PIECE=<value>")
        out.append((key.strip(), value.strip()))
    return out


def _piece(args, *, start=None) -> int:
    """`gbfleet piece plan|run` (GRPH-2838). `start` replaces the vendor launch in tests."""
    import signal
    import subprocess

    from . import block as block_mod
    from . import pieces as pieces_mod

    def stopped(signum, _frame):
        # `run` stops its subagents on the way out; the default action would not.
        raise SystemExit(128 + signum)

    if args.act not in ("plan", "run"):
        print("gbfleet piece: say `plan` or `run`", file=sys.stderr)
        return 2
    try:
        marks = dict(_pairs(args.tier, "--tier"))
        if bad := sorted(t for t in marks.values() if t not in pieces_mod.TIERS):
            raise ValueError(f"--tier: {', '.join(bad)} is not one of "
                             f"{', '.join(pieces_mod.TIERS)}")
        tree = Path(args.path).resolve()
        handout = pieces_mod.read(tree)
        done = block_mod.done_pieces(tree, handout.item, handout.block)
        if args.act == "plan":
            print(pieces_mod.plan_text(handout, done, marks))
            return 0
        if done is None:
            # Not "nothing is done": a finished piece would be handed out again.
            raise ValueError("the branch could not be read for finished pieces")
        notes: dict[str, str] = {}
        for pid, text in _pairs(args.note, "--note"):
            notes[pid] = (notes[pid] + "\n" + text) if pid in notes else text
        more: dict[str, list[str]] = {}
        for pid, path in _pairs(args.widen, "--widen"):
            more.setdefault(pid, []).append(path)
        known = {p.id for p in handout.block.pieces}
        if unknown := sorted({*marks, *notes, *more} - known):
            raise ValueError(f"{handout.item} has no piece {', '.join(unknown)}")
        wanted, refused = pieces_mod.select(handout, done, list(args.pieces))
        wanted = [pieces_mod.widened(p, more) for p in wanted]
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(tree),
                                capture_output=True, text=True).stdout.strip()
        before = signal.signal(signal.SIGTERM, stopped)
        try:
            results = refused + pieces_mod.run(
                handout, tree, wanted, start=start or pieces_mod.adapter_start(tree, branch),
                marks=marks, notes=notes,
                wall_clock=(pieces_mod.WALL_CLOCK if args.wall_clock is None
                            else args.wall_clock),
                say=lambda line: print(line, flush=True))
        finally:
            signal.signal(signal.SIGTERM, before)
    except (pieces_mod.PiecesError, ValueError) as exc:
        print(f"gbfleet piece: {exc}", file=sys.stderr)
        return 2
    pieces_mod.report(results)
    if not results:
        print(f"{handout.item}: no piece is waiting for a subagent")
    return 0 if all(r.state == pieces_mod.DONE for r in results) else 1


def gate_report(missing: list[str], *, item_id: str = "",
                foreign: list[tuple[str, list[str]]] | None = None,
                theirs: set[str] | None = None) -> str:
    """What to tell a child whose branch the touchpoint gate would refuse (GRPH-1393).

    Names the files and the exact call that declares them; that call's `evidence` note is the
    record of the declaration. "" when nothing is outside.

    `foreign` are commits on the branch attributed to another item and `theirs` the files only
    those commits changed (GRPH-2832). Those files are named as that item's and left out of the
    `update_item` call: declaring them on the held item is how a branch carrying another item's
    unmerged work would have been proposed under this one.
    """
    if not missing:
        return ""
    theirs = theirs or set()
    others = [f for f in missing if f in theirs]
    own = [f for f in missing if f not in theirs]
    shown = ", ".join(missing)
    lines = [(
        f"touchpoint gate: {len(missing)} changed file(s) are outside every declared touchpoint "
        f"and the supervisor will NOT open a PR for this branch: {shown}"
    )]
    if foreign and others:
        from .worktree import describe_commits

        named = sorted({i for _sha, ids in foreign for i in ids})
        lines.append(
            f"{len(others)} of them come only from commit(s) attributed to "
            f"{', '.join(named)}, not {item_id or 'this item'}: {describe_commits(foreign)} "
            f"({', '.join(others)}). Do NOT declare them here: this branch carries another "
            "item's work. Rebuild on a branch cut from the base, or block the item naming "
            "the commits."
        )
    if own:
        own_shown = ", ".join(own)
        lines.append(
            f"Declare them: update_item(id=\"{item_id or '<item>'}\", touchpoints={own!r}, "
            f"evidence=[{{\"kind\": \"note\", \"detail\": \"declared touchpoints: "
            f"{own_shown}\"}}])"
        )
    return "\n".join(lines)


def _teardown(args) -> int:
    return teardown_mod.run(args.name, prd=args.prd, dry_run=args.dry_run,
                            keep_clone=args.keep_clone)


def _gc() -> int:
    """Print what a sweep of the state directory did — including what it could not do.

    Exit 1 when a tree is still on disk that the pass could not take away. That is the
    normal outcome for a dirty tree and exactly the one a person has to look at, so a
    scheduled `gc` that always exited 0 would be a tidy-up nobody is ever told failed.
    """
    swept = adopt_mod.sweep()
    for line in swept.lines:
        print(line)
    print(
        f"gbfleet gc: {swept.repos} roster(s) naming {swept.records} worktree(s) — "
        f"{swept.removed} removed ({swept.logs} log dir(s) with them), {swept.live} still "
        f"running, {swept.left_dirty} left for a human, {swept.absent} already gone, "
        f"{swept.locked} repo(s) locked, {swept.unreadable} unreadable"
    )
    if swept.needs_a_human:
        print("gbfleet gc: something is still on disk that this pass could not remove",
              file=sys.stderr)
        return 1
    return 0


def _entitlement(args) -> int:
    from . import entitlements as ent_mod

    try:
        if args.act == "add":
            payload = (json.loads(args.json) if args.json else
                       {"name": args.name, "vendor": args.vendor, "kind": args.kind,
                        "handle": args.handle})
            ent_mod.add(ent_mod.parse(payload))
        elif args.act == "list":
            print(ent_mod.format_list(ent_mod.load()))
        elif args.act == "remove":
            ent_mod.remove(args.name)
        else:
            print("gbfleet entitlement: choose add, list or remove.", file=sys.stderr)
            return 2
    except (ent_mod.EntitlementError, json.JSONDecodeError) as exc:
        print(f"gbfleet entitlement: {exc}", file=sys.stderr)
        return 2
    return 0


def _bench_harvest_reviews(args: argparse.Namespace) -> int:
    from .bench import review as review_mod

    try:
        if args.reviews == "-":
            api_key = os.environ.get(API_KEY_ENV)
            if not (args.server and args.project and api_key):
                raise ValueError(f"with no PAIRS file, pass --server and --project and set ${API_KEY_ENV}")
            pairs = Graphban(args.server, api_key, project_id=args.project).list_sendback_pairs(
                args.project, limit=args.limit)
            pairs = pairs[:args.limit]
        else:
            pairs = json.loads(Path(args.reviews).read_text(encoding="utf-8"))
            if not isinstance(pairs, list) or not all(isinstance(p, dict) for p in pairs):
                raise ValueError("expected a JSON list of objects")
        tasks, dropped = review_mod.harvest_sendbacks(Path(args.repo), pairs)
    except (ValueError, RuntimeError, OSError, ObservationRefused) as exc:
        print(f"gbfleet bench harvest --reviews: {exc}", file=sys.stderr)
        return 1
    out = Path(args.repo) / ".gbfleet" / "bench-review-tasks.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(tasks, indent=2) + "\n", encoding="utf-8")
    for t in tasks:
        print(f"{t['id']}: expect={t['expect']} ref={t['ref'][:10]} {t['title']}")
    for d in dropped:
        print(f"dropped {d.merge_sha[:10]}: {d.reason}" + (f" ({d.detail})" if d.detail else ""))
    kept = sum(1 for t in tasks if t.get("expect") == "bounce")
    print(f"{kept} pair(s) kept ({len(tasks)} tasks), {len(dropped)} dropped; "
          f"nothing was sent to the server ({out}).")
    return 0


def _bench_harvest(args: argparse.Namespace) -> int:
    from .bench import harvest as harvest_mod

    if args.reviews is not None:
        return _bench_harvest_reviews(args)

    sab = frozenset(i.strip() for i in args.sabotage_items.split(",") if i.strip())
    try:
        found = harvest_mod.harvest(Path(args.repo), branch=args.branch, since=args.since,
                                    limit=args.limit, red_sabotage=sab)
        saved = harvest_mod.save(Path(args.repo), found)
    except (RuntimeError, OSError) as exc:
        print(f"gbfleet bench harvest: {exc}", file=sys.stderr)
        return 1
    for c in found.candidates:
        mark = " [sabotage]" if c.sabotage else ""
        print(f"{c.id}: {c.title} base={c.base_sha[:10]} check={c.command} {' '.join(c.tests)}{mark}")
    for d in found.dropped:
        print(f"dropped {d.merge_sha[:10]}: {d.reason}" + (f" ({d.detail})" if d.detail else ""))
    print(f"{len(found.candidates)} candidate(s), {len(found.dropped)} dropped; "
          f"nothing was sent to the server. Choose with `gbfleet bench adopt IDS` ({saved}).")
    return 0


def _load_review_tasks(repo: Path) -> dict[str, dict]:
    """The review tasks `bench harvest --reviews` saved, by id; empty when there are none.
    A shared sign-off saved twice (an older harvest) is one task belonging to every pair."""
    from .bench.review import pair_keys

    path = repo / ".gbfleet" / "bench-review-tasks.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict] = {}
    for r in rows:
        if not (isinstance(r, dict) and r.get("id")):
            continue
        rid = str(r["id"])
        if rid not in out:
            held = dict(r)
            held["pairs"] = pair_keys(held)
            out[rid] = held
            continue
        for key in pair_keys(r):
            if key not in out[rid]["pairs"]:
                out[rid]["pairs"].append(key)
    return out


def _bench_adopt(args: argparse.Namespace) -> int:
    from .bench import harvest as harvest_mod

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet bench adopt: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    cands = harvest_mod.load_candidates(Path(args.repo))
    reviews = _load_review_tasks(Path(args.repo))
    missing = [i for i in args.ids if i not in cands and i not in reviews]
    if missing:
        print(f"gbfleet bench adopt: no harvested candidate or review task {', '.join(missing)}; "
              "run `gbfleet bench harvest` (or `harvest --reviews`) first", file=sys.stderr)
        return 1
    # A review task is adopted with the other task of its pair: the sent-back one counts for
    # F1, the signed-off one for F2, and one alone would score half of what was found.
    # A signed-off commit shared by several send-backs belongs to every one of those pairs.
    from .bench.review import pair_keys

    review_ids: list[str] = []
    for i in args.ids:
        if i in cands or i in review_ids:
            continue
        mine = set(pair_keys(reviews[i]))
        mates = [t for t, row in reviews.items() if mine and mine.intersection(pair_keys(row))]
        for m in mates or [i]:
            if m not in review_ids:
                review_ids.append(m)
        added = [m for m in mates if m != i and m not in args.ids]
        if added:
            print(f"adopting {', '.join(added)} with {i}: the two tasks of a pair go in together")
    args.ids = [i for i in args.ids if i in cands]
    client = Graphban(args.server, api_key, project_id=args.project)
    # Reading the named item is the one extra read adopt needs, on this instance only.
    client.allowed = client.allowed | {"get_item_details"}

    def fetch_item(item_id: str):
        return client.call("get_item_details", id=item_id)

    tasks = []
    for i in args.ids:
        if args.capability is None:
            caps = harvest_mod.capabilities_for_paths(cands[i].touchpoints)
            if harvest_mod.too_many_capabilities(caps):
                print(f"refused {i}: too_many_capabilities (labels {', '.join(caps)}); "
                      "pass --capability to adopt it under one label")
                continue
        spec = harvest_mod.resolve_spec(cands[i], fetch_item)
        if spec is None:
            print(f"dropped {i}: no_spec (no readable item description or merge body)")
            continue
        tasks.append(harvest_mod.to_task(cands[i], args.capability, spec))
    for i in review_ids:
        tasks.append({k: v for k, v in reviews[i].items() if k not in ("pair", "pairs")})
    if not tasks:
        print("gbfleet bench adopt: nothing to adopt; every candidate had no_spec or too many "
              "capabilities", file=sys.stderr)
        return 1
    try:
        version = args.expected_version
        if version is None:
            version = int(client.get_suite(args.project).get("version", 0))
        got = client.adopt_suite(expected_version=version, tasks=tasks)
    except ObservationRefused as exc:
        if exc.status == 409:
            try:
                current = json.loads(exc.body).get("current_version")
            except (ValueError, AttributeError):
                current = None
            print(f"gbfleet bench adopt: the suite moved: expected_version {version} is stale; "
                  f"current version is {current}. Re-run to adopt against it.", file=sys.stderr)
            return 1
        print(f"gbfleet bench adopt: {exc}", file=sys.stderr)
        return 1
    print(f"adopted {len(tasks)} task(s); suite is now version {got.get('version')}")
    return 0


def _bench_run(args: argparse.Namespace) -> int:
    from . import supervisor as sup
    from . import worktree as wt_mod
    from .bench import review as review_mod
    from .bench import trust as trust_mod
    from .bench import run as run_mod
    from .spawn import Reason, stop as stop_child

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet bench run: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    vendor, _, model = args.adapter.partition(":")
    client = Graphban(args.server, api_key, project_id=args.project)
    tasks: list = []
    counts: dict[str, int] = {}
    ids: dict[str, str] = {}
    tpl = None
    if args.suite in ("template", "all"):
        tpl = run_mod.template_suite()
        got = list(tpl.tasks) if tpl else []
        counts["template"] = len(got)
        tasks += got
        if tpl:
            ids["template"] = f"{tpl.id}@{tpl.version}"
    if args.suite in ("repo", "all"):
        try:
            suite_row = client.get_suite(args.project)
        except ObservationRefused as exc:
            print(f"gbfleet bench run: {exc}", file=sys.stderr)
            return 1
        got = [run_mod.task_from_row(r) for r in suite_row.get("tasks") or []]
        counts["repo"] = len(got)
        tasks += got
        ids["repo"] = f"repo@{suite_row.get('version', 0)}"
        if args.suite == "repo" and not got:
            print(run_mod.EMPTY_REPO, file=sys.stderr)
            return 2
    if getattr(args, "quick", False):
        # The fixed quick list, before anything counts `planned`: a quick request's per-task
        # posts accumulate into one quick baseline whose planned is the quick sample's size.
        before = len(tasks)
        tasks = [t for t in tasks if getattr(t, "quick", False)]
        if tpl is not None and "template" in counts:
            counts["template"] = sum(1 for t in tpl.tasks if t.quick)
        if "repo" in counts:
            counts["repo"] = len(tasks) - counts.get("template", 0)
        if before and not tasks:
            print("gbfleet bench run: the suite marks no task quick = true", file=sys.stderr)
            return 2
    suite_id = args.suite if args.suite != "all" else "all"
    suite_version = "+".join(ids.values()) or "0"
    _p, policy, _n, _m, _c, _t = read_preferences(client)
    plan = run_mod.build_plan(tasks, adapter=args.adapter, model=model, suite_id=suite_id,
                              suite_version=suite_version, caps=policy.caps, counts=counts)
    plan.quick = bool(getattr(args, "quick", False))
    if getattr(args, "task", None):
        # The suite's task count, not 1: this task's post joins the pair's partial baseline.
        plan.planned = len(plan.tasks)
        plan.tasks = [p for p in plan.tasks if p.task.id == args.task]
        if not plan.tasks:
            print(f"gbfleet bench run: no task {args.task} in the {args.suite} suite", file=sys.stderr)
            return 2
    repeats = args.repeats if getattr(args, "repeats", None) is not None else (1 if plan.quick else 3)
    if repeats < 1:
        print("gbfleet bench run: --repeats must be at least 1", file=sys.stderr)
        return 2
    plan.repeats = repeats
    for line in plan.describe():
        print(line)
    if repeats > 1:
        print(f"each task runs {repeats} times")
    if args.dry_run:
        print("dry run: nothing was spawned")
        return 0
    if not plan.tasks:
        print("nothing to run")
        return 0
    try:
        # GRPH-2265: gbagent refuses to guess --turns/--window; a bench run passes them on.
        tuning = Tuning(turns=str(getattr(args, "turns", "") or ""),
                        window=str(getattr(args, "window", "") or ""))
        factory = make_adapter_factory(vendor, args.binary, model, tuning)
    except AdapterError as exc:
        print(f"gbfleet bench run: {exc}", file=sys.stderr)
        return 2
    # Template tasks live in the shipped fixture repo, built into the workspace; only
    # repo-suite tasks need the user's repo (PRD-98 section 2: a template run needs no code).
    template_ids = {id(t) for t in (tpl.tasks if tpl else ())}
    needs_user = any(id(p.task) not in template_ids for p in plan.tasks)
    user_repo = repo_root(Path(args.repo)) if needs_user else None
    if args.workspace:
        workspace = Path(args.workspace).expanduser().resolve()
    elif user_repo is not None:
        workspace = user_repo.parent / f"{user_repo.name}-bench"
    else:
        workspace = Path(tempfile.gettempdir()) / "gbfleet-bench"
    fixture_repo = None
    if any(id(p.task) in template_ids for p in plan.tasks):
        try:
            fixture_repo = run_mod.template_fixture(workspace)
        except (OSError, RuntimeError) as exc:
            print(f"gbfleet bench run: cannot build the template fixture: {exc}", file=sys.stderr)
            return 1

    def repo_for(task) -> Path:
        return fixture_repo if id(task) in template_ids else user_repo

    repo = user_repo or fixture_repo
    wave = "bench"
    # A per-run token in every branch/worktree name: a second run on the same repo never
    # meets the first run's `gb/bench-*` branches (GRPH-1904).
    run_tag = uuid.uuid4().hex[:6]
    limits = Limits(max_workers=1, child_wall_clock=args.child_wall_clock,
                    registration_window=args.registration_window)

    cuts: dict[str, int] = {}

    def cut(task, base=None):
        # `base` is a review task's ref: its reviewer reads the change at that commit.
        # A repeat of the same task gets its own branch and worktree.
        cuts[task.id] = cuts.get(task.id, 0) + 1
        again = f"-r{cuts[task.id]}" if cuts[task.id] > 1 else ""
        return sup._tree_for(repo_for(task), workspace, wave, run_tag + "-" + "".join(
            c if c.isalnum() else "-" for c in task.id) + again, base=base or task.base_sha,
            host=sup.saved_host_id())

    def start(tree, code, task, scratch, review_skip=()):
        # The scratch client carries the scratch project's key; the source key cannot
        # register a child there (it is scoped to the source project).
        # `vendor` is the harness here; one that fronts several companies declares the
        # model's (GRPH-3689), the same as a normal spawn.
        declare = {"vendor": model_company(vendor, model) or vendor, "model": model,
                   "tier": "cheap"}
        if task.kind == "review":
            # A review-only seat: the child gets the review instruction (claim_review, then
            # sign_off or bounce), never the build one (GRPH-1874 bounce).
            seat = Seat(code, args.server, scratch.api_key, role="reviewer", declare=declare,
                        review_only=True, review_skip=tuple(review_skip))
        else:
            seat = Seat(code, args.server, scratch.api_key, declare=declare, bound_only=True)
        return sup.start_one(tree, seat, factory, scratch, limits, sup.Partition(), workspace=workspace,
                             wave_name=wave, slot="".join(
                                 c if c.isalnum() else "-" for c in task.id))

    def reap(tree):
        wt_mod.reap_held(tree, vendor)

    def stop(child):
        stop_child(child, Reason.WALL_CLOCK)

    def read_verdict(task, scratch, item_id):
        """The reviewer's verdict on the task's own scratch item (`review.verdict_of`).

        Read on a client that may call `get_item_details` and nothing else. The scratch
        roster client carries the supervisor's allowlist, which reads no item.
        """
        reader = Graphban(args.server, scratch.api_key, project_id=getattr(scratch, "project_id", ""),
                          allowed=BENCH_VERDICT_READS)
        try:
            return review_mod.verdict_of(reader.call("get_item_details", id=item_id))
        finally:
            reader.close()

    def read_handover(task, scratch, item_id):
        """What the build child's handover note says (G1, G3); reads one item, nothing else."""
        reader = Graphban(args.server, scratch.api_key, project_id=getattr(scratch, "project_id", ""),
                          allowed=BENCH_VERDICT_READS)
        try:
            return trust_mod.from_item(reader.call("get_item_details", id=item_id))
        finally:
            reader.close()

    posted = run_mod.run_plan(
        plan, repo=repo, client=client, read_verdict=read_verdict, read_handover=read_handover,
        open_scratch=lambda run: Graphban(args.server, run_mod.scratch_credential(run),
                                          project_id=run["project_id"]),
        start=start, cut=cut, limits=limits, stop=stop, reap=reap, wave=wave, repo_for=repo_for,
        binary_version=getattr(factory, "binary_version", "") or "", repeats=repeats)
    return run_mod.finish_bench(posted.get("results", []), adapter=args.adapter)


def _bench_compare(args: argparse.Namespace) -> int:
    from .bench import compare as compare_mod

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet bench compare: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    client = Graphban(args.server, api_key, project_id=args.project)
    try:
        results = client.list_bench_results(args.project)
        a = compare_mod.find_run(results, args.runs[0])
        b = compare_mod.find_run(results, args.runs[1])
        compare_mod.refuse_incomplete(results, a, b)
        lines = compare_mod.compare(a, b)
    except (ObservationRefused, compare_mod.CompareRefused) as exc:
        print(f"gbfleet bench compare: {exc}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def _bench(args: argparse.Namespace) -> int:
    from .bench import suite as suite_mod
    from .bench import validate as validate_mod

    if args.act == "run":
        return _bench_run(args)
    if args.act == "harvest":
        return _bench_harvest(args)
    if args.act == "adopt":
        return _bench_adopt(args)
    if args.act == "compare":
        return _bench_compare(args)
    if args.act == "list":
        try:
            tpl = suite_mod.load(suite_mod.template_manifest())
        except suite_mod.SuiteError as exc:
            print(f"gbfleet bench list: {exc}", file=sys.stderr)
            return 1
        print(f"template: {tpl.id} v{tpl.version} ({len(tpl.tasks)} tasks)")
        return 0
    if args.act != "validate":
        print("gbfleet bench: say what to do. Try `gbfleet bench validate MANIFEST`.", file=sys.stderr)
        return 2
    try:
        loaded = suite_mod.load(args.manifest)
    except suite_mod.SuiteError as exc:
        print(f"gbfleet bench validate: {exc}", file=sys.stderr)
        return 1
    problems = suite_mod.leaf_floor_problems(loaded) if loaded.id == suite_mod.TEMPLATE_ID else []
    for line in problems:
        print(f"gbfleet bench validate: {line}", file=sys.stderr)
    if args.repo is None and loaded.id == suite_mod.TEMPLATE_ID:
        from .bench.template import fixture

        with tempfile.TemporaryDirectory(prefix="gbfleet-template-") as tmp:
            try:
                verdicts = validate_mod.validate(loaded, fixture.build(Path(tmp) / "repo"))
            except (OSError, RuntimeError) as exc:
                print(f"gbfleet bench validate: cannot build the template fixture: {exc}",
                      file=sys.stderr)
                return 1
    else:
        verdicts = validate_mod.validate(loaded, Path(args.repo or "."))
    for v in verdicts:
        print(v.line())
    return 0 if all(v.ok for v in verdicts) and not problems else 1


def _grid_baseline(b: dict | None) -> str:
    if not b:
        return "no baseline"
    rate = "-" if b.get("rate") is None else f"{round(b['rate'] * 100)}%"
    grey = " (below floor)" if b.get("below_floor") else ""
    excl = f" excluded={b['excluded']}" if b.get("excluded") else ""
    from .bench.compare import suite_label

    return f"{rate} n={b['n']}{excl} {suite_label(b['suite_id'], b['suite_version'])}{grey}"


def _harness(args: argparse.Namespace) -> int:
    if args.act != "grid":
        print("gbfleet harness: say what to do. Try `gbfleet harness grid`.", file=sys.stderr)
        return 2
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet harness grid: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    try:
        data = Graphban(args.server, api_key, project_id=args.project).get_grid(args.project)
    except ObservationRefused as exc:
        print(f"gbfleet harness grid: {exc}", file=sys.stderr)
        return 1
    print("cell\tn\tlayer\trate\tbaseline")
    for cell in data.get("cells") or []:
        for c in (cell.get("leaves") or [cell]):
            k = c["key"]
            samples = c.get("samples") or {}
            if c.get("layer") == "baseline":
                label = (f"{k['vendor']}:{k['model']}@{k.get('binary_version') or '?'} "
                         f"{k['capability']} band {k.get('size_band') or '?'}")
                print(f"{label}\t0\tbaseline\t-\t{_grid_baseline(c.get('baseline'))}")
                continue
            nat = samples.get("natural") or {"finished": c["finished"], "rate": c.get("rate")}
            prb = samples.get("probe")
            for layer, side in (("natural", nat), ("probe", prb)):
                if side is None or (layer == "probe" and not side.get("finished")):
                    continue
                n = side.get("finished", side.get("n", 0))
                rate = "-" if side.get("rate") is None else f"{round(side['rate'] * 100)}%"
                floor = " (below floor)" if n < data.get("floor", 5) else ""
                base = _grid_baseline(c.get("baseline")) if layer == "natural" else ""
                label = (f"{k['vendor']}:{k['model']}@{k.get('binary_version') or '?'} "
                         f"{k['capability']} band {k.get('size_band') or '?'}")
                print(f"{label}\t{n}{floor}\t{layer}\t{rate}\t{base}")
    return 0


def _summary(value, indent: int = 0) -> list[str]:
    pad = "  " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(_summary(v, indent + 1))
            else:
                lines.append(f"{pad}{k}: {json.dumps(v) if isinstance(v, (dict, list)) else v}")
        return lines
    if isinstance(value, list):
        lines = []
        for v in value:
            if isinstance(v, (dict, list)):
                lines.append(f"{pad}-")
                lines.extend(_summary(v, indent + 1))
            else:
                lines.append(f"{pad}- {v}")
        return lines
    return [f"{pad}{value}"]


def _scripting(args: argparse.Namespace) -> int:
    name = args.command
    if name == "decompose" and not args.preview:
        print("gbfleet decompose: refused. Scripting only previews: pass --preview. Nothing was "
              "filed, and no form of this command files.", file=sys.stderr)
        return 2
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet {name}: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
        return 2
    client = Graphban(args.server, api_key, allowed=SCRIPTING_READS, project_id=args.project)
    try:
        if name == "prd-coverage":
            result = client.prd_coverage(args.prd_id)
        elif name == "fleet-status":
            result = client.fleet_status(view="lean")
        else:
            result = client.decompose_preview(args.prd_id)
    except ToolFailed as exc:
        # `ToolFailed`'s text is `tool: code: message (hint)`; a script greps it.
        print(f"gbfleet {name}: failed: {exc}", file=sys.stderr)
        return 1
    except (NotPermitted, ServerUnreachable, ProtocolError) as exc:
        print(f"gbfleet {name}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("\n".join(_summary(result)))
    return 0


def _qwen_ledger(args: argparse.Namespace) -> int:
    """Back-fill unreported qwen-code attempts from the usage ledger (GRPH-2715)."""
    from datetime import datetime, timedelta, timezone

    from .adapters.qwen_code import backfill_qwen_attempts, load_attempt_lines

    days = int(args.days)
    if days < 1:
        print("gbfleet qwen-ledger: --days must be at least 1", file=sys.stderr)
        return 2
    runtime = Path(args.home) if args.home else None
    if args.attempts:
        try:
            attempts = load_attempt_lines(Path(args.attempts))
        except (OSError, ValueError) as exc:
            print(f"gbfleet qwen-ledger: {exc}", file=sys.stderr)
            return 2
    else:
        api_key = os.environ.get(API_KEY_ENV)
        if not api_key:
            print(f"gbfleet qwen-ledger: set ${API_KEY_ENV} to an agent key", file=sys.stderr)
            return 2
        if not args.server:
            print("gbfleet qwen-ledger: --server is required to read attempts", file=sys.stderr)
            return 2
        since = datetime.now(timezone.utc) - timedelta(days=days)
        try:
            attempts = Graphban(
                args.server, api_key, project_id=args.project or "",
            ).get_unreported_qwen_attempts(since)
        except ObservationRefused as exc:
            print(f"gbfleet qwen-ledger: {exc}", file=sys.stderr)
            return 2
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key or not args.server:
        def post(**_payload):
            return None
    else:
        post = Graphban(args.server, api_key, project_id=args.project or "").post_attempt
    return backfill_qwen_attempts(attempts, runtime=runtime, post=post, days=days)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    raw = list(argv) if argv is not None else sys.argv[1:]
    args._argv = raw[1:] if raw[:1] == [args.command] else raw

    if not args.command:
        parser.print_usage(sys.stderr)
        print("gbfleet: no command given. Try `gbfleet up --help`.", file=sys.stderr)
        return 2

    if args.command in ("until", "up"):
        # `up` and a plain drain too: the ones a watcher starts write to the watcher's log.
        _log_by_line()

    if args.command == "mcp":
        return _serve_stdio(args)

    if args.command == "review-test":
        from gbfleet import review_test
        return review_test.main(list(args.argv), timeout=args.timeout)

    if args.command == "doctor":
        # Not `report`: that name is the module-level wave printer, and binding it here made
        # it a local of ALL of main(), so `up`'s `report(wave)` below raised UnboundLocalError
        # after the wave had run, reaped and pushed. The report was the only thing lost,
        # which is the quietest way a supervisor can fail.
        findings = doctor.run(
            repo=Path(args.repo),
            workspace=Path(args.workspace) if args.workspace else None,
            adapter=args.adapter,
            server=args.server,
            api_key=os.environ.get(API_KEY_ENV),
            seats_file=args.seats_file,
            project=args.project,
            matrix_path=args.matrix or None,
            surface=True,
            model=args.model,
        )
        # FAIL only. An UNKNOWN is loud in the report and does not stop a run — refusing
        # on a check that could not be made would ground the fleet on a slow network.
        return 0 if findings.ok else 1

    if args.command == "surface":
        return _surface(args)

    if args.command == "gc":
        return _gc()

    if args.command == "check-touchpoints":
        return _check_touchpoints(args)
    if args.command == "prereview":
        return _prereview(args)

    if args.command == "piece":
        return _piece(args)

    if args.command == "qwen-ledger":
        return _qwen_ledger(args)

    if args.command == "recover":
        return _recover(args)

    if args.command == "entitlement":
        return _entitlement(args)

    if args.command == "bench":
        return _bench(args)

    if args.command == "arbiter":
        if getattr(args, "act", None) != "setup":
            print("gbfleet arbiter: try `gbfleet arbiter setup --help`.", file=sys.stderr)
            return 2
        from . import arbiter_setup
        from .client import gban_url

        server = (args.server or "").strip() or gban_url()
        return arbiter_setup.setup(server, arbiter_setup.read_key())

    if args.command == "harnesses":
        from .harnesses import render
        print(render(as_json=args.json))
        return 0

    if args.command == "harness":
        return _harness(args)

    if args.command in ("prd-coverage", "fleet-status", "decompose"):
        return _scripting(args)

    if args.command == "teardown":
        return _teardown(args)

    if args.command == "service":
        return _service(args)

    if args.command == "drain":
        return _drain(args)

    if args.command == "until":
        return _until(args)

    template = [a for a in (args.argv or []) if a != "--"]
    try:
        # An explicit trailing command wins and `--adapter` is then just a label — the
        # escape hatch for a vendor with no adapter yet, and still explicit about which
        # binary runs. Otherwise the named adapter is resolved and version-checked.
        factory = (
            make_launch_factory(args.adapter, template)
            if template
            else make_adapter_factory(args.adapter, args.binary, args.model)
        )
    except AdapterError as exc:
        print(f"gbfleet up: {exc}", file=sys.stderr)
        return 2

    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        print(f"gbfleet up: ${API_KEY_ENV} is not set", file=sys.stderr)
        return 2

    try:
        shared = _shared_servers(args)
        # GRPH-3117: a named model is declared, as `until` and `spawn` declare theirs.
        # A literal command names no model, so the declaration stays empty. That is still
        # a launch: the supervisor posts an empty body and the client records this machine
        # (GRPH-3348). Inventing a model here would replace one already stored.
        declare = (matrix_mod.declaration(args.adapter, args.model)
                   if args.model and not template else None)
        seats = [replace(s, shared=shared, declare=declare) for s in
                 read_seats(args.seats_file, args.server, api_key)]
    except ValueError as exc:
        print(f"gbfleet up: {exc}", file=sys.stderr)
        return 2
    if not seats:
        print(f"gbfleet up: no seats in {args.seats_file}", file=sys.stderr)
        return 2

    repo = Path(args.repo)
    # Built before the base is resolved, because step 2 of the three rules asks the ledger
    # for the project's measured `gitops.base_branch` (GRPH-1012). Until now `up` resolved
    # only `--base` and otherwise passed nothing, so `_tree_for` fell back to `HEAD` and a
    # supervisor standing on a feature branch built every child on it.
    if args.merge:
        # The ONE widening, under the one flag that asks for it (GRPH-846).
        client = Graphban(base_url=args.server, api_key=api_key,
                          allowed=SPAWN_READS | MERGE_TOOLS, project_id=args.project)
    else:
        client = Graphban(base_url=args.server, api_key=api_key, allowed=SPAWN_READS, project_id=args.project)
    # GRPH-2522: never against a box older than the CalVer this gbfleet was released with.
    box = server_compat.check(client)
    if box.refused:
        print(f"gbfleet up: {box.detail}", file=sys.stderr)
        client.close()
        return 2
    if box.outcome == server_compat.UNKNOWN:
        print(f"gbfleet up: {box.detail}", file=sys.stderr)
    try:
        try:
            chosen = resolve_wave_base(repo, client, base_branch=args.base or "")
        except BaseBranchNotFound as exc:
            print(f"gbfleet up: {exc}", file=sys.stderr)
            return 2

        merger = None
        if args.merge:
            # `chosen.ref` IS the resolved ref — the remote's default when neither `--base`
            # nor a measured gitops base named one — so the Merger measures against the same
            # commit the children are cut from instead of working out a second answer.
            merger = Merger(repo, client, enabled=True, remote=remote_for(repo),
                            base=chosen.ref)
        wave = up(
            repo,
            seats,
            factory,
            client,
            merger=merger,
            wave_name=args.wave,
            limits=Limits(
                max_workers=args.max_workers,
                max_children=args.max_children,
                child_wall_clock=args.child_wall_clock,
                quiet_after=args.quiet_after,
                registration_window=args.registration_window,
            ),
            workspace=Path(args.workspace) if args.workspace else None,
            debug=args.debug,
            wave_base=chosen,
            host=saved_host_id(),
        )
    except RepoLocked as exc:
        print(f"gbfleet up: {exc}", file=sys.stderr)
        return 3
    except NotARepository as exc:
        print(f"gbfleet up: {exc}", file=sys.stderr)
        return 2
    finally:
        client.close()

    report(wave)
    return 0 if wave.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
