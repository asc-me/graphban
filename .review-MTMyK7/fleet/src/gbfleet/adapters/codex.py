"""Codex CLI (`codex`). Verified against 0.174.0 on macOS, 2026-12-08, by running it.

This file used to be a placeholder that `resolve` refused by name, because nobody had the
binary and every fact below would have been invented. GRPH-2324 had it. Each fact here was
read off `codex exec --help`, `codex mcp add --help` and `codex mcp get --json`, and the MCP
facts were then checked with a live `codex exec` run against a stub MCP server on
127.0.0.1 that logged the headers it got and the methods it was called with.

    codex --version             ->  codex-cli 0.174.0      (what `resolve` parses)
    codex exec banner           ->  OpenAI Codex v0.174.0  (not what `resolve` runs)

**Headless entry is `codex exec`.** The prompt is a positional argument, or stdin when the
argument is `-` or missing. There is no `--prompt-file`, so the instruction goes on stdin
and argv ends in `-`. Without an approval bypass, `exec` turns down every approval request,
so a headless child would fail on its first command.
`--dangerously-bypass-approvals-and-sandbox` is the flag, with the same reasoning as claude's
`--dangerously-skip-permissions` (PRD-22 D-k: the worktree is the boundary). It also turns
off codex's own sandbox. That matters because a git worktree's `.git` lives outside the
worktree, and a `workspace-write` sandbox would stop the child from committing.

**The seat reaches the child through `-c` overrides, and no file codex reads is written.**
Each of codex's own config files is ruled out for a different reason:

- `~/.codex/config.toml` is the operator's. A child must not write it.
- A per-child `CODEX_HOME` would move `auth.json` too, so the child would start logged out.
- The project's `.codex/config.toml` is ignored until the project is trusted. `--trust`
  writes that trust into the operator's config, and `--help` says it "persists even with
  --ephemeral".

`-c mcp_servers.<name>.url="..."` is parsed as TOML and adds a server for this invocation
only. Every header goes through `env_http_headers = { "<Header>" = "<VAR>" }`, so argv
carries only the variable's NAME and the value sits in the child's environment, which
`Launch.env` sets. Checked live: the stub got `X-API-Key: <value>` on `initialize`,
`notifications/initialized` and `tools/list`, the model listed the stub's tool as
`mcp__graphban__<tool>`, and the SHA-1 of `~/.codex/config.toml` was the same before and
after.

**`--ignore-user-config` plus `--disable apps` give the child a bounded tool list**, which
is the codex version of claude's `--strict-mcp-config` (GRPH-802). Measured:

    default                               -> graphban + the operator's servers + 9 codex_apps groups
    --ignore-user-config                  -> graphban, codex_apps
    --ignore-user-config --disable apps   -> graphban

`codex_apps` is the ChatGPT account's bundled connector server. Its tools include site
deploys and setting environment variables on a hosted site, which is exactly the
running-system reach `seat.BOUNDARY` tells a child to refuse. `--help` says auth still
reads `CODEX_HOME` under `--ignore-user-config`, and that was confirmed: the run answered.
The catch is that the operator's model and provider settings are not read either, so a
child runs codex's default model unless `-m` names one.

**`--ephemeral` is not passed (GRPH-2447).** It kept the child's session out of the
operator's `~/.codex` history, and a session that is not kept cannot be resumed. A bounced
item's rework resumes the builder's own thread (P125 "Warm rework"), so the session is kept:
`session_facts` reads the `thread_id` of the `--json` stream's `thread.started` event and
`resume` builds `codex exec --cd <worktree> resume ... <thread_id> -`. The cost is that a
child's sessions are listed in the operator's `~/.codex/sessions` beside their own.

**A failed MCP server does not fail the run.** Against a stub that answered 500, codex
printed `MCP server unavailable server_name="graphban"` to stderr, answered the prompt
anyway and exited 0, the same as grok. `registration_latency` is what catches it.

**A named model is checked.** `codex debug models` prints the model catalog as JSON
(`{"models": [{"slug": ...}, ...]}`). An unknown `-m` gets through startup and fails the
turn with "model is not supported", exit 1. So a slug the catalog does not list is refused
in `resolve`, before a registration window is spent on it.

**Tokens are read from `turn.completed` (GRPH-2341).** `--json` ends with
`{"type":"turn.completed","usage":{"input_tokens","cached_input_tokens","output_tokens",
"reasoning_output_tokens"}}`. `cached_input_tokens` is a SUBSET of `input_tokens` and
`reasoning_output_tokens` a subset of `output_tokens` (the Responses API counts reasoning
inside output), so `tokens_in` is `input_tokens` and `tokens_out` is `output_tokens`, summed
over every `turn.completed` in the stream. No `turn.completed` is `{}`, never zeros.

**Effort is a config value, not a flag (GRPH-2341).** `codex exec --help` has no effort flag;
`-c model_reasoning_effort="<level>"` is how a run gets one. `approval_policy="never"` is
passed as well, measured: without it an exec run rejects every approval request it gets.

**A cell is checked against the catalog before it spawns (GRPH-2341).** `codex debug models`
lists each model's `supported_reasoning_levels` and `default_reasoning_level`. The API's own
400 (`invalid_enum_value`) names `none, minimal, low, medium, high, xhigh, max`, and the
catalog also lists `ultra` for gpt-6.2-sol, which no run has proved. So an effort runs only
when it is in BOTH lists. A cell that names no effort runs at the catalog default, which is
checked the same way. The catalog is read at drain startup (`matrix.check_cells`) and again
at every spawn (`resolve`), never cached; a read that fails, times out or cannot be parsed
refuses every codex cell that names a model or an effort. There is no fallback guess.

**An account limit** is codex's "You've hit your usage limit..." message (the wording read
out of the 0.174.0 binary), found in a `--json` error event or as a plain line on either
stream, and quoted back with whatever reset or upgrade clause codex put after it.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from ..seat import Seat, UnrenderableSeat, _toml_key, _toml_string
from ..spawn import Launch
from ..worktree import Worktree
from . import (
    Adapter, AdapterError, ModelUnsupported, Support, Tuning, home_dir, stored_under,
)

#: The levels the API's own `invalid_enum_value` error lists (measured 2026-12-08). An effort
#: runs only when it is in this list AND in the model's catalog levels; `ultra` is in the
#: catalog but not here, so it is refused until a run proves it.
API_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: Seconds `codex debug models` gets. A slower read is a failed read: the cell is refused,
#: never spawned on a guess and never retried as if the item were at fault.
CATALOG_TIMEOUT = 20.0

#: Codex's account-limit wording, read out of the 0.174.0 binary: every variant begins
#: "You've hit your usage limit" and goes on to a reset time or an upgrade link.
_LIMIT = "hit your usage limit"

#: GRPH-2450 (P125 Warm rework, part 9). The EXACT signature this module treats as "context
#: full": a `--json` event of type `error` or `turn.failed` whose message starts with this
#: sentence.
#:
#: Measured on 0.174.0 (fixture `codex_context_full.jsonl`) with one turn under codex's own
#: 1,048,576-character input cap and over the model's window. Exit 1, nothing on stderr, and
#: stdout was exactly:
#:
#:     {"type":"thread.started","thread_id":"<uuid>"}
#:     {"type":"turn.started"}
#:     {"type":"error","message":"Codex ran out of room in the model's context window. Start a new thread or clear earlier history before retrying."}
#:     {"type":"turn.failed","error":{"message":"<the same sentence>"}}
#:
#: Only those two event types are read. The same words inside an `item.completed` are a
#: command's output or the model's own message (a child that printed this file, say), not
#: the CLI reporting a failure. A turn OVER the character cap is a different error
#: (`Input exceeds the maximum length of 1048576 characters`, on stderr, no events) and is
#: not matched: it says the turn was too big, not that the thread is full.
CONTEXT_FULL = "Codex ran out of room in the model's context window."

#: The `--json` event types that carry a turn's failure.
_FAILURE_EVENTS = ("error", "turn.failed")


class CatalogUnreadable(AdapterError):
    """`codex debug models` failed, timed out, or printed something that is not a catalog.

    Every codex cell is refused on it: the effort and model a cell names cannot be checked,
    and running one unchecked is exactly what the catalog check exists to prevent.
    """


class EffortUnsupported(AdapterError):
    """An effort (named, or the catalog default) not in both the catalog and the API list."""


def read_catalog(binary: Path, timeout: float = CATALOG_TIMEOUT) -> dict[str, dict]:
    """`{slug: model}` from `codex debug models`, or `CatalogUnreadable` naming why."""
    try:
        proc = subprocess.run([str(binary), "debug", "models"], capture_output=True,
                              text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CatalogUnreadable(
            f"adapter 'codex': `{binary} debug models` timed out after {timeout:g}s; "
            "every codex cell is refused until the catalog can be read") from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise CatalogUnreadable(
            f"adapter 'codex': `{binary} debug models` could not run: {exc}") from None
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        raise CatalogUnreadable(
            f"adapter 'codex': `{binary} debug models` exited {proc.returncode}: {tail[0][:200]}")
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        data = None
    models = data.get("models") if isinstance(data, dict) else None
    catalog = {m["slug"]: m for m in models or []
               if isinstance(m, dict) and isinstance(m.get("slug"), str) and m["slug"]} \
        if isinstance(models, list) else {}
    if not catalog:
        raise CatalogUnreadable(
            f"adapter 'codex': `{binary} debug models` printed no model catalog that could be "
            "parsed; every codex cell is refused rather than run on a guess")
    return catalog


def _levels(model: dict) -> list[str]:
    out = []
    for level in model.get("supported_reasoning_levels") or []:
        name = level.get("effort") if isinstance(level, dict) else level
        if isinstance(name, str) and name:
            out.append(name)
    return out

#: The seat's own server name. Shared servers keep their names (GRPH-816).
SERVER = "graphban"

#: Each header value goes into one of these, numbered by server and header. The name is the
#: only part that reaches argv.
HEADER_VAR = "GBFLEET_CODEX_HDR_{server}_{header}"

#: `-c` takes a dotted path. A server name outside this alphabet would need a quoted path
#: segment, and nobody has checked that codex's `-c` parser accepts one, so such a name
#: is refused instead of guessed.
_BARE = re.compile(r"^[A-Za-z0-9_-]+$")

#: The neutral stanza keys `mcp_config` can carry (`mcpshare._GRANTABLE`).
_RENDERED = frozenset({"type", "url", "headers", "command", "args", "env"})


def _toml_array(values) -> str:
    return "[" + ", ".join(_toml_string(str(v)) for v in values) + "]"


def _toml_inline(pairs: dict) -> str:
    return "{ " + ", ".join(f"{_toml_key(str(k))} = {_toml_string(str(v))}"
                            for k, v in pairs.items()) + " }"


class Codex(Adapter):
    name = "codex"
    vendor = "openai"
    reads_catalog = True
    binary = "codex"
    #: 0.x minors come out often. The floor is the build that was measured, because
    #: `--ignore-user-config` and `--disable` were read off this one and nothing older was
    #: checked. The ceiling is the next major.
    support = Support(minimum=(0, 174), maximum=(1, 0), verified_against="0.174.0")
    notes = (
        "`codex exec`, instruction on stdin (argv ends in `-`; there is no --prompt-file). "
        "The seat goes in as -c mcp_servers.* overrides with every header read from an "
        "environment variable (env_http_headers), so no file codex reads is written and "
        "~/.codex/config.toml is untouched. --ignore-user-config --disable apps limit the "
        "child to the seat's servers: the operator's servers and the account's codex_apps "
        "connectors (site deploys, hosted env vars) are not loaded, and neither is the "
        "operator's model setting. --dangerously-bypass-approvals-and-sandbox and "
        "-c approval_policy=\"never\" are required headless. Effort is "
        "-c model_reasoning_effort; a cell's model and effort (or the catalog default) are "
        "checked against `codex debug models` and the API's level list at drain startup and "
        "at every spawn, and an unreadable catalog refuses the cell. Tokens come from "
        "turn.completed. A failed MCP server does not fail the run."
    )

    def seat_path(self, worktree: Path) -> Path:
        """A private temp file outside the worktree. Codex never reads it.

        The supervisor writes every Launch's `config` to `seat_path` and removes it at
        teardown. For codex that file records which servers the child was given, under the
        same keys as the `-c` overrides, and holds the NAMES of the variables carrying
        header values, never the values. The credential is only in the child's environment.
        """
        handle = tempfile.NamedTemporaryFile(prefix="gbfleet-codex-", suffix=".json", delete=False)
        handle.close()
        return Path(handle.name)

    tuning = frozenset({"effort"})

    def model_argv(self, model: str) -> list[str]:
        return ["-m", model] if model else []

    def tuning_argv(self, tuning: Tuning) -> list[str]:
        """`-c model_reasoning_effort="<level>"`: effort is config in codex, not a flag."""
        if not tuning.effort:
            return []
        return ["-c", f"model_reasoning_effort={_toml_string(tuning.effort)}"]

    def check_tuning(self, tuning: Tuning) -> None:
        """Refuse an effort the API does not accept, before any process starts.

        The model's own levels need the catalog, which `check_catalog` reads; this is the half
        that needs nothing, so a typo refuses even where codex is not installed.
        """
        if tuning.effort and tuning.effort not in API_EFFORTS:
            raise EffortUnsupported(
                f"adapter 'codex' model_reasoning_effort {tuning.effort!r} is not one the API "
                f"accepts ({', '.join(API_EFFORTS)})")

    def check_catalog(self, binary: Path, model: str, tuning: Tuning | None = None, *,
                      timeout: float = CATALOG_TIMEOUT) -> str:
        """The effort this cell will run at, or a refusal naming why it cannot run.

        Asked by `resolve` at every spawn and by `matrix.check_cells` at drain startup, and
        read fresh each time. Only a cell that names a model or an effort is checked: with
        neither, codex picks its own default model, which the catalog does not name. A model
        not in the catalog is refused; an effort, named or the model's catalog default, must
        be in the model's levels AND in `API_EFFORTS`. A named effort the catalog dropped is
        refused, never run at the default instead.
        """
        effort = (tuning or Tuning()).effort
        if not model and not effort:
            return ""
        self.check_tuning(Tuning(effort=effort))
        catalog = read_catalog(binary, timeout)
        if not model:
            # An effort with codex's own default model: the levels cannot be looked up.
            return effort
        entry = catalog.get(model)
        if entry is None:
            raise ModelUnsupported(
                f"adapter 'codex': {binary} debug models does not list {model!r}. "
                f"It offers: {', '.join(sorted(catalog))}. Refusing to spawn.")
        levels = _levels(entry)
        runs = effort or entry.get("default_reasoning_level") or ""
        if not isinstance(runs, str) or not runs:
            raise EffortUnsupported(
                f"adapter 'codex': the catalog gives {model!r} no default effort and the cell "
                "names none; refusing rather than guessing one")
        where = "named" if effort else "the catalog default"
        if runs not in levels or runs not in API_EFFORTS:
            accepted = [lvl for lvl in levels if lvl in API_EFFORTS]
            raise EffortUnsupported(
                f"adapter 'codex': effort {runs!r} ({where}) for {model!r} is not in both the "
                f"catalog ({', '.join(levels) or 'none'}) and the API list "
                f"({', '.join(API_EFFORTS)}); it accepts {', '.join(accepted) or 'none'}. "
                "Refusing to spawn.")
        return runs

    def account_limit(self, stdout: str, stderr: str) -> str:
        """Codex's usage-limit message, with its reset or upgrade clause, or ""."""
        for stream in (stdout or "", stderr or ""):
            for line in stream.splitlines():
                text = line.strip()
                if _LIMIT not in text.lower():
                    continue
                said = _event_message(text)
                return (said or text).strip()
        return ""

    @staticmethod
    def result_facts(stdout: str) -> dict:
        """`tokens_in`/`tokens_out` summed over every `turn.completed` in the `--json` stream.

        `cached_input_tokens` is inside `input_tokens` and `reasoning_output_tokens` inside
        `output_tokens`, so neither is added again. The stream does not name the model that
        answered, so none is reported. No usable `turn.completed` is `{}`, never zeros.
        """
        tin = tout = 0
        seen = False
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "turn.completed":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                continue
            i, o = usage.get("input_tokens"), usage.get("output_tokens")
            if not isinstance(i, int) or not isinstance(o, int):
                continue
            tin, tout, seen = tin + i, tout + o, True
        return {"tokens_in": tin, "tokens_out": tout} if seen else {}

    @staticmethod
    def session_facts(stdout: str) -> dict:
        """The `thread_id` of the `--json` stream's `thread.started` event (GRPH-2447).

        Measured on 0.174.0: the first line is `{"type":"thread.started","thread_id":"<uuid>"}`
        and `codex exec resume <thread_id>` continues that thread, reporting the same id. The
        LAST `thread.started` is read, so a stream that names two reports the one that ran
        last. No such event, or one without an id, is {}.
        """
        found = ""
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "thread.started":
                tid = event.get("thread_id")
                if isinstance(tid, str) and tid.strip():
                    found = tid.strip()
        return {"session_id": found} if found else {}

    #: GRPH-2447 (P125 Warm rework): `codex exec resume <thread_id>` continues a session.
    resumes = True

    def resume(self, launch: Launch, session_id: str, cwd: Path) -> Launch | None:
        """`launch` as `codex exec --cd <cwd> resume <options> <session_id> -`.

        Measured on 0.174.0:

        - `codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]` takes the options this adapter
          passes (`--json`, `--ignore-user-config`, `--disable`, the approval bypass, `-c`,
          `-m`) and reads the prompt from stdin when PROMPT is `-`.
        - `resume` has NO `--cd`, and a resumed thread runs its commands in the directory
          the thread was STARTED in (`pwd` answered the first run's directory from a second
          one). A rework runs in a different worktree path, so that would edit a tree that
          is gone. `--cd <cwd>` given to `exec`, BEFORE `resume`, moves the working root:
          the same `pwd` then answered `<cwd>`.
        - A thread codex does not hold exits 1, stdout empty, stderr
          `Error: thread/resume: thread/resume failed: no rollout found for thread id <id>`.

        None when the argv is not the shape `launch` builds, so a changed launch starts
        fresh rather than resuming on a guess.
        """
        from dataclasses import replace

        argv = list(launch.argv)
        if len(argv) < 3 or argv[1] != "exec" or argv[-1] != "-":
            return None
        options = argv[2:-1]
        if "resume" in options:
            return None  # already a resume
        if "--cd" in options:
            at = options.index("--cd")
            del options[at:at + 2]
        return replace(launch, argv=[argv[0], "exec", "--cd", str(cwd), "resume",
                                     *options, session_id, "-"])

    def holds_session(self, session_id: str, env: dict[str, str]) -> bool | None:
        """Is the thread's rollout file on this host? (GRPH-3101)

        `sessions/<yyyy>/<mm>/<dd>/rollout-<time>-<thread_id>.jsonl` under `CODEX_HOME`,
        else `~/.codex`. The suffix is not matched, so a compressed rollout still counts.
        """
        return stored_under(home_dir(env, "CODEX_HOME", ".codex") / "sessions",
                            "*/*/*/rollout-*-{id}.*", session_id)

    def context_full(self, stdout: str, stderr: str) -> str:
        """What codex said when its context was full, or "" (GRPH-2450).

        Non-empty only for an `error` or `turn.failed` event whose message starts with
        `CONTEXT_FULL`; the answer is that message. Both streams are read for the event,
        since the drain hands a failed resume's output over as one text. Any other event,
        any other message and the sentence outside an event are all "".
        """
        for stream in (stdout or "", stderr or ""):
            for line in stream.splitlines():
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") not in _FAILURE_EVENTS:
                    continue
                said = _event_message(line)
                if said.startswith(CONTEXT_FULL):
                    return said.strip()
        return ""

    def known_models(self, binary: Path) -> frozenset[str] | None:
        """Every `slug` in `codex debug models`, or None when that cannot be read.

        Hidden slugs are included as well (`visibility: "hide"`). The catalog lists them,
        and nobody has checked whether `-m` refuses them, so refusing one would be a guess.
        """
        from . import _run_version

        try:
            catalog = json.loads(_run_version(binary, ("debug", "models")))
        except (ValueError, TypeError):
            return None
        models = catalog.get("models") if isinstance(catalog, dict) else None
        if not isinstance(models, list):
            return None
        slugs = {m["slug"] for m in models
                 if isinstance(m, dict) and isinstance(m.get("slug"), str) and m["slug"]}
        return frozenset(slugs) or None

    def overrides(self, seat: Seat) -> tuple[list[str], dict[str, str], dict]:
        """`(argv, env, record)` for the seat's servers.

        `argv` is the `-c` pairs, `env` holds every header value and stdio `env` value, and
        `record` is what goes in the seat file. Anything that cannot be said without putting
        a value on argv is refused by name, because dropping it would hand the child a seat
        missing exactly what was granted.
        """
        servers = seat.mcp_config(SERVER)["mcpServers"]
        argv: list[str] = []
        env: dict[str, str] = {}
        record: dict[str, dict] = {}
        for i, (name, spec) in enumerate(servers.items()):
            if not _BARE.match(name):
                raise UnrenderableSeat(
                    f"server {name!r}: codex's -c takes a dotted path and this name would "
                    "need quoting there, which has not been measured. Rename the server."
                )
            unknown = sorted(set(spec) - _RENDERED)
            if unknown:
                raise UnrenderableSeat(
                    f"codex has no override for {unknown} on server {name!r}. Teach "
                    "adapters/codex.py the new field rather than dropping it."
                )
            has_url, has_cmd = "url" in spec, "command" in spec
            transport = spec.get("type", "stdio" if has_cmd and not has_url else "http")
            if transport not in ("http", "stdio") or (transport == "http") != has_url \
                    or has_url == has_cmd:
                raise UnrenderableSeat(
                    f"server {name!r} is transport {transport!r} with "
                    f"{'a url' if has_url else 'no url'} and "
                    f"{'a command' if has_cmd else 'no command'}; codex reads exactly one."
                )
            key = f"mcp_servers.{name}"
            entry: dict = {}
            if transport == "http":
                entry["url"] = str(spec["url"])
                argv += ["-c", f"{key}.url={_toml_string(entry['url'])}"]
                names = {}
                for j, (header, value) in enumerate((spec.get("headers") or {}).items()):
                    var = HEADER_VAR.format(server=i, header=j)
                    env[var] = str(value)
                    names[str(header)] = var
                if names:
                    entry["env_http_headers"] = names
                    argv += ["-c", f"{key}.env_http_headers={_toml_inline(names)}"]
            else:
                entry["command"] = str(spec["command"])
                argv += ["-c", f"{key}.command={_toml_string(entry['command'])}"]
                if spec.get("args"):
                    entry["args"] = [str(a) for a in spec["args"]]
                    argv += ["-c", f"{key}.args={_toml_array(entry['args'])}"]
                passed = spec.get("env") or {}
                for var in passed:
                    if not _BARE.match(str(var)):
                        raise UnrenderableSeat(f"server {name!r}: env name {var!r} is not a plain name")
                    if var in env and env[var] != str(passed[var]):
                        raise UnrenderableSeat(
                            f"server {name!r}: {var} is already set to a different value for "
                            "another server, and a codex child has one environment."
                        )
                    env[str(var)] = str(passed[var])
                if passed:
                    # `env_vars` names variables codex passes through from its own environment
                    # (measured: the stdio server saw the value). `env` would put it on argv.
                    entry["env_vars"] = sorted(str(v) for v in passed)
                    argv += ["-c", f"{key}.env_vars={_toml_array(entry['env_vars'])}"]
            record[name] = entry
        return argv, env, {"mcp_servers": record}

    def launch(
        self, seat: Seat, tree: Worktree, instruction_file: Path, binary: Path,
        model: str = "", tuning: Tuning | None = None, *,
        debug_file: Path | None = None,
    ) -> Launch:
        overrides, env, record = self.overrides(seat)
        return Launch(
            adapter=self.name,
            model=model,
            argv=[
                str(binary), "exec",
                # One JSON event per line; the last is `turn.completed` with `usage`.
                "--json",
                # No `--ephemeral` (GRPH-2447): a session that is not kept cannot be resumed.
                # Bounded tool list: no operator servers, no codex_apps connectors.
                "--ignore-user-config",
                "--disable", "apps",
                # Headless: nobody answers an approval, and codex's sandbox would stop
                # writes to the worktree's `.git`, which is outside it.
                "--dangerously-bypass-approvals-and-sandbox",
                # Measured: without it an exec run rejects every approval request.
                "-c", 'approval_policy="never"',
                "--cd", str(tree.path),
                *overrides,
                *self.model_argv(model),
                *self.tuning_argv(tuning or Tuning()),
                # The prompt comes from stdin. Last, because it is the positional.
                "-",
            ],
            seat_path=self.seat_path(tree.path),
            seat_format=self.seat_format,
            # No debug-file flag in `codex exec --help`; None says so (GRPH-579).
            debug_path=None,
            config=record,
            instruction="",
            stdin_file=instruction_file,
            env=env,
        )


def _event_message(line: str) -> str:
    """The `message` a `--json` error event carries (`error` or `turn.failed`), else ""."""
    try:
        event = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(event, dict):
        return ""
    for holder in (event, event.get("error")):
        if isinstance(holder, dict) and isinstance(holder.get("message"), str):
            return holder["message"]
    return ""
