"""OpenCode (`opencode run`). Verified by running it on macOS, 2026-12-31.

One harness in front of any provider the operator configured, so a model is always
`provider/model` (`openai/gpt-x`, or a custom OpenAI-compatible provider's own id).

**Headless shape.** `opencode run --standalone --auto --format json`, instruction on stdin.
`--standalone` runs a private server: without it the child is a client of the operator's
background service, which was started with a different environment and config. `--auto`
approves permission prompts, which nobody is there to answer.

**The seat is a private temp file named by `OPENCODE_CONFIG`.** `mcp.servers.<name>` with
`type: remote`, `url`, `headers`; the key arrived as `X-API-Key` at a dummy server.

**Three other places add MCP servers to a child**, each measured against a second dummy
server, and there is no allowlist flag:

1. the project's `opencode.json`: dropped by `OPENCODE_DISABLE_PROJECT_CONFIG=1`. That also
   drops the project's `AGENTS.md` (measured), so the seat file names it in `instructions`.
2. the global config: its servers are turned off by name in the seat file, which ranks
   above it. The names come from `opencode debug config`, OpenCode's own reading of its
   config, so comments and the older `mcp.<name>` shape are its problem and not ours.
3. `OPENCODE_CONFIG_CONTENT`, which ranks ABOVE the seat file: turning a server off there by
   name did nothing. The child gets that variable with `mcp` removed.

Providers in the global config and in `OPENCODE_CONFIG_CONTENT` are kept. They are why
somebody picks this harness, and an isolated config directory would lose them.

A config that cannot be read refuses the spawn, when the vendor is resolved and again at
each launch, because a drain resolves once and launches for hours: "no servers found" and
"could not look" are different answers, and the second one hands a child somebody's mail.

**One data directory per child (GRPH-3801).** Every OpenCode process otherwise opens the
same `~/.local/share/opencode/opencode.db`, and SQLite's writer lock let one child's run
kill another's. Each launch gets a private `XDG_DATA_HOME` (removed with its worktree) and
a link to the operator's `auth.json`, so its sign-in and provider settings still work
without a shared database. A database lock error is reported as `OpenCode's database was
locked`, not as a generic exit 1.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from ..seat import Seat
from ..spawn import Launch
from ..worktree import Worktree
from . import Adapter, AdapterUnavailable, Support, Tuning, default_exit_meaning

#: Inline config. It outranks the file `OPENCODE_CONFIG` names.
INLINE = "OPENCODE_CONFIG_CONTENT"
CONFIG_TIMEOUT = 30
DATA_HOME = "XDG_DATA_HOME"


def operator_data_dir() -> Path:
    """The person's OpenCode data directory: where `auth.json` and the shared DB live."""
    raw = os.environ.get(DATA_HOME, "").strip()
    base = Path(raw) if raw else Path.home() / ".local" / "share"
    return base / "opencode"


def seed_sign_in(data_dir: Path) -> None:
    """Let a child with its own data directory still find the person's OpenCode sign-in.

    The sign-in is `auth.json` in the operator's data directory. It is linked, not copied,
    so no key is copied into the worktree, the logs or the command line. A platform that
    will not make the link falls back to a private copy in the child's temp directory.
    """
    source = operator_data_dir() / "auth.json"
    if not source.is_file():
        return
    target = data_dir / "auth.json"
    try:
        target.symlink_to(source)
        return
    except OSError:
        pass
    try:
        content = source.read_bytes()
    except OSError:
        return
    try:
        target.write_bytes(content)
        os.chmod(target, 0o600)
    except OSError:
        pass


def child_data_home() -> Path:
    """A fresh XDG_DATA_HOME for one child, carrying the person's sign-in but not their DB.

    Two children started at once used to open the same `~/.local/share/opencode/opencode.db`,
    and SQLite's writer lock let one kill the other's run (GRPH-3801). Each child gets its
    own `XDG_DATA_HOME`, so its session database is its own file; provider settings still
    come from the operator's config directory and `OPENCODE_CONFIG_CONTENT`.
    """
    root = Path(tempfile.mkdtemp(prefix="gbfleet-opencode-data-"))
    app = root / "opencode"
    app.mkdir(parents=True, exist_ok=True)
    seed_sign_in(app)
    return root

#: Appended to the instruction on stdin (GRPH-3721). `opencode run` ends when the model ends
#: its turn, so a child that leaves background work running and stops has left the item
#: unfinished and nothing will wake it. The marker keeps a repeated launch from stacking it.
TURN_CLAUSE_MARKER = "OpenCode ends this run when your turn ends"
TURN_CLAUSE = (
    "\n\n" + TURN_CLAUSE_MARKER + ": any background command still running when you stop is "
    "lost. Run tests in the foreground, or wait for background work before ending your turn, "
    "and move the ticket to review with its evidence before you stop. CI's run is the "
    "Postgres proof, so the full suite is not needed locally.\n"
)


def inline_without_mcp(text: str) -> str:
    """`OPENCODE_CONFIG_CONTENT` with every MCP server removed, web search off, rest kept.

    Raises when it is not a JSON object: it may hold servers, and it cannot be passed on
    unread. The message never quotes the value, which can hold an API key.

    `websearch` is forced off here too because this inline config outranks the seat file:
    an operator who turned web search on there would otherwise turn it back on for the
    child, and a headless run cannot answer the question OpenCode asks before searching.
    `webfetch` is left alone.
    """
    if not text.strip():
        return ""
    try:
        config = json.loads(text)
    except ValueError:
        config = None
    if not isinstance(config, dict):
        raise AdapterUnavailable(
            f"adapter 'opencode': {INLINE} is not a plain JSON object, so its MCP servers "
            "cannot be removed for the child. Fix or unset it.")
    config.pop("mcp", None)
    config["websearch"] = False
    return json.dumps(config)


def server_names(documents: object) -> set[str]:
    """The MCP server names in `opencode debug config` output."""
    names: set[str] = set()
    for document in documents if isinstance(documents, list) else []:
        info = document.get("info") if isinstance(document, dict) else None
        mcp = info.get("mcp") if isinstance(info, dict) else None
        servers = mcp.get("servers") if isinstance(mcp, dict) else None
        if isinstance(servers, dict):
            names |= {str(name) for name in servers}
    return names


def operator_servers(binary: Path) -> set[str] | None:
    """The MCP servers a child would inherit, or None when OpenCode did not say."""
    env = {**os.environ, "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
           INLINE: inline_without_mcp(os.environ.get(INLINE, ""))}
    if not env[INLINE]:
        del env[INLINE]
    try:
        done = subprocess.run([str(binary), "debug", "config", "--standalone"], env=env,
                              capture_output=True, text=True, timeout=CONFIG_TIMEOUT, check=False)
        documents = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return server_names(documents) if done.returncode == 0 and isinstance(documents, list) else None


def required_servers(binary: Path) -> set[str]:
    """`operator_servers`, refusing when OpenCode did not say."""
    servers = operator_servers(binary)
    if servers is None:
        raise AdapterUnavailable(
            f"adapter 'opencode': `{binary} debug config` could not be read, so the MCP "
            "servers a child would inherit are unknown. Refusing to spawn.")
    return servers


def operator_providers() -> dict:
    """`provider` from the file the operator's own `OPENCODE_CONFIG` names, or {}.

    The child's `OPENCODE_CONFIG` is the seat file, so a provider defined only in the
    operator's file would be gone. It is copied into the seat file. A file that cannot be
    read as a JSON object refuses, naming the variable; the message never quotes it.
    """
    named = os.environ.get("OPENCODE_CONFIG", "").strip()
    if not named:
        return {}
    try:
        config = json.loads(Path(named).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = None
    if not isinstance(config, dict):
        raise AdapterUnavailable(
            "adapter 'opencode': OPENCODE_CONFIG names a file that cannot be read as a plain "
            "JSON object, so its providers cannot be kept for the child. Fix or unset it.")
    providers = config.get("provider")
    return providers if isinstance(providers, dict) else {}


def project_instructions(tree: Path) -> list[str]:
    """The project's own agent guide, `AGENTS.md` before `CLAUDE.md` as OpenCode picks it."""
    for name in ("AGENTS.md", "CLAUDE.md"):
        if (tree / name).is_file():
            return [str(tree / name)]
    return []


def with_turn_clause(path: Path) -> Path:
    """`path` with the OpenCode turn clause appended once, returned for chaining."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return path
    if TURN_CLAUSE_MARKER in text:
        return path
    path.write_text(text + TURN_CLAUSE, encoding="utf-8")
    return path


#: Providers that sell other companies' models, so the model's family says whose it is.
RESELLERS = frozenset({"opencode", "opencode-go", "openscale", "openrouter", "github-copilot"})
#: Model-name prefix to company. A family not listed here is not guessed.
FAMILIES = (("deepseek", "deepseek"), ("claude", "anthropic"), ("gpt-", "openai"),
            ("gemini", "google"), ("gemma", "google"), ("grok", "xai"), ("qwen", "alibaba"))
#: Spellings resellers use for a company the ledger records under another.
COMPANY_SPELLINGS = {"deepseek-ai": "deepseek", "x-ai": "xai", "qwen": "alibaba",
                     "anthropic": "anthropic", "google": "google"}


def company_behind(model: str) -> str:
    """The company behind a `provider/model` name (GRPH-3689), "" without a provider.

    With three parts or more the second is the company. A reseller's two-part name is
    decided by a known model family. Anything else is the provider's own name, so an
    unknown is never folded into another company.
    """
    parts = [p for p in (model or "").strip().lower().split("/") if p]
    if len(parts) < 2:
        return ""
    if len(parts) > 2:
        return COMPANY_SPELLINGS.get(parts[1], parts[1])
    provider, name = parts
    if provider in RESELLERS:
        return next((company for family, company in FAMILIES if name.startswith(family)),
                    provider)
    return COMPANY_SPELLINGS.get(provider, provider)


def _events(stdout: str) -> list[dict]:
    found = []
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            found.append(event)
    return found


_CANCELLED_INPUT = re.compile(r"^cancelled a request for input\b[^:]*:\s*(.+)$",
                              re.IGNORECASE)


def cancelled_input_name(stdout: str) -> str:
    """What a headless OpenCode run waited for, when every error event says it was cancelled.

    OpenCode asks a question a headless run cannot answer (web search is the measured one)
    and emits an `error` event with `Cancelled a request for input this run cannot answer:
    Web Search` before exiting 1. That is not a run that could not start, so return the
    name after the colon. Any other error event, or none, returns "".
    """
    seen = False
    name = ""
    for event in _events(stdout):
        if event.get("type") != "error":
            continue
        error = event.get("error")
        if not isinstance(error, dict):
            return ""
        message = " ".join(str(error.get("message") or "").split())
        match = _CANCELLED_INPUT.match(message)
        if not match:
            return ""
        seen = True
        name = match.group(1).strip()
    return name if seen else ""


#: The JSON error event OpenCode 2.7.0 gives for a SQLite lock: SQLite reports
#: `database is locked`, effect maps it to LockTimeoutError, and the run prints only the
#: SQL reason message. Another spelling may carry the cause through; both are measured/
#: accepted here.
_LOCK_MESSAGES = ("failed to execute statement", "database is locked", "locktimeouterror")


def database_locked(stdout: str) -> bool:
    """Whether OpenCode's recorded error event says a database lock stopped the run.

    The recorded event from the 2027-01-02 incident (GRPH-3801) is an `error` event whose
    message is `Failed to execute statement`: SQLite's own cause is in OpenCode's log, not
    the event. A message naming the lock directly is accepted too.
    """
    for event in _events(stdout):
        if event.get("type") != "error":
            continue
        error = event.get("error")
        if not isinstance(error, dict):
            continue
        message = " ".join(str(error.get("message") or "").split()).lower()
        if any(needle in message for needle in _LOCK_MESSAGES):
            return True
    return False


class OpenCode(Adapter):
    name = "opencode"
    vendor = "opencode"
    binary = "opencode"
    support = Support(minimum=(2, 6), maximum=(3, 0), verified_against="2.7.0")
    notes = (
        "Any provider the operator configured; the model is `provider/model`. Instruction on "
        "stdin; the seat is a private file named by OPENCODE_CONFIG. No MCP allowlist flag: "
        "the operator's servers are turned off by name, and removed from "
        "OPENCODE_CONFIG_CONTENT, which outranks the seat file."
    )

    def seat_path(self, worktree: Path) -> Path:
        # OPENCODE_CONFIG takes a path, so the credential never enters the project directory.
        handle = tempfile.NamedTemporaryFile(prefix="gbfleet-opencode-", suffix=".json", delete=False)
        handle.close()
        return Path(handle.name)

    def company_of(self, model: str) -> str:
        return company_behind(model)

    def model_argv(self, model: str) -> list[str]:
        return ["-m", model] if model else []

    def known_models(self, binary: Path) -> frozenset[str] | None:
        """`opencode models`: one `provider/model` per line, for the providers signed in here."""
        # Listing models loads the config, and loading it can start MCP servers. Run it
        # with the same servers off, and the same providers, a child gets.
        config = self.seat_config(None, required_servers(binary))
        config["provider"] = operator_providers()
        inline = inline_without_mcp(os.environ.get(INLINE, ""))
        fd, name = tempfile.mkstemp(prefix="gbfleet-opencode-models-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(config, handle)
            env = {**os.environ, "OPENCODE_CONFIG": name, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
            env.pop(INLINE, None)
            if inline:
                env[INLINE] = inline
            try:
                proc = subprocess.run([str(binary), "models", "--standalone"], env=env,
                                      capture_output=True, text=True, timeout=CONFIG_TIMEOUT,
                                      check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                raise AdapterUnavailable(f"{binary}: could not run models: {exc}") from exc
        finally:
            Path(name).unlink(missing_ok=True)
        lines = (proc.stdout or proc.stderr or "").strip().splitlines()
        return frozenset(x.strip() for x in lines if "/" in x and " " not in x.strip()) or None

    def check_catalog(self, binary: Path, model: str, tuning: Tuning | None = None) -> str:
        required_servers(binary)
        return super().check_catalog(binary, model, tuning)

    def seat_config(self, seat: Seat | None, inherited: set[str] | None = None) -> dict:
        servers: dict[str, dict] = {}
        for name in sorted(inherited or ()):
            # The type and command are placeholders the schema wants; it is never started.
            servers[name] = {"type": "local", "command": ["true"], "disabled": True}
        for name, spec in (seat.mcp_config()["mcpServers"].items() if seat else ()):
            if "url" in spec:
                servers[name] = {"type": "remote", "url": spec["url"], "oauth": False,
                                 "headers": dict(spec.get("headers") or {})}
            else:
                servers[name] = {"type": "local",
                                 "command": [spec["command"], *(spec.get("args") or [])],
                                 "environment": dict(spec.get("env") or {})}
        return {"$schema": "https://opencode.ai/config.json", "websearch": False,
                "mcp": {"servers": servers}}

    @staticmethod
    def result_facts(stdout: str) -> dict:
        """Sum `part.tokens` over the `step_finish` events; one event is one turn.

        `input` excludes cache reads and writes (measured: 249 beside a cache read of 11264),
        so both are added back. `reasoning` is reported beside `output` and is billed output.
        A turn without both an input and an output count is not counted, and no such turn at
        all is {}, never zero. No event names the model that answered.
        """
        tokens_in = tokens_out = turns = 0
        for event in _events(stdout):
            part = event.get("part")
            tokens = part.get("tokens") if isinstance(part, dict) else None
            if event.get("type") != "step_finish" or not isinstance(tokens, dict):
                continue
            if not isinstance(tokens.get("input"), int) or not isinstance(tokens.get("output"), int):
                continue
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            turns += 1
            tokens_in += sum(int(n or 0) for n in (tokens.get("input"), cache.get("read"), cache.get("write")))
            tokens_out += sum(int(n or 0) for n in (tokens.get("output"), tokens.get("reasoning")))
        return {"tokens_in": tokens_in, "tokens_out": tokens_out, "turns_used": turns} if turns else {}

    def exit_detail(self, code: int, stdout: str) -> str:
        """The last `error` event: `provider.no-route: Model unavailable: ...` on exit 1.

        Empty when `exit_meaning` already named the cancelled input, so the attempt does not
        say the same thing twice.
        """
        if code == 1 and (cancelled_input_name(stdout) or database_locked(stdout)):
            return ""
        for event in reversed(_events(stdout)):
            error = event.get("error")
            if event.get("type") == "error" and isinstance(error, dict):
                return ": ".join(str(error[k]) for k in ("type", "message") if error.get(k))[:300]
        return ""

    def exit_meaning(self, code: int, stdout: str = "") -> str:
        if code == 1:
            cancelled = cancelled_input_name(stdout)
            if cancelled:
                return f"cancelled a request for input: {cancelled}"
            if database_locked(stdout):
                return "OpenCode's database was locked"
            return "could not run (exit 1: the JSON `error` event says why)"
        return default_exit_meaning(code)

    def launch(
        self, seat: Seat, tree: Worktree, instruction_file: Path, binary: Path,
        model: str = "", tuning: Tuning | None = None, *,
        debug_file: Path | None = None,
    ) -> Launch:
        # Both can refuse, so both run before the seat file exists.
        inherited = required_servers(binary)
        inline = inline_without_mcp(os.environ.get(INLINE, ""))
        providers = operator_providers()
        seat_file = self.seat_path(tree.path)
        data_dir = child_data_home()
        env = {"OPENCODE_CONFIG": str(seat_file), "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
               DATA_HOME: str(data_dir)}
        if inline:
            env[INLINE] = inline
        config = self.seat_config(seat, inherited)
        config["instructions"] = project_instructions(tree.path)
        if providers:
            config["provider"] = providers
        return Launch(
            adapter=self.name,
            model=model,
            argv=[str(binary), "run", "--standalone", "--auto", "--format", "json",
                  *self.model_argv(model)],
            seat_path=seat_file,
            debug_path=debug_file,
            config=config,
            instruction="",
            stdin_file=with_turn_clause(instruction_file),
            env=env,
            data_dir=data_dir,
        )
