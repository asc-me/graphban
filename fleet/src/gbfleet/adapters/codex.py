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

**`--ephemeral`** keeps the child's session out of the operator's `~/.codex` history.

**A failed MCP server does not fail the run.** Against a stub that answered 500, codex
printed `MCP server unavailable server_name="graphban"` to stderr, answered the prompt
anyway and exited 0, the same as grok. `registration_latency` is what catches it.

**A named model is checked.** `codex debug models` prints the model catalog as JSON
(`{"models": [{"slug": ...}, ...]}`). An unknown `-m` gets through startup and fails the
turn with "model is not supported", exit 1. So a slug the catalog does not list is refused
in `resolve`, before a registration window is spent on it.

**Tokens are not read yet.** `--json` ends with
`{"type":"turn.completed","usage":{"input_tokens","cached_input_tokens","output_tokens",
"reasoning_output_tokens"}}`, and `cached_input_tokens` is a SUBSET of `input_tokens`. No
`result_facts` reader is written here, so `reports_tokens("codex")` is False and a token cap
on a codex wave is refused rather than accepted and never enforced.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from ..seat import Seat, UnrenderableSeat, _toml_key, _toml_string
from ..spawn import Launch
from ..worktree import Worktree
from . import Adapter, Support, Tuning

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
        "operator's model setting. --dangerously-bypass-approvals-and-sandbox is required "
        "headless. A failed MCP server does not fail the run."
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

    def model_argv(self, model: str) -> list[str]:
        return ["-m", model] if model else []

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
                "--ephemeral",
                # Bounded tool list: no operator servers, no codex_apps connectors.
                "--ignore-user-config",
                "--disable", "apps",
                # Headless: nobody answers an approval, and codex's sandbox would stop
                # writes to the worktree's `.git`, which is outside it.
                "--dangerously-bypass-approvals-and-sandbox",
                "--cd", str(tree.path),
                *overrides,
                *self.model_argv(model),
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
