"""Claude Code. Verified against 2.1.233 on macOS.

The only one of the three that takes an MCP config path per invocation, which means its
seat file can live OUTSIDE the worktree — a private temp file, never in the project
directory, never anywhere git could see it.
"""

from __future__ import annotations

import os
import re

import tempfile
from pathlib import Path

from ..seat import Seat
from ..spawn import Launch
from ..worktree import Worktree
from . import (
    Adapter, AdapterError, Support, Tuning, home_dir, result_record, stored_under, usage_facts,
)

#: What `claude --effort` accepts (GRPH-2338): `low|medium|high|xhigh|max`.
EFFORTS = ("low", "medium", "high", "xhigh", "max")

#: What goes on argv. Deliberately says nothing and carries nothing: the real
#: instruction, including the enrolment code, arrives on stdin.
#:
#: `cat file | claude -p 'prompt'` is the documented headless shape — stdin is content,
#: argv is the prompt — so this is the prompt and the seat never appears in `ps`.
POINTER = (
    "Follow the instructions on standard input exactly. They tell you how to register, "
    "what to claim, and when to exit."
)



#: Seconds a claude child gets to register (GRPH-1400). Measured on a loaded machine:
#: 67s from process start to `register_agent` — ~15s CLI startup (the operator's global
#: skill listing rides into every child), a 26s first model response, a ToolSearch hop —
#: and the shared 90s default killed the slow tail of healthy children with empty logs
#: and `never_registered`. 240s covers that tail with room; `--registration-window`
#: still overrides it per run.
REGISTRATION_WINDOW = 240.0

#: GRPH-2450 (P125 Warm rework, part 9). The EXACT signature this module treats as "context
#: full": the `--output-format json` exit record's `terminal_reason` is this string.
#:
#: Measured on 2.1.340, twice (fixtures `claude_context_full.json` and
#: `claude_context_full_resume.json`), both exit 1 with the record alone on stdout, nothing
#: on stderr and no model call (`total_cost_usd: 0`):
#:
#: - a first turn larger than the model's window: `"terminal_reason":"prompt_too_long"`,
#:   `"is_error":true`, `"api_error_status":400`, and a `result` that starts
#:   `Prompt is too long · the request is ~1162802 tokens (limit 1000000) ...`;
#: - `--resume` of that same session with a one-line turn: the same `terminal_reason`, the
#:   same `session_id`, and `"result":"Prompt is too long"`.
#:
#: The FIELD is matched, not the words. `result` is also where a child's own last message
#: goes, so a child that quoted "Prompt is too long" in its answer would read as full, and
#: the wording after the first four words already differs between the two runs above.
#:
#: The CLI's list of terminal reasons has two more that read like a context limit
#: (`blocking_limit`, `rapid_refill_breaker`). Neither was observed, so neither is matched:
#: a record with one of those, or with no `terminal_reason` at all (an older CLI), is "no
#: signal". The resume cap then limits the session, and a resume of it that starts no child
#: is "session gone" — a fresh child either way.
CONTEXT_FULL = "prompt_too_long"

#: The program a refused shell command starts with (`refused_tools`): its name and nothing
#: after it. A command that starts with anything else (`VAR=x cmd`, a subshell) is "Bash".
_PROGRAM = re.compile(r"(?:[\w./-]*/)?([\w.-]{1,40})(?=\s|$)")


class ClaudeCode(Adapter):
    name = "claude"
    vendor = "anthropic"
    binary = "claude"
    support = Support(minimum=(2, 0), maximum=(3, 0), verified_against="2.1.233")
    notes = (
        "Takes --mcp-config, so the seat file stays out of the worktree entirely, and "
        "--strict-mcp-config so the child holds THAT server and no other — without it "
        "--mcp-config adds to the operator's own servers rather than replacing them. "
        "Prompt on stdin; --dangerously-skip-permissions is required for a headless "
        "run and is why the worktree boundary matters (PRD-22 D-k)."
    )

    #: Observed verbatim on stdout, exit 1, 67 bytes, nothing on stderr:
    #: `You've hit your session limit · resets 12:20pm (America/New_York)`.
    #: Matched on the phrase rather than the whole line so the reset clause can be quoted back.
    _LIMIT = "session limit"

    def account_limit(self, stdout: str, stderr: str) -> str:
        """The session-limit message, with its reset time, or "" (GRPH-829).

        Searched in stdout FIRST because that is where it was measured, and in stderr too
        because a vendor that moves it there should not silently stop being recognised — the
        absence of a message is what made this look like a crash the first time.
        """
        # GRPH-2308: children run `--output-format json`, so the message now arrives as the
        # record's `result` string rather than a bare line. Quoted from there, so the reset
        # clause reads as the vendor wrote it instead of as one line of JSON.
        record = result_record(stdout)
        said = record.get("result") if record else None
        if isinstance(said, str) and self._LIMIT in said.lower():
            return said.strip()
        for stream in (stdout or "", stderr or ""):
            for line in stream.splitlines():
                text = line.strip()
                if self._LIMIT in text.lower():
                    return text
        return ""

    @staticmethod
    def result_facts(stdout: str) -> dict:
        """Tokens, turns and answering model from claude's `--output-format json` record.

        GRPH-2308. Without this reader `reports_tokens('claude')` was false, so every
        standing watcher refused `--adapter claude` and every claude drain reported its
        spend as `unreported`. Measured on 2.1.339 (fixture `claude_result.json`): one
        line, `type: result`, with `usage` (input, output, cache write, cache read),
        `num_turns`, and `modelUsage` keyed by the model that ran — `--model sonnet`
        answered as `claude-sonnet-5-5`.

        A truncated or empty stdout is `{}`, never zeros.
        """
        return usage_facts(result_record(stdout))

    @staticmethod
    def refused_tools(stdout: str) -> list[str]:
        """The tool calls claude's `--output-format json` record lists as refused (GRPH-3145).

        Measured on 2.1.348 with no user settings: the `type: result` record carries
        `permission_denials`, one `{tool_name, tool_use_id, tool_input}` per refused call,
        and the run still exits 0 with `is_error: false`. A refused shell command is
        `tool_name: "Bash"` with the command in `tool_input.command`; it is named
        `Bash(<program>)`, since "Bash" alone would not say what to grant. Only the program's
        name is kept: the arguments are text the model wrote, and this goes into a log and a
        notice. Each name once, in the order refused. No record, or one without the list,
        is [].
        """
        record = result_record(stdout)
        denials = record.get("permission_denials") if isinstance(record, dict) else None
        names: list[str] = []
        for denial in denials if isinstance(denials, list) else []:
            if not isinstance(denial, dict) or not isinstance(denial.get("tool_name"), str):
                continue
            name = denial["tool_name"]
            asked = denial.get("tool_input")
            command = asked.get("command") if isinstance(asked, dict) else None
            if name == "Bash" and isinstance(command, str):
                program = _PROGRAM.match(command.strip())
                if program:
                    name = f"Bash({program.group(1)})"
            if name and name not in names:
                names.append(name)
        return names

    @staticmethod
    def session_facts(stdout: str) -> dict:
        """The `session_id` claude's `--output-format json` record names (GRPH-2449).

        The same one-line `type: result` record `result_facts` reads (fixture
        `claude_result.json`); `claude --resume <session_id>` continues that session. No
        record, or one without a session id, is {}.
        """
        record = result_record(stdout)
        sid = record.get("session_id") if isinstance(record, dict) else None
        return {"session_id": sid} if isinstance(sid, str) and sid else {}

    #: GRPH-2447 (P125 Warm rework): `claude --resume <session_id>` continues a session.
    resumes = True

    def resume(self, launch: Launch, session_id: str, cwd: Path) -> Launch | None:
        """`launch` with `--resume <session_id>`, placed before the positional prompt.

        Measured on 2.1.340 with `--print --output-format json`:

        - The session is found from ANOTHER directory. A session started in one worktree
          and resumed from a second answered with what the first was told, reported the
          same `session_id`, and appended to the first directory's transcript. So a rework
          in a new worktree path needs no copy of the transcript.
        - The resumed session's tools run in the process's cwd (the new worktree), which is
          where `spawn` starts the child. `cwd` is therefore not put on argv.
        - A session id claude does not hold exits 1 with an empty stdout and
          `No conversation found with session ID: <id>` on stderr, before any model call.

        `--fork-session` is NOT passed: the rework continues the builder's own session and
        its exit record names the same id, which is the one the next resume uses. A launch
        selected onto another `CLAUDE_CONFIG_DIR` does not hold the session; that is the
        "not found" exit above, and the rework after it starts fresh.
        """
        from dataclasses import replace

        argv = list(launch.argv)
        if not argv or argv[-1] != POINTER or "--resume" in argv:
            return None
        return replace(launch, argv=[*argv[:-1], "--resume", session_id, POINTER])

    def holds_session(self, session_id: str, env: dict[str, str]) -> bool | None:
        """Is the transcript `projects/<directory>/<session_id>.jsonl` on this host? (GRPH-3101)

        Under `CLAUDE_CONFIG_DIR`, else `~/.claude`. Any project directory counts: claude
        finds a session from another directory (`resume`).
        """
        return stored_under(home_dir(env, "CLAUDE_CONFIG_DIR", ".claude") / "projects",
                            "*/{id}.jsonl", session_id)

    def context_full(self, stdout: str, stderr: str) -> str:
        """What claude said when its context was full, or "" (GRPH-2450).

        Non-empty only when the exit record's `terminal_reason` is `CONTEXT_FULL`; the
        answer is the record's `result` (its first line), so the log quotes the CLI. No
        record, a record that ended any other way, and the phrase anywhere else on either
        stream are all "". `stderr` is not read: the signature is a field of the stdout
        record, and a line of text that merely says so is not it.
        """
        record = result_record(stdout)
        if not isinstance(record, dict) or record.get("terminal_reason") != CONTEXT_FULL:
            return ""
        said = record.get("result")
        first = said.strip().splitlines()[0] if isinstance(said, str) and said.strip() else ""
        return first or f"terminal_reason: {CONTEXT_FULL}"

    def same_model(self, asked: str, answered: str) -> bool:
        """`--model sonnet` answers as `claude-sonnet-5-5` (measured, 2.1.339).

        So an alias is satisfied by a wire name carrying it as a dash-separated part, and a
        full name by itself with or without a context suffix (`[1m]`). `opus` answered by
        `claude-sonnet-5-5` is still a substitution.
        """
        if not asked or not answered or asked == answered:
            return asked == answered
        bare = answered.split("[", 1)[0]
        # `claude` is the vendor prefix every wire name carries, not an alias of any one
        # model, so it never satisfies `claude-opus-5-5` by itself.
        return asked.split("[", 1)[0] == bare or (
            asked != "claude" and asked in bare.split("-"))

    def seat_path(self, worktree: Path) -> Path:
        # Not under the worktree: nothing forces it here, and a credential that never
        # enters the project directory cannot be committed by salvage, cannot be seen
        # by `git status`, and needs no entry in SEAT_FILES.
        handle = tempfile.NamedTemporaryFile(
            prefix="gbfleet-claude-", suffix=".json", delete=False
        )
        handle.close()
        return Path(handle.name)

    tuning = frozenset({"fallback_model", "effort"})

    def check_tuning(self, tuning: Tuning) -> None:
        """Refuse an effort `claude --effort` will not take, before any process starts (GRPH-2338).

        A level outside `EFFORTS` would start a child that dies before registering, and the
        supervisor would blame the adapter. No fallback to a default effort: a cell that names
        an effort runs at it or does not run.
        """
        if tuning.effort and tuning.effort not in EFFORTS:
            raise AdapterError(
                f"adapter 'claude' --effort {tuning.effort!r} is not one of "
                f"{', '.join(EFFORTS)}")

    def tuning_argv(self, tuning: Tuning) -> list[str]:
        return [*self._fallback_argv(tuning),
                *(["--effort", tuning.effort] if tuning.effort else [])]

    def _fallback_argv(self, tuning: Tuning) -> list[str]:
        """`--fallback-model`, the one knob that matters most for an UNATTENDED child.

        > "Enable automatic fallback to specified model(s) when the default model is
        > overloaded or not available. Accepts a comma-separated list to try each in
        > order. Re-tries the primary at the start..."

        On an interactive session an overloaded model is a wait. On a spawned child it is a
        dead registration window: the process starts, cannot get a model, never registers,
        and `await_registration` kills it — after which the supervisor reports the ADAPTER
        as broken, which is precisely the misattribution this package exists to avoid.

        Fallback converts that failure into a slower child. No other vendor here offers it.

        Unvalidated, for the same reason `--model` is: this CLI has no listing flag, so
        there is nothing to check a name against.
        """
        return ["--fallback-model", tuning.fallback_model] if tuning.fallback_model else []

    # No listing flag exists on this CLI, so a named model is passed through UNCHECKED and
    # the support matrix says so. Inherits `known_models` -> None deliberately rather than
    # returning an empty set, which would refuse every model instead of checking none.

    def debug_argv(self, path: Path) -> list[str]:
        """`--debug-file <path>`, which `--help` says "implicitly enables debug mode".

        So `--debug` is NOT also passed: it takes an optional category filter, and a bare
        `-d` sitting next to a positional would be one more chance for the filter to
        swallow something it should not.
        """
        return ["--debug-file", str(path)]

    def select_entitlement(self, launch: Launch, entitlement) -> Launch:
        from dataclasses import replace
        from ..adapters import EntitlementUnsupported

        unset: tuple[str, ...] = ()
        if entitlement.kind == "subscription":
            env = {"CLAUDE_CONFIG_DIR": entitlement.handle}
            # An inherited key outranks the login in `claude`; leaving it would start the
            # key's account, not the one this record's config directory signed in.
            unset = ("ANTHROPIC_API_KEY",)
        elif entitlement.kind == "api_key":
            # The variable NAMED by the handle is read at launch to hand to the child.
            value = os.environ.get(entitlement.handle)
            if value is None:
                raise EntitlementUnsupported(
                    f"entitlement {entitlement.name!r}: ${entitlement.handle} is not set")
            env = {"ANTHROPIC_API_KEY": value}
        else:
            raise EntitlementUnsupported(
                f"adapter 'claude' has no handle to select for a {entitlement.kind} entitlement")
        return replace(launch, env={**launch.env, **env},
                       env_unset=tuple(sorted({*launch.env_unset, *unset})))

    def launch(
        self, seat: Seat, tree: Worktree, instruction_file: Path, binary: Path,
        model: str = "", tuning: Tuning | None = None, *,
        debug_file: Path | None = None,
    ) -> Launch:
        seat_file = self.seat_path(tree.path)
        return Launch(
            adapter=self.name,
            model=model,
            argv=[
                str(binary),
                "--print",
                # GRPH-2308. The exit record carries `usage` and `modelUsage`; plain text
                # carries neither, and a budget over a vendor that reports nothing never fires.
                "--output-format", "json",
                # Before POINTER, which is positional: a flag after it is prompt text.
                *(self.debug_argv(debug_file) if debug_file else []),
                # --mcp-config ADDS to the servers Claude Code already has; it does not
                # replace them. Without --strict-mcp-config the child inherits every server
                # on the operator's machine — measured on a real wave at ten, including that
                # operator's Gmail, Drive and Calendar. A coding agent spawned to build one
                # ledger item had reach into a person's mail.
                #
                # This is the one place the worktree boundary cannot help. PRD-22 D-k is
                # explicit that a worktree is a blast radius and not a sandbox, and it bounds
                # the FILESYSTEM; an inherited MCP server is a network capability and steps
                # straight over it. `qwen_code` confines its child with
                # --allowed-mcp-server-names and says so in its notes; this adapter had no
                # equivalent and the omission was silent — the child works perfectly, with
                # more reach than anybody granted it.
                "--strict-mcp-config",
                "--mcp-config", str(seat_file),
                # GRPH-1402. `--strict-mcp-config` confines servers, not skills: every child
                # carried the operator's ~156 user-level and plugin skills (35k chars) in its
                # first request. Dropping the `user` settings source keeps the repo's own
                # `.claude/skills/` (project) and drops those; auth is unaffected (OAuth
                # credentials are not a settings source, unlike `--bare`).
                "--setting-sources", "project,local",
                *self.model_argv(model),
                *self.tuning_argv(tuning or Tuning()),
                # Headless means nobody is there to answer a permission prompt. PRD-22's
                # risk table names this and answers it with the worktree boundary plus
                # per-child config — explicitly NOT a sandbox (D-k, §7).
                "--dangerously-skip-permissions",
                POINTER,
            ],
            seat_path=seat_file,
            debug_path=debug_file,
            config=seat.mcp_config(),
            instruction="",
            stdin_file=instruction_file,
            # GRPH-1400. Claude Code defers MCP tools behind ToolSearch by default, so a
            # fresh child spent a whole extra model round trip finding `register_agent`
            # before it could call it. Off, the seat's two servers' tools are in the first
            # request. Measured: the `deferred_tools_delta` attachment disappears.
            env={"ENABLE_TOOL_SEARCH": "false"},
            registration_window=REGISTRATION_WINDOW,
        )
