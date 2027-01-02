"""Qwen Code (`qwen`). Verified against 0.23.0 on macOS, 2026-09-05, by running it.

Headless shape: the instruction arrives on **stdin** (`--help`: the positional prompt "is
appended to input on stdin", and stdin alone runs one-shot — measured, the child answered
and exited 0 with `-o json`). Nothing carrying the seat touches argv.

**Per-child seat, via two facts that must both hold, both measured against the live server.**

1. `--mcp-config <path>` takes a file per invocation, so the seat lives OUTSIDE the worktree
   like claude's. The server entry must be spelled `httpUrl`: the seat's vendor-neutral
   `{"type": "http", "url": ...}` shape is accepted without complaint and never connects
   (`mcp_servers: disconnected`, zero tools), while `{"httpUrl": ...}` with the same headers
   connected and listed 57 `mcp__<name>__*` tools. `mcp_config()` is rewritten here.
2. `--allowed-mcp-server-names <name>` confines the child to the seat's server. Without it
   the operator's own `~/.qwen/settings.json` servers load too — a different credential, a
   different identity, in the child's tool list. Measured: with the allowlist the init
   record names exactly one server.

`--bare` is NOT the answer to (2): it also drops the model-provider config, and the child
dies at once with `No auth type is selected` (exit 1, `error_during_execution`).

**A named model is passed through UNCHECKED and may be silently replaced — but the
substitution is not invisible.** There is still no listing flag, so nothing can be validated
BEFORE a spawn: `-m bogus-model-name` starts a run and no warning is printed anywhere.

What that paragraph used to conclude — that a matrix row naming a model is a claim nothing
could ever check — was wrong, and wrong in the direction this repo keeps getting wrong: an
absence of warning read as an absence of information. The init record already quoted above
for the server allowlist carries `"model"`, and it reports the model that ANSWERED rather than
an echo of argv. Measured 2026-09-28, same binary, two runs:

    qwen -m qwen3.8-max                 ->  init.model = "qwen3.8-max"
    qwen -m definitely-not-a-model-zzz  ->  init.model = "qwen3.7-plus"

Children are already launched with `-o json` (see `launch`), and their stdout is already kept
in `stdout.log` — so every qwen child in every wave has been announcing its effective model,
and its `result.usage` token counts, into a file nothing parses. Reading it is GRPH-982.

The init record is not the last word. Measured 2026-12-17, a free sign-in ignores `-m` and
the init event can echo the request while `~/.qwen/usage/token-usage-*.jsonl` records a
different model (`qwen3.7-plus` for `-m qwen4-max`, and for the settings default, and for a
bogus name, exit 0, no warning). That file is what ran. GRPH-2662 reads it and keeps it
beside the request. An API-key provider honors `-m` and the two agree.

Until that lands the pre-spawn answer stays "unchecked": `known_models` returns None, a wrong
name is not refused, and a matrix row for a named model stays `unverified` because no attempt
has been ATTRIBUTED to a model even though every attempt recorded one.

Exit codes measured: 0 normal; 55 `FatalBudgetExceededError` when `--max-wall-time` or
`--max-tool-calls` is exceeded (the JSON tail names which); 1 when the run could not start.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..seat import Seat
from ..spawn import Launch
from ..worktree import Worktree
from . import Adapter, Support, Tuning, default_exit_meaning

#: The server name inside the seat file, and the one name the allowlist admits.
SERVER = "graphban"


class QwenCode(Adapter):
    name = "qwen-code"
    vendor = "alibaba"
    binary = "qwen"
    support = Support(minimum=(0, 23), maximum=(1, 0), verified_against="0.23.0")
    notes = (
        "Instruction on stdin; --mcp-config keeps the seat out of the worktree but the "
        "entry must be `httpUrl` (the generic url shape silently never connects); "
        "--allowed-mcp-server-names keeps the operator's own servers out of the child. "
        "-m is unchecked; a free sign-in ignores it and the usage record names what ran. "
        "Exit 55 = wall-time or tool-call budget exceeded."
    )

    def seat_path(self, worktree: Path) -> Path:
        # Outside the worktree: --mcp-config takes a path, so the credential never enters
        # the project directory and needs no SEAT_FILES entry.
        handle = tempfile.NamedTemporaryFile(prefix="gbfleet-qwen-", suffix=".json", delete=False)
        handle.close()
        return Path(handle.name)

    tuning = frozenset({"turns"})

    def tuning_argv(self, tuning: Tuning) -> list[str]:
        """`--max-session-turns <n>`: the same budget gbagent spells `--turns`, and the one
        knob an UNATTENDED child of this vendor needs — without it a stuck loop runs until
        the supervisor's wall clock kills it."""
        return ["--max-session-turns", tuning.turns] if tuning.turns else []

    def model_argv(self, model: str) -> list[str]:
        return ["-m", model] if model else []

    # No listing flag, so `known_models` stays None ("cannot be asked") and a wrong name is
    # not refused before the spawn. It is legible AFTER one: the child's `-o json` init event
    # names the model that answered, and a substituted name shows up there as the default
    # rather than as what was asked for. See the docstring; the reader is GRPH-982.

    @staticmethod
    def result_facts(stdout: str) -> dict:
        """Read qwen's own result record out of the `-o json` stream (GRPH-982).

        The mechanism already existed — PRD-38 D3's `result_facts` — and only `gbagent`
        implemented it, which is the whole reason a qwen wave reports `tokens: 0,
        unreported: N` while the numbers sit unread in `stdout.log`. Across 1489 real children
        that was 436,054,029 tokens; one child alone spent 12,170,125.

        The stream is a single JSON array written at EXIT, so a running child's log is 0 bytes
        and this is a reap-time reading. `usage` totals come from the last `result` event.

        `model` is the one that ANSWERED, from the init event, and it is a different fact from
        the one the operator requested: `-m bogus-name` runs the configured default with no
        warning anywhere. Measured on 0.23.0:

            -m qwen3.8-max                 ->  init.model = "qwen3.8-max"
            -m definitely-not-a-model-zzz  ->  init.model = "qwen3.7-plus"

        Recording the REQUEST as measurement would be worse than recording nothing: it puts a
        confident wrong number in the preference matrix instead of a gap. 123 measured cells
        are filed under `alibaba` + model "" today, unable to tell two models of one vendor
        apart.

        A truncated stream — a child killed mid-write, 69 of 1567 real logs — returns {}. "We
        could not read it" and "it used nothing" are different facts, and `{}` from here is
        not a zero. The reap fills that gap from Qwen's own usage ledger (`ledger_usage`)
        when it can name exactly one session; this function still only sees the stream.
        """
        import json as _json

        text = (stdout or "").strip()
        if not text.startswith("["):
            return {}
        try:
            events = _json.loads(text)
        except ValueError:
            return {}
        if not isinstance(events, list):
            return {}
        out: dict = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            if "model" not in out and event.get("subtype") == "init" and event.get("model"):
                out["model"] = str(event["model"])
            usage = event.get("usage")
            if isinstance(usage, dict):
                # Last wins: a resumed run describes the same attempt twice and the later
                # record is the one that finished — the same rule gbagent's reader states.
                for key, field in (("input_tokens", "tokens_in"),
                                   ("output_tokens", "tokens_out")):
                    if isinstance(usage.get(key), (int, float)):
                        out[field] = int(usage[key])
            if isinstance(event.get("num_turns"), int):
                out["turns_used"] = event["num_turns"]
        return out

    def debug_argv(self, path: Path) -> list[str]:
        """`-d` exists but writes to stderr with no file flag; a path cannot be honoured, so
        this says "cannot" rather than pretend."""
        return []

    def seat_config(self, seat: Seat) -> dict:
        """The seat rewritten in the one shape this vendor connects with (measured)."""
        core = seat.mcp_config(SERVER)["mcpServers"][SERVER]
        return {"mcpServers": {SERVER: {"httpUrl": core["url"], "headers": dict(core["headers"])}}}

    def exit_meaning(self, code: int, stdout: str = "") -> str:
        if code == 55:
            return "budget exceeded (--max-wall-time or --max-tool-calls; the JSON tail says which)"
        if code == 1:
            return "could not run (exit 1: no auth type, bad flag, or an error before the first turn)"
        return default_exit_meaning(code)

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
                "--mcp-config", str(seat_file),
                # The allowlist has to name the SHARED servers too, or the child is handed a
                # config it is then refused (GRPH-816). The seat file is the grant; this flag
                # is qwen's way of enforcing it, and the two must agree or the operator gets a
                # docs server that is present and unusable.
                "--allowed-mcp-server-names", ",".join([SERVER, *sorted(seat.shared or {})]),
                # Headless: nobody answers a permission prompt. Same posture as claude's
                # --dangerously-skip-permissions, answered by the worktree boundary (PRD-22 D-k).
                "--approval-mode", "yolo",
                "-o", "json",
                *self.model_argv(model),
                *self.tuning_argv(tuning or Tuning()),
            ],
            seat_path=seat_file,
            debug_path=debug_file,
            config=self.seat_config(seat),
            instruction="",
            stdin_file=instruction_file,
        )


#: What a doctor FAIL names. A free sign-in has no API key and serves one fixed model
#: no matter what `-m` says (measured 2026-12-17).
FREE_SIGN_IN_CAUSE = "a free sign-in serves a fixed model; configure an API-key provider"

#: One sentence, once per run, when a usage record disagrees with the request.
_NOTICE = "a free sign-in ignores -m; configure an API-key provider"

#: Qwen's writer uses this when the event carried no model. It is not a model that ran.
_ABSENT_MODEL = "unknown"

#: The doctor prompt. One turn, no tools, nothing to spend.
PROBE_PROMPT = "Reply with the single word ok."
PROBE_TIMEOUT = 60


def substitution_notice(requested: str, served: str) -> str:
    return f"asked for {requested}, {served} served — {_NOTICE}"


def runtime_base() -> Path | None:
    """Qwen's runtime directory (`~/.qwen`), or None when this process must not look.

    `QWEN_RUNTIME_DIR` overrides it. Unset, a real `gbfleet` process reads `~/.qwen`,
    which is where Qwen Code writes `usage/` and `projects/`.

    Under pytest, with that variable unset, this returns None. The GRPH-982 fixture's
    session id is present in a developer's real `~/.qwen/usage/token-usage-2026-09.jsonl`
    (measured 2026-12-18). Reading it would turn that fixture's control — a stream rewritten
    to the requested model — into a substitution. A test that wants a ledger sets
    `QWEN_RUNTIME_DIR`. Production is not under pytest and still reads the home directory.
    """
    override = os.environ.get("QWEN_RUNTIME_DIR", "").strip()
    if override:
        return Path(override)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    return Path.home() / ".qwen"


def usage_directory() -> Path | None:
    """Where Qwen Code writes `token-usage-*.jsonl`, or None when this process must not look.

    The `usage/` child of `runtime_base()`.
    """
    base = runtime_base()
    return None if base is None else base / "usage"


def session_id_of(stdout: str) -> str:
    """The init event's `session_id`, or "". No session means the usage ledger is not consulted.

    Scanning the whole ledger for "whatever ran last" would attribute another session's model
    to this child. The stream and the usage file name the same session differently: the
    stream says `session_id`, the usage row says `sessionId`.
    """
    text = (stdout or "").strip()
    if not text.startswith("["):
        return ""
    try:
        events = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(events, list):
        return ""
    for event in events:
        if not isinstance(event, dict) or event.get("subtype") != "init":
            continue
        sid = event.get("session_id") or event.get("sessionId") or ""
        return str(sid).strip()
    return ""


def _load_row(line: str) -> dict | None:
    text = line.strip()
    if not text:
        return None
    try:
        row = json.loads(text)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _record_model(row: dict) -> str | None:
    """The model a usage row names, or None when the row does not say.

    Empty and `"unknown"` are the writer's own "I was not told" (qwen-code
    `tokenUsageService`). Treating either as a served model would store a name that
    never ran, which is the defect this reading exists to stop.
    """
    model = row.get("model")
    if not isinstance(model, str):
        return None
    model = model.strip()
    if not model or model.lower() == _ABSENT_MODEL:
        return None
    return model


def served_model_for_session(directory: Path | None, session_id: str) -> str | None:
    """The model the usage ledger recorded for `session_id`, or None.

    The last row for that session wins (a later timestamp, and a later line on a tie).
    None when there is no session, no directory, no matching row, or the winning row
    names no model. Never the model somebody asked for: a gap stays a gap.
    """
    session_id = (session_id or "").strip()
    if not session_id or directory is None or not directory.is_dir():
        return None
    best: tuple[str, int] | None = None
    best_model: str | None = None
    seq = 0
    for path in sorted(directory.glob("token-usage-*.jsonl")):
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                row = _load_row(line)
                if row is None or str(row.get("sessionId") or "").strip() != session_id:
                    continue
                seq += 1
                stamp = str(row.get("timestamp") or "")
                if best is not None and (stamp, seq) < best:
                    continue
                best = (stamp, seq)
                best_model = _record_model(row)
    return best_model if best is not None else None


def served_model_of(stdout: str) -> str | None:
    """The usage-ledger model for the session this stream's init event names."""
    return served_model_for_session(usage_directory(), session_id_of(stdout))


def _offsets(directory: Path) -> dict[Path, int]:
    if not directory.is_dir():
        return {}
    found: dict[Path, int] = {}
    for path in directory.glob("token-usage-*.jsonl"):
        try:
            found[path] = path.stat().st_size
        except OSError:
            continue
    return found


def _growth_text(path: Path, start: int) -> str:
    """Bytes appended after `start`. A snapshot that landed mid-line drops that fragment.

    A file that already ended on a newline starts the next record at `start` even though
    the new bytes do not begin with one. Skipping to the next newline in that case drops
    the only row the prompt wrote.
    """
    try:
        with path.open("rb") as handle:
            prev = b""
            if start:
                handle.seek(start - 1)
                prev = handle.read(1)
                handle.seek(start)
            chunk = handle.read()
    except OSError:
        return ""
    text = chunk.decode("utf-8", errors="replace")
    if start and prev not in (b"\n", b"") and text:
        newline = text.find("\n")
        text = "" if newline < 0 else text[newline + 1:]
    return text


def _last_in_growth(directory: Path, before: dict[Path, int], session_id: str = "") -> str | None:
    """The model appended after `before`. With a session id, only that session counts."""
    if not directory.is_dir():
        return None
    best: tuple[str, int] | None = None
    best_model: str | None = None
    seq = 0
    for path in sorted(directory.glob("token-usage-*.jsonl")):
        text = _growth_text(path, before.get(path, 0))
        for line in text.splitlines():
            row = _load_row(line)
            if row is None:
                continue
            if session_id and str(row.get("sessionId") or "").strip() != session_id:
                continue
            seq += 1
            stamp = str(row.get("timestamp") or "")
            if best is not None and (stamp, seq) < best:
                continue
            best = (stamp, seq)
            best_model = _record_model(row)
    return best_model if best is not None else None


def probe_served_model(binary: str, model: str, *, usage: Path | None = None,
                       timeout: float = PROBE_TIMEOUT) -> str | None:
    """Run one minimal prompt and return the model the usage ledger appended, or None.

    None is "the record could not be read": a timeout, a binary that would not start, a
    prompt that wrote no usage row. Callers must not treat that as the model they asked
    for. Rows already in the file before this prompt do not count — a byte offset, not a
    clock, so an old `qwen3.7-plus` cannot answer for a prompt that just ran.

    When `usage` is set, the child is given `QWEN_RUNTIME_DIR` pointing at its parent so a
    test double writes where this function reads. A real `qwen` ignores that variable and
    writes `~/.qwen/usage`, which is the directory used when `usage` is omitted.
    """
    directory = usage if usage is not None else usage_directory()
    if directory is None:
        return None
    before = _offsets(directory)
    env = None
    if usage is not None:
        env = os.environ.copy()
        env["QWEN_RUNTIME_DIR"] = str(Path(usage).parent)
    try:
        proc = subprocess.run(
            [str(binary), "-m", model, "-p", PROBE_PROMPT,
             "--approval-mode", "yolo", "-o", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    session = session_id_of(proc.stdout or "")
    return _last_in_growth(directory, before, session)


def project_key(worktree: str) -> str:
    """Qwen's directory name for a worktree, the `sanitizeCwd` it writes under `projects/`.

    Every character that is not ASCII `A-Z`, `a-z` or `0-9` becomes `-`. A dot does too,
    so `/Users/alex/.grok` is `-Users-alex--grok`. Windows lowercases the path first.
    The string the child was launched with, not a resolved symlink: Qwen keyed the
    directory on the cwd it was given.
    """
    text = str(worktree)
    if os.name == "nt":
        text = text.lower()
    return "".join(
        ch if ("0" <= ch <= "9" or "A" <= ch <= "Z" or "a" <= ch <= "z") else "-"
        for ch in text
    )


def _token_count(value: object) -> int | None:
    """An integer token count, or None. `True` is an `int` in Python and is not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _sessions_in_window(chats: Path, started: float, ended: float) -> list[str]:
    """Session ids whose chat file was written in `[started, ended]`, inclusive.

    A chat is `<sessionId>.jsonl`. Sidecars (`<sessionId>.ledger.jsonl`,
    `.prompt-time.json`) are not sessions: a stem that still contains a dot is one of
    those. Missing and unreadable files are not sessions either.
    """
    if started > ended or not chats.is_dir():
        return []
    found: list[str] = []
    try:
        names = list(chats.iterdir())
    except OSError:
        return []
    for path in names:
        name = path.name
        if not name.endswith(".jsonl"):
            continue
        stem = name[: -len(".jsonl")]
        if not stem or "." in stem:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if started <= mtime <= ended:
            found.append(stem)
    return found


def _sum_session(directory: Path, session_id: str) -> dict:
    """Sum every usage row for `session_id`. The latest timestamp names the model.

    `inputTokens` and `outputTokens` add. `cachedTokens` and `thoughtsTokens` do not:
    cached is a subset of input (measured, total = input + output). A session whose
    rows carry no integer counts is not a zero — the caller records nothing.
    """
    if not directory.is_dir():
        return {"reason": "ledger: no rows"}
    tokens_in = 0
    tokens_out = 0
    rows = 0
    best: tuple[str, int] | None = None
    best_model: str | None = None
    seq = 0
    for path in sorted(directory.glob("token-usage-*.jsonl")):
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                row = _load_row(line)
                if row is None or str(row.get("sessionId") or "").strip() != session_id:
                    continue
                seq += 1
                stamp = str(row.get("timestamp") or "")
                if best is None or (stamp, seq) >= best:
                    best = (stamp, seq)
                    best_model = _record_model(row)
                tin = _token_count(row.get("inputTokens"))
                tout = _token_count(row.get("outputTokens"))
                if tin is None and tout is None:
                    continue
                rows += 1
                tokens_in += tin or 0
                tokens_out += tout or 0
    if rows == 0:
        return {"reason": "ledger: no rows"}
    # bandit B105: the key `token_source` matches its password-name list. The value
    # names where the count was read.
    out: dict = {
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "token_source": "ledger",  # nosec B105 — a measurement label, not a password
    }
    if best_model:
        out["model"] = best_model
    return out


def ledger_usage(worktree: str, started: float, ended: float, *,
                 runtime: Path | None = None) -> dict:
    """The one session this worktree wrote during `[started, ended]`, summed, or a reason.

    Qwen writes a chat file at `projects/<sanitizeCwd(cwd)>/chats/<sessionId>.jsonl`
    while the child runs, and a usage row per call under `usage/token-usage-*.jsonl`.
    A killed `-o json` stream is empty; the ledger is not. Exactly one session in the
    window is summed into `tokens_in` / `tokens_out`, with `token_source` `ledger` and
    `model` when the latest row names one.

    Zero sessions answer `{"reason": "ledger: no session"}`. More than one answer
    `{"reason": "ledger: N sessions match"}`. Neither carries a count: guessing, or
    recording zero, would put a number where the truth is that the session could not
    be named. `runtime` defaults to `runtime_base()`; under pytest with
    `QWEN_RUNTIME_DIR` unset that is None and this answers `ledger: no session`
    without reading a developer's real `~/.qwen`.
    """
    base = runtime if runtime is not None else runtime_base()
    if base is None:
        return {"reason": "ledger: no session"}
    chats = base / "projects" / project_key(worktree) / "chats"
    sessions = list(dict.fromkeys(_sessions_in_window(chats, started, ended)))
    if not sessions:
        return {"reason": "ledger: no session"}
    if len(sessions) > 1:
        return {"reason": f"ledger: {len(sessions)} sessions match"}
    return _sum_session(base / "usage", sessions[0])


def _as_unix(value: object) -> float | None:
    """A unix timestamp from a number or an ISO-8601 string, or None when it is neither."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def load_attempt_lines(path: Path) -> list[dict]:
    """One JSON object per line. A blank line is skipped. A bad line is an error, not a skip."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc}") from exc
    out: list[dict] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"{path}:{number}: not JSON ({exc})") from exc
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{number}: expected an object")
        out.append(row)
    return out


def _attempt_label(attempt: dict) -> str:
    return str(attempt.get("enrolment_id") or attempt.get("id") or "?")


def backfill_qwen_attempts(attempts: list[dict], *, runtime: Path | None, post,
                           days: int = 7, now: float | None = None) -> int:
    """Fill unreported qwen-code attempts from the usage ledger, through `post`.

    `post` is `Graphban.post_attempt`. A unique session is posted with `tokens_in`,
    `tokens_out`, `token_source=ledger`, `backfill=true` so `reported_at` stays the
    original exit, and `served_model` when the ledger names one.
    Zero sessions or several are printed and not posted — a reason posted here would
    overwrite `exit_meaning` through the merge, and a zero would say the run was free.

    Returns 0 when the report printed, including the rows that could not be named.
    Returns 1 when a post did not land (`post` answered None). Returns 2 when `days`
    is below 1. An unreadable attempts list is the caller's, before this runs.
    """
    if days < 1:
        return 2
    clock = datetime.now(timezone.utc).timestamp() if now is None else now
    earliest = clock - days * 86400
    failed = False
    for attempt in attempts:
        if not isinstance(attempt, dict):
            continue
        label = _attempt_label(attempt)
        adapter = str(attempt.get("adapter") or "qwen-code").strip() or "qwen-code"
        if adapter != "qwen-code":
            print(f"skipped {label}: not qwen-code")
            continue
        ended = _as_unix(attempt.get("ended"))
        started = _as_unix(attempt.get("started"))
        if ended is None or started is None:
            print(f"could not {label}: no window")
            continue
        if ended < earliest:
            print(f"skipped {label}: outside the last {days} days")
            continue
        enrolment = str(attempt.get("enrolment_id") or "").strip()
        if not enrolment:
            print(f"could not {label}: no enrolment")
            continue
        worktree = str(attempt.get("worktree") or "").strip()
        if not worktree:
            print(f"could not {label}: no worktree")
            continue
        found = ledger_usage(worktree, started, ended, runtime=runtime)
        reason = found.get("reason")
        if reason or "tokens_in" not in found or "tokens_out" not in found:
            print(f"could not {label}: {reason or 'ledger: no session'}")
            continue
        payload: dict = {
            "enrolment_id": enrolment,
            "adapter": "qwen-code",
            "tokens_in": found["tokens_in"],
            "tokens_out": found["tokens_out"],
            "token_source": "ledger",  # nosec B105 — a measurement label, not a password
            # Days-later fill. The server leaves reported_at alone so the watcher's
            # 24h spend window does not absorb last week's tokens (GRPH-2715).
            "backfill": True,
        }
        model = found.get("model") or ""
        if model:
            payload["served_model"] = model
        if post(**payload) is None:
            print(f"could not {label}: the attempt post did not land")
            failed = True
            continue
        print(
            f"filled {enrolment}: tokens_in={found['tokens_in']} "
            f"tokens_out={found['tokens_out']} model={model or 'absent'} source=ledger"
        )
    return 1 if failed else 0
