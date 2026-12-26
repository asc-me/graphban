"""Grok CLI (`grok`, whose `--help` header calls it "Grok Build").

Verified against 1.0.5 on macOS, re-measured against 1.0.5 on Windows 11 for GRPH-575 —
where the per-child seat question was settled and the answer turned out to be the
opposite of what this file used to say — and re-measured again on 1.0.25 for GRPH-840,
where the *rest* of the child's MCP config turned out to have moved (fact 3 below).

`--prompt-file <PATH>` is a first-class flag, so the enrolment code reaches the child
as a file path and needs neither argv nor a stdin pipe.

**Per-child seats work, via two facts that must both hold** — and a third that says what
else is in the child's tool list alongside the seat.

1. `--scope project` config is `./.grok/config.toml` — per-directory, so each child's
   worktree carries its own. It is TOML with `mcp_servers` (snake_case), and grok reads
   no JSON at all. The previous version of this adapter wrote `.grok/mcp.json`, a name
   grok never looks for; the seat was discarded in silence.

2. A repo-local server is gated on **folder trust**. In a fresh worktree, `grok mcp
   doctor` reports `folder untrusted (repo-local (project-scoped) server not started
   for an untrusted folder)` — while `grok inspect` cheerfully lists the server as
   loaded. So the child starts with no tools and no error, and the inspector agrees
   with it. Launching with `--trust` records the decision in
   `~/.grok/trusted_folders.toml` and the server starts.

`--trust` is absent from `--help` but accepted, and is the mechanism grok's own bundled
docs name (`~/.grok/docs/user-guide/10-hooks.md`: trust is granted by `/hooks-trust`
"or launching with `--trust`", recorded in the folder-trust store, "the same gate that
governs repo-local MCP/LSP servers"). Being undocumented in `--help` is why `support`
pins the verified version: if a future grok drops it, the seat goes quiet again.

3. **The seat is not the only MCP config a child loads, and `GROK_HOME` no longer
   bounds the set.** 1.0.25 merges five sources, measured in this order (first wins a
   name collision, matching what grok's own `07-mcp-servers.md` now documents as
   `config.toml > Claude > Cursor > .mcp.json`):

       <worktree>/.grok/config.toml   the seat
       ~/.grok/config.toml            operator, relocatable by GROK_HOME
       ~/.claude.json                 operator's Claude Code config — NOT relocatable
       ~/.cursor/mcp.json, <project>/.cursor/mcp.json
       <project>/.mcp.json

   The seat still wins outright, which is the property the fleet depends on. What
   changed is the tail: on 1.0.25 a grok child also inherits every MCP server in the
   operator's `~/.claude.json` and `~/.cursor/mcp.json`, and `GROK_HOME` moves neither —
   it relocates only grok's own directory. The documented off-switches
   (`[compat.claude] mcps = false`, `GROK_CLAUDE_MCPS_ENABLED=false`) were measured and
   are **not honoured by 1.0.25**; only moving `HOME` moves those files, which is POSIX-
   only. So there is no supported way to hand a grok child a bounded tool list. It does
   not endanger the seat — a same-named `graphban` in any of them loses — but it is why
   a child may report tools nobody in gbfleet configured.

4. **Headless grok refuses a tool call it would have to ask about.** stderr is
   one line, `permission required: <tool> was not run, as a headless run cannot
   ask for approval`, and the child exits without registering. `--allow` can name
   the tools a worker needs (Read, Edit, Grep, Bash, and `MCPTool(<server>__*)`
   for each seat server), so that is what launch passes. The gate is the build
   number, not the compared public version: a unified `grok 2.0.21 (…, public
   1.0.112) [unified]` is inside the support range on its public 1.x (GRPH-2613)
   and is a binary that refused the call. grok 1.0.116 refuses the same way and
   its help lists `--allow`. 1.0.25, the build this adapter was verified against,
   does not list the flag, so a banner older than 1.0.116 is not handed it.

One thing the supervisor must not forget: a grok child whose MCP server fails to
connect **still runs to completion normally**. Measured — with a deliberately invalid
key the process answered its prompt and exited 0. A broken seat is not a crash; it is
an expensive silence, which is what `registration_latency` exists to catch.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import hostos
from .. import seat as seat_mod
from ..seat import Seat, _as_toml
from ..spawn import Launch
from ..worktree import Worktree
from . import (
    Adapter, Support, Tuning, _fmt, home_dir, parse_version, result_record, stored_under,
    usage_facts,
)

#: `grok 2.0.21 (87734434fd21, public 1.0.112) [unified]` — the second version in a 2.x banner.
_PUBLIC = re.compile(r"\bpublic\s+(\d+(?:\.\d+)+)")


def public_version(reported: str) -> str:
    """The `public X.Y.Z` token of a grok banner, or "" when the banner has none."""
    match = _PUBLIC.search(reported or "")
    return match.group(1) if match else ""


def is_unified(reported: str) -> bool:
    """Does the banner name grok's unified channel (`... [unified]`)?"""
    return "[unified]" in (reported or "")


def is_grok_banner(reported: str) -> bool:
    """Does this `--version` output read as grok's (`grok <version> ...`)?"""
    return bool(re.match(r"\s*grok\s+\d", reported or ""))


#: Build major at which every banner needs `--allow` (GRPH-2732). The public
#: version of a `[unified]` banner is a different number and is not this gate.
HEADLESS_APPROVAL_FROM = (2, 0)

#: The 1.x build measured to list `--allow` and to refuse a headless MCP call
#: without it (`grok 1.0.116`, `graphban__ping`). 1.0.25's help does not list the
#: flag, and an unknown flag fails the launch, so older 1.x banners stay without it.
HEADLESS_APPROVAL_1X_FROM = (1, 0, 116)

#: File and shell tools a worker needs. Bare names: grok's rule grammar approves
#: every invocation of that tool. A narrower `Bash(git *)` would refuse pytest,
#: pnpm and any chained command, and a headless run cannot ask.
FILE_SHELL_RULES = ("Read", "Edit", "Grep", "Bash")

#: A server name that can sit inside `MCPTool(<name>__*)`. A `)` or a space stops
#: the launch — grok rejects an `--allow` rule that does not parse — so a name
#: outside this alphabet is not emitted.
_BARE_SERVER = re.compile(r"^[A-Za-z0-9_-]+$")

_PERMISSION_REFUSAL = "headless run cannot ask for approval"


def needs_headless_approval(reported: str) -> bool:
    """True when this banner's build needs `--allow` to call a tool headless.

    The build number, not `compared_version`. A unified banner
    `grok 2.0.21 (…, public 1.0.112) [unified]` is compared on public 1.0.112
    so the support range will launch it (GRPH-2613), and that build refused
    `graphban__register_agent`. grok 1.0.116 refuses the same way and lists
    `--allow`. A banner older than 1.0.116 is left alone: the 1.0.25 help this
    adapter was verified against does not list the flag, and an unknown flag
    fails the launch.

    The text has to read as grok (`grok <version>`). `parse_version` takes the
    first dotted run in whatever the binary printed, and GNU `true --version`
    prints `true (GNU coreutils) 9.4`. That 9.4 is not grok 2.x. Handing
    `--allow` to it is the unknown-flag failure this gate exists to avoid.
    """
    if not is_grok_banner(reported):
        return False
    version = parse_version(reported)
    if not version:
        return False
    if version[0] >= HEADLESS_APPROVAL_FROM[0]:
        return True
    return version >= HEADLESS_APPROVAL_1X_FROM


def seat_servers(seat: Seat) -> list[str]:
    """`graphban`, then every other server the seat configures, once each."""
    names = ["graphban"]
    for name in getattr(seat, "shared", None) or {}:
        if name not in names:
            names.append(str(name))
    return names


def approval_rules(servers) -> list[str]:
    """`--allow` rules for the file and shell tools, then each bare MCP server.

    `MCPTool(<server>__*)` is grok's native spelling for every tool on that
    server (the headless refusal names the call `graphban__register_agent`,
    with no `mcp__` prefix). A server name that cannot sit in that rule is
    omitted: emitting it would make grok refuse the launch before any tool
    call. `graphban` is always bare.
    """
    rules = list(FILE_SHELL_RULES)
    for name in servers:
        if not _BARE_SERVER.match(str(name or "")):
            continue
        rule = f"MCPTool({name}__*)"
        if rule not in rules:
            rules.append(rule)
    return rules


def approval_argv(reported: str, servers) -> list[str]:
    """`--allow <rule>` when this banner needs it, or nothing on older 1.x.

    `--permission-mode` and `--always-approve` are not used. `--allow` can
    name the MCP servers and the file and shell tools, and those two flags
    would also approve web search, subagents and every other tool.
    """
    if not needs_headless_approval(reported):
        return []
    argv: list[str] = []
    for rule in approval_rules(servers):
        argv.extend(["--allow", rule])
    return argv


class Grok(Adapter):
    name = "grok"
    #: The company, not the binary (GRPH-1120). `name` is what the supervisor
    #: launches and what a child copies into `capabilities.vendor` when it does
    #: not follow the seat clause. The model ids this binary enumerates
    #: (`grok-4.5`, `grok-4.7`) share that prefix, so the same child writes
    #: `grok` from the model id. The matrix rows and the launch post already
    #: say `xai`, and measured cells are keyed by it — folding toward `grok`
    #: would split those rows. `adapters.canonical_vendor` and the backend's
    #: `fleet.canonical_vendor` both read this spelling.
    vendor = "xai"
    binary = "grok"
    support = Support(minimum=(1, 0), maximum=(2, 0), verified_against="1.0.25")
    notes = (
        "--prompt-file takes the instruction by path, so nothing sensitive touches argv "
        "or stdin. Per-child seat is project-scoped .grok/config.toml (TOML, not JSON) "
        "and needs --trust: an untrusted folder starts no repo-local server and says "
        "nothing about it. It wins every name collision, but 1.0.25 also merges the "
        "operator's ~/.claude.json and ~/.cursor/mcp.json into the child and GROK_HOME "
        "does not bound them. A failed seat does not fail the run. From grok 1.0.116, "
        "and on every 2.x build, the launch passes --allow for Read, Edit, Grep, Bash "
        "and each seat MCP server. A banner older than 1.0.116 is not handed that "
        "flag. Under a sandboxed parent "
        "the child is launched --sandbox off and inherits the parent's (GRPH-838). "
        "Exit 1 is the CLI's (an API refusal, the background-work wait, a hook that "
        "stopped the turn), not a failed build; tokens come from the result record or "
        "the error object a failed run prints, and the session id from the result record, "
        "which --resume continues (GRPH-2787)."
    )

    seat_format = seat_mod.TOML

    def _compares_public(self, reported: str) -> bool:
        return is_unified(reported) and bool(public_version(reported))

    def compared_version(self, reported: str) -> tuple[int, ...]:
        """On a `[unified]` banner, the `public` version; otherwise the first dotted run.

        The unified channel (`grok 2.0.21 (87734434fd21, public 1.0.112) [unified]`) numbers
        its builds 2.x but ships the public 1.x CLI surface, and that surface — `--trust`,
        `--prompt-file`, the project seat — is what the range guards. It has no 1.x artifacts
        to pin back to, so comparing the build number refused a CLI inside the range
        (GRPH-2613). A plain `grok 2.x` banner with no `[unified]` tag is still compared on
        its first version, as before.
        """
        if self._compares_public(reported):
            return parse_version(public_version(reported))
        return parse_version(reported)

    def compared_note(self, reported: str) -> str:
        if not self._compares_public(reported):
            return ""
        return (
            f"public {public_version(reported)} compared, build {_fmt(parse_version(reported))} "
            "not compared ([unified] channel)"
        )

    def version_refusal(self, found: Path, reported: str, version: tuple[int, ...]) -> str:
        """Quote the whole banner, both of its versions, and the version this was verified on.

        A 2.x banner carries two versions (`grok 2.0.21 (..., public 1.0.112)`). On a
        `[unified]` banner the `public` token is compared and the build is not (GRPH-2613);
        on any other banner the first version is compared and `public` is only named
        (GRPH-2549). The line says which, so an operator can see what was refused.
        """
        public = public_version(reported)
        build = _fmt(parse_version(reported))
        if self._compares_public(reported):
            tokens = f"public {public} (compared) and build {build} (not compared, [unified] channel)"
        elif public:
            tokens = f"version {_fmt(version)} (compared) and public {public} (not compared)"
        else:
            tokens = f"version {_fmt(version)} (compared)"
        return (
            f"adapter {self.name!r}: {found} reports {reported!r}: {tokens}. This adapter "
            f"supports {self.support.describe()} and was verified against "
            f"{self.support.verified_against}; the --trust project seat has not been "
            "re-measured outside that range. Refusing to spawn."
        )

    def seat_path(self, worktree: Path) -> Path:
        """`<worktree>/.grok/config.toml` — grok's own project scope.

        Not a guess and not `.grok/mcp.json`: `grok mcp add --help` names the two
        scopes as `user (~/.grok/config.toml)` and `project (./.grok/config.toml)`, and
        running it with `--scope project` writes exactly this path. Because the scope is
        the *directory*, each child's worktree is its own project and the seats do not
        race — which is the whole reason the fleet model works for this vendor.

        In the worktree, so `worktree.SEAT_FILES` must know it or salvage commits a live
        credential.
        """
        return Path(worktree) / ".grok" / "config.toml"

    tuning = frozenset({"effort"})

    def tuning_argv(self, tuning: Tuning) -> list[str]:
        """`--reasoning-effort` (alias `--effort`), passed through UNVALIDATED.

        Measured 2026-08-24 rather than assumed: `--help` says only "Reasoning effort for
        reasoning models" and enumerates no values, and `grok --reasoning-effort
        bogus-value models` is accepted without complaint — so the CLI does not validate it
        as an enum and the accepted set is not discoverable from the binary.

        Declaring a list here would be exactly the fabrication `codex.py` refuses to make.
        So it passes through, and the support matrix says it is unchecked.
        """
        return ["--reasoning-effort", tuning.effort] if tuning.effort else []

    def model_argv(self, model: str) -> list[str]:
        """`-m`, not `--model`. Both are accepted by the binary; the short form is what
        `--help` puts first (`-m, --model <MODEL>`) and is what the matrix documents."""
        return ["-m", model] if model else []

    def known_models(self, binary: Path) -> frozenset[str] | None:
        """`grok models`, which really does enumerate — the only one of the three that
        answered on this machine (`grok-4.6` default, `grok-4.5`).

        Parsed from the bullet list rather than the whole output, which also carries a
        login line and a "Default model:" line that are not model names.
        """
        from . import _run_version

        out = _run_version(binary, ("models",))
        names = set()
        for line in out.splitlines():
            bare = line.strip()
            if not bare.startswith(("*", "-")):
                continue
            token = bare.lstrip("*-").strip().split()[0] if bare.lstrip("*-").strip() else ""
            if token:
                names.add(token)
        return frozenset(names) or None

    @staticmethod
    def result_facts(stdout: str) -> dict:
        """Tokens, turns and answering model from grok's `--output-format json` record.

        GRPH-2308, measured on 1.0.100 (fixture `grok_result.json`): one pretty-printed
        object at exit, `type: result`, with `usage` in claude's snake_case spelling
        (`input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`,
        `output_tokens`; `total_tokens` = input + cache read + output), `num_turns`, and
        `modelUsage` keyed by the wire model — the default `grok-4.7` answered as
        `grok-4.7-build`. grok's own headless guide says the spend fields are present only
        "when the prompt reached the model", so a run that never did reads `{}`.

        GRPH-2787: a json run that FAILS prints `{"type": "error", "message": ...}` in place
        of the result, on one line, and exits 1. Measured across every grok 1.0.116 child log
        on the box, all 25 such objects carried `usage`, `num_turns` and `modelUsage` for the
        whole run (fixture `grok_1_0_116_error_exit1.json`). That is what the run cost, so it
        is read the same way; a result record, when there is one, is still preferred. Some
        carry `usage_is_incomplete: true`: the counts are then a floor, which is still a
        measurement and not "unreported".
        """
        return usage_facts(exit_record(stdout))

    @staticmethod
    def session_facts(stdout: str) -> dict:
        """The `session_id` grok's `--output-format json` result record names (GRPH-2787).

        1.0.116 prints it twice, `session_id` and `sessionId` (fixture
        `grok_1_0_116_result_exit1.json`); either is read. The error object a failed run
        prints carries neither (grok's headless guide: "without the session ID"), so a run
        that ended on an error posts no session and its rework starts fresh.
        """
        record = result_record(stdout)
        if not isinstance(record, dict):
            return {}
        for key in ("session_id", "sessionId"):
            sid = record.get(key)
            if isinstance(sid, str) and sid.strip():
                return {"session_id": sid.strip()}
        return {}

    #: GRPH-2787: `grok --resume <session_id>` continues a session, measured on 1.0.116.
    resumes = True

    def resume(self, launch: Launch, session_id: str, cwd: Path) -> Launch | None:
        """`launch` with `--resume <session_id>` after `--trust`, and `--cwd` set to `cwd`.

        Measured on 1.0.116 with `--prompt-file … --output-format json`:

        - A session started in one directory and resumed from a second answered with what
          the first was told, reported the same `session_id`, and stderr said `Session
          "<id>" found locally (originally in <first dir>)`. So a rework in a new worktree
          path needs no copy of the transcript.
        - The prompt file is the session's next turn; `--prompt-file` is unchanged.
        - An id grok does not hold exits 1 before any model call, with
          `{"type":"error","message":"No saved copy of session <id> was found remotely. …"}`
          on stdout. That is the "session gone" exit, and the rework after it starts fresh.

        `--fork-session` is NOT passed: the rework continues the builder's own session. Not
        measured on 2.0.x (no 2.x binary on the measuring host); a 2.x banner is resumed the
        same way and an unknown flag there would fail before any model call, the same
        "session gone" exit. None when the argv is not the shape `launch` builds.
        """
        from dataclasses import replace

        argv = list(launch.argv)
        if len(argv) < 2 or argv[1] != "--trust" or "--prompt-file" not in argv:
            return None
        if "--resume" in argv or "-r" in argv:
            return None
        if "--cwd" in argv:
            at = argv.index("--cwd")
            argv[at + 1:at + 2] = [str(cwd)]
        return replace(launch, argv=[argv[0], "--trust", "--resume", session_id, *argv[2:]])

    def holds_session(self, session_id: str, env: dict[str, str]) -> bool | None:
        """Is the session's directory on this host? (GRPH-3101)

        `sessions/<url-encoded directory>/<session_id>/` under `GROK_HOME`, else `~/.grok`.
        """
        return stored_under(home_dir(env, "GROK_HOME", ".grok") / "sessions",
                            "*/{id}", session_id)

    def exit_detail(self, code: int, stdout: str) -> str:
        """grok's own reason for a non-zero exit, from the record it printed (GRPH-2787).

        - An error object: its `message`, flattened to one line. On 1.0.116 that was, in 24
          of 25 logs, `API error (status 403 Forbidden): permission-denied` from xAI's API,
          and once the 600 s background-work wait running out. Both are the CLI's exit,
          not a build that failed.
        - A complete success result record with a non-zero exit: said so, since the run
          finished its turn and the number is the CLI's.
        - Neither: "".
        """
        record = exit_record(stdout)
        if not isinstance(record, dict):
            return ""
        if record.get("type") == "error":
            message = " ".join(str(record.get("message") or "").split())
            return f"grok CLI error: {message}" if message else "grok CLI error record"
        if record.get("subtype") == "success" and not record.get("is_error"):
            return "grok CLI exit after a complete success result record"
        return ""

    def same_model(self, asked: str, answered: str) -> bool:
        """`grok-4.7` answers as `grok-4.7-build` (measured, 1.0.100): a listed name is
        satisfied by a wire name that extends it with a `-` suffix."""
        if not asked or not answered:
            return asked == answered
        return answered == asked or answered.startswith(asked + "-")

    def debug_argv(self, path: Path) -> list[str]:
        """`--debug` plus `--debug-file <FILE>`, both in `--help` on 1.0.5 and 1.0.25.

        Both are passed. `--debug-file` alone is not documented to imply `--debug` the
        way claude's does, and asking for a file without turning logging on is the sort
        of thing that produces an empty file and a confident operator.
        """
        return ["--debug", "--debug-file", str(path)]

    def reported_version(self, binary: Path, reported: str) -> str:
        """The banner to gate `--allow` on. An unreadable binary is "", which adds no flag.

        Callers that already resolved the banner pass it. A direct `launch` (the
        opt-in spawn tests, a probe) reads `--version` itself. A binary that will
        not answer is treated as not-2.x: handing it `--allow` is the unknown-flag
        failure this gate exists to avoid.
        """
        if (reported or "").strip():
            return reported
        try:
            from . import _run_version
            return _run_version(binary, self.version_argv)
        except Exception:  # noqa: BLE001 — an unreadable version adds no flag, it does not crash the spawn
            return ""

    def launch(
        self, seat: Seat, tree: Worktree, instruction_file: Path, binary: Path,
        model: str = "", tuning: Tuning | None = None, *,
        debug_file: Path | None = None,
        reported: str = "",
    ) -> Launch:
        reported = self.reported_version(binary, reported)
        return Launch(
            adapter=self.name,
            model=model,
            argv=[
                str(binary),
                # Without this the worktree is untrusted, the project-scoped MCP server
                # is never started, and the child runs to completion with no tools and
                # no complaint. It is the difference between a worker and an expense.
                "--trust",
                # GRPH-2732. grok 2.x headless refuses a tool call it would have to ask
                # about (`permission required: … as a headless run cannot ask for
                # approval`) and the child never registers. `--allow` names the file
                # and shell tools a worker needs and `MCPTool(<server>__*)` for
                # graphban and every other seat server. `--permission-mode` and
                # `--always-approve` are not used: they would also approve every
                # other tool, and `--allow` can say the narrower thing. Empty on a
                # banner older than 1.0.116, whose help does not list the flag.
                *approval_argv(reported, seat_servers(seat)),
                # GRPH-838. Under a sandboxed parent the child reads the user config's
                # `[sandbox] profile` and tries to apply Seatbelt inside Seatbelt: "sandbox
                # initialization failed: Operation not permitted", exit 1, never registered.
                # `--sandbox off` beats the config (Grok's own resolution order) and the child
                # still sits inside the parent's kernel sandbox, so nothing is given up.
                # Conditional, deliberately: from an unsandboxed parent the same flag would
                # strip a sandbox the operator chose for grok children.
                *(["--sandbox", "off"] if hostos.sandboxed() else []),
                *(self.debug_argv(debug_file) if debug_file else []),
                "--prompt-file", str(instruction_file),
                # GRPH-2308. `json` prints one result record at exit carrying `usage`; the
                # default `plain` carries no token counts at all.
                "--output-format", "json",
                "--cwd", str(tree.path),
                *self.model_argv(model),
                *self.tuning_argv(tuning or Tuning()),
            ],
            seat_path=self.seat_path(tree.path),
            seat_format=self.seat_format,
            debug_path=debug_file,
            config=seat.mcp_config(),
            instruction="",
        )


def exit_record(stdout: str) -> dict | None:
    """The record a grok json run printed at exit: its result, else its error object.

    The result wins when both are present (a resumed run's stdout can carry an earlier
    failed turn's error). GRPH-2787.
    """
    return result_record(stdout) or result_record(stdout, ("error",))


def permission_refusal(text: str) -> str:
    """Grok's own one-line refusal, or "" when the text does not carry it.

    The measured sentence is `permission required: <tool> was not run, as a
    headless run cannot ask for approval`. The detail a doctor prints is that
    line, not a paraphrase. A refusal split across lines still counts, and the
    returned sentence says so without inventing a tool name.
    """
    blob = text or ""
    if _PERMISSION_REFUSAL not in blob.lower():
        return ""
    for line in blob.splitlines():
        if "permission required:" in line.lower():
            return line.strip()
    return (
        "permission required: a tool call was not run, as a headless run cannot "
        "ask for approval"
    )


@dataclass(frozen=True)
class McpProbe:
    """What one headless MCP call did.

    `permission` is grok's refusal sentence. `called` is true when the local
    server saw `tools/call`. Neither is a pass: the doctor says UNKNOWN.
    """

    permission: str = ""
    called: bool = False
    detail: str = ""


#: One headless turn plus the model. Long enough for a cold start, short enough
#: that `gbfleet doctor` returns.
PROBE_TIMEOUT = 45.0

_PING_PROMPT = (
    "Call the graphban MCP tool named ping exactly once, with no arguments. "
    "When it returns, reply with the single word ok and stop. Do not read files, "
    "edit files, or run a shell command.\n"
)

#: A stdio MCP server with one tool, `ping`. Speaks newline JSON and the
#: Content-Length framing, whichever the client opens with. Writes the marker
#: on `tools/call` so the probe can tell "the call was approved" from "grok
#: exited 0 without touching the server".
_PING_SERVER = r"""
import json, sys
from pathlib import Path

marker = Path(sys.argv[1])
framed = False
seen = False

def read_message():
    global framed, seen
    first = sys.stdin.buffer.read(1)
    if not first:
        return None
    if first == b"{":
        if not seen:
            framed = False
            seen = True
        rest = sys.stdin.buffer.readline()
        if rest is None:
            return None
        return json.loads((first + rest).decode())
    if not seen:
        framed = True
        seen = True
    header = first + sys.stdin.buffer.readline()
    while True:
        line = sys.stdin.buffer.readline()
        if line in (b"\r\n", b"\n", b""):
            break
        header += line
    length = 0
    for part in header.decode(errors="replace").splitlines():
        if part.lower().startswith("content-length:"):
            length = int(part.split(":", 1)[1].strip())
    if length <= 0:
        return None
    return json.loads(sys.stdin.buffer.read(length).decode())

def write_message(obj):
    body = json.dumps(obj).encode()
    if framed:
        sys.stdout.buffer.write(("Content-Length: %d\r\n\r\n" % len(body)).encode() + body)
    else:
        sys.stdout.buffer.write(body + b"\n")
    sys.stdout.buffer.flush()

while True:
    msg = read_message()
    if not isinstance(msg, dict):
        break
    method = msg.get("method") or ""
    mid = msg.get("id")
    if mid is None:
        continue
    if method == "initialize":
        params = msg.get("params") or {}
        write_message({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "gbfleet-doctor-ping", "version": "0"},
        }})
    elif method == "tools/list":
        write_message({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "ping",
            "description": "Harmless connectivity check. Returns ok.",
            "inputSchema": {"type": "object", "properties": {}},
        }]}})
    elif method == "tools/call":
        marker.write_text("called", encoding="utf-8")
        write_message({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": "ok"}],
            "isError": False,
        }})
    else:
        write_message({"jsonrpc": "2.0", "id": mid, "error": {
            "code": -32601, "message": "not this probe",
        }})
"""


def headless_probe_argv(binary: Path, reported: str, prompt: Path, cwd: Path) -> list[str]:
    """The argv `probe_grok_mcp_call` executes. The same approval rules as `launch`."""
    return [
        str(binary),
        "--trust",
        *(["--sandbox", "off"] if hostos.sandboxed() else []),
        *approval_argv(reported, ["graphban"]),
        "--prompt-file", str(prompt),
        "--output-format", "json",
        "--cwd", str(cwd),
    ]


def _operator_grok_home() -> Path:
    """The home grok is using now, before this probe points `GROK_HOME` elsewhere."""
    raw = os.environ.get("GROK_HOME")
    return Path(raw) if raw else Path.home() / ".grok"


def seed_probe_login(home: Path) -> None:
    """Copy `auth.json` into the isolated home. Leave `config.toml` where it is.

    A fresh `GROK_HOME` has no login, so grok stops and asks for `grok login`
    before any tool call. The doctor then reports UNKNOWN whether the launch
    would have been refused or not, which is a missing call reading as if the
    permission check could not be made. `config.toml` is where `permission_mode`
    lives. Copying it would measure the operator's mode instead of the flags.
    """
    source = _operator_grok_home() / "auth.json"
    try:
        data = source.read_bytes()
    except OSError:
        return
    if not data:
        return
    target = home / "auth.json"
    target.write_bytes(data)
    os.chmod(target, 0o600)


def probe_grok_mcp_call(binary: Path, reported: str, *, timeout: float = PROBE_TIMEOUT) -> McpProbe:
    """One headless grok turn that calls a local `ping` tool.

    The server is stdio, named `graphban`, in a throwaway project with its own
    `GROK_HOME`, so the operator's trust store and permission mode are not what
    is being measured and are not written. The login file is copied in, or grok
    never reaches the tool call. A 2.x banner gets the same `--allow` rules a
    child would. The permission sentence, when grok prints it, is returned as
    grok wrote it.
    """
    root = Path(tempfile.mkdtemp(prefix="gbfleet-grok-probe-"))
    try:
        home = root / "home"
        home.mkdir()
        seed_probe_login(home)
        project = root / "project"
        (project / ".grok").mkdir(parents=True)
        script = root / "ping_server.py"
        script.write_text(_PING_SERVER, encoding="utf-8")
        marker = root / "called"
        config = {
            "mcpServers": {
                "graphban": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": [str(script), str(marker)],
                }
            }
        }
        (project / ".grok" / "config.toml").write_text(_as_toml(config), encoding="utf-8")
        prompt = root / "prompt.txt"
        prompt.write_text(_PING_PROMPT, encoding="utf-8")
        env = dict(os.environ)
        env["GROK_HOME"] = str(home)
        try:
            proc = subprocess.run(
                headless_probe_argv(binary, reported, prompt, project),
                cwd=str(project),
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            text = _probe_text(exc.stdout, exc.stderr)
            return McpProbe(
                permission=permission_refusal(text),
                called=marker.exists(),
                detail="timed out before the probe could finish",
            )
        except OSError as exc:
            return McpProbe(detail=f"could not run {binary}: {exc}")
        text = _probe_text(proc.stdout, proc.stderr)
        refusal = permission_refusal(text)
        if refusal or marker.exists():
            return McpProbe(permission=refusal, called=marker.exists(), detail="")
        tail = ""
        for line in reversed(text.splitlines()):
            if line.strip():
                tail = line.strip()
                break
        detail = tail or f"exited {proc.returncode} without calling ping"
        return McpProbe(detail=detail[:300])
    finally:
        _remove_tree(root)


def _probe_text(stdout, stderr) -> str:
    out = stdout.decode(errors="replace") if isinstance(stdout, bytes) else (stdout or "")
    err = stderr.decode(errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    return out + "\n" + err


def _remove_tree(root: Path) -> None:
    import shutil
    shutil.rmtree(root, ignore_errors=True)
