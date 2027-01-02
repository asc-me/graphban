"""One module per vendor binary, each declaring exactly four things.

PRD-22 S2: argv construction, config format and where it is written, stdout parsing,
and exit-code semantics. Headless CLIs that agree on none of it.

**Selection is explicit, never inferred.** The spawn call names the vendor. There is no
scan of PATH for whichever agent CLI happens to be installed, because that produces a
fleet whose composition nobody chose — quietly defeating G5, the one thing the
supervisor is uniquely able to enforce. Resolving the NAMED vendor's binary on PATH is
a different act and is fine; `--binary` overrides it.

**A broken adapter fails at spawn, loudly.** The version is checked before a process
starts, and a mismatch refuses by name. The failure this exists to prevent is the child
that runs and never registers — the silent drop, indistinguishable from a slow start
until something puts a bound on it (`spawn.await_registration` is the other half).

**Versions do not share a scheme, which was measured rather than assumed:**

    claude        2.1.233 (Claude Code)          semver
    cursor-agent  2026.04.17-787b533             CalVer plus a git hash
    grok          grok 1.0.5 (5115b46bc909) [stable]
    codex         codex-cli 0.174.0

So there is no single semver comparison to make. What works for all three is the first
run of dotted numbers, compared as a tuple of ints: `2.1.233` -> (2, 1, 233) and
`2026.04.17` -> (2026, 4, 17). Both order correctly within their own scheme, which is
all a per-adapter range needs.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, fields as dc_fields
from typing import NamedTuple
from pathlib import Path
from typing import ClassVar

from .. import seat as seat_mod
from ..hostos import terminated_by_signal
from ..seat import Seat
from ..spawn import Launch, inherited_environment
from ..worktree import Worktree

_NUMERIC = re.compile(r"(\d+(?:\.\d+)*)")


class AdapterError(RuntimeError):
    """Base for every refusal that happens BEFORE a process starts."""


class UnknownAdapter(AdapterError):
    pass


class AdapterUnavailable(AdapterError):
    pass


class VersionUnsupported(AdapterError):
    """The binary's version is outside the adapter's range — or could not be read at all.

    `parsed` is what `parse_version` made of the version line: empty when the line held no
    dotted number. The two cases share this exception (both refuse to spawn), but only an
    empty `parsed` means the vendor's version FORMAT changed; a non-empty one is an install
    outside the range, a fact about the machine rather than the code (GRPH-2350).
    """

    def __init__(self, message: str, *, parsed: tuple[int, ...] = ()):
        super().__init__(message)
        self.parsed = parsed


class TuningUnsupported(AdapterError):
    """A knob this vendor does not have.

    Refused rather than ignored. Silently dropping `effort` on a vendor with no such flag
    would let a caller believe it asked for something it did not get — and the bill would
    arrive as if it had. An unsupported knob is a mistake worth one clear error, not a
    setting that quietly evaporates.
    """


class EntitlementUnsupported(AdapterError):
    """This adapter cannot select the handle of a stored entitlement.

    Refused rather than falling back to the default login: a second record that starts the
    same login the first one used is not a failover.
    """


class ModelUnsupported(AdapterError):
    """A model this vendor says it does not have.

    Separate from `AdapterUnavailable` because the binary is fine and the operator's
    mistake is one word. Raised BEFORE a process starts, for the reason the version check
    is: a model the vendor rejects produces a child that starts, fails, and never
    registers — indistinguishable from a broken adapter until `await_registration` gives
    up, and blamed on the wrong component in the meantime.
    """


def parse_version(text: str) -> tuple[int, ...]:
    """The first run of dotted numbers, as ints. Empty tuple when there is none."""
    match = _NUMERIC.search(text or "")
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


#: The longest `binary_version` the server stores (`FIELD_MAX` in backend/app/services/bench.py).
VERSION_MAX = 32


def fit_version(text: str, limit: int = VERSION_MAX) -> str:
    """`text` as a label the server will store: at most `limit` characters, still naming the release.

    A label that already fits is returned untouched, so existing grid keys do not move. A longer
    one (`grok 1.0.100 (a43f92cc35ed) [stable]`, GRPH-2276) loses whole trailing words until it
    fits; when even the leading words do not, the dotted release number stands alone. The same
    input always gives the same output, so every post from one run carries one label.
    """
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    words = text.split()
    while len(words) > 1 and len(" ".join(words)) > limit:
        words.pop()
    kept = " ".join(words)
    if len(kept) <= limit and parse_version(kept) == parse_version(text):
        return kept
    match = _NUMERIC.search(text)
    return (match.group(1) if match else text)[:limit]


def _fmt(version: tuple[int, ...]) -> str:
    return ".".join(str(p) for p in version) or "unknown"


@dataclass(frozen=True)
class Tuning:
    """Per-vendor knobs beyond the model. All optional, all empty by default.

    These are NOT uniform across vendors and deliberately are not pretended to be: only
    `claude` takes a fallback list, only `grok` takes a reasoning effort. An adapter
    declares which it accepts and `resolve` refuses the rest by name.

    Both exist because a spawned child is UNATTENDED. Nobody is there to notice an
    overloaded model and retry, or to raise the effort when an answer comes back thin.
    """

    #: claude: comma-separated models to try when the primary is overloaded.
    fallback_model: str = ""
    #: grok: `--reasoning-effort`, free-form (see `Grok.tuning_argv`).
    effort: str = ""
    #: gbagent: the turn budget (PRD-24 D6). One turn is 22-45s against a local model.
    turns: str = ""
    #: gbagent: the model's context window in tokens, which compaction takes 70% of (D7).
    #: No default anywhere: assume too large and a run dies of an overflow compaction could
    #: have prevented; too small and it compacts constantly and throws away the 262k that
    #: made a local model worth using.
    window: str = ""

    def named(self) -> set[str]:
        """Which knobs were actually asked for.

        Derived from the dataclass rather than listed again here. The list was written out
        twice when there were two fields, which is one place to forget a third — and
        forgetting means `resolve` stops refusing an unsupported knob and starts silently
        dropping it, which is the exact failure `TuningUnsupported` exists to prevent.
        """
        return {f.name for f in dc_fields(self) if getattr(self, f.name)}


@dataclass(frozen=True)
class Support:
    """The range an adapter was written against.

    `verified_against` is a version somebody actually RAN, or None. It is separate from
    the range on purpose: a declared range is a claim, and a claim nobody has exercised
    should not read the same as one that has. The support matrix prints both.
    """

    minimum: tuple[int, ...] = ()
    maximum: tuple[int, ...] | None = None
    verified_against: str | None = None
    #: An EXACT version, for an adapter whose binary ships in this same distribution.
    #:
    #: The range machinery exists because three vendors release on their own schedules and
    #: we find out afterwards. `gbagent` is the one adapter where that problem does not
    #: arise — it is the same wheel as the supervisor — so a range would be ceremony, and
    #: worse than ceremony: it would accept a `gbagent` from a DIFFERENT install, which is
    #: the only version mismatch that can actually happen here (PRD-24 D8).
    exact: tuple[int, ...] | None = None

    def permits(self, version: tuple[int, ...]) -> bool:
        if self.exact is not None:
            return version == self.exact
        if not version or version < self.minimum:
            return False
        return self.maximum is None or version < self.maximum

    def describe(self) -> str:
        if self.exact is not None:
            return f"exactly {_fmt(self.exact)}"
        upper = f" and below {_fmt(self.maximum)}" if self.maximum else " or newer"
        return f"{_fmt(self.minimum)}{upper}"


class Adapter:
    """What the supervisor needs to know about one vendor CLI."""

    name: ClassVar[str]
    binary: ClassVar[str]
    version_argv: ClassVar[tuple[str, ...]] = ("--version",)
    support: ClassVar[Support]
    #: Human-readable, and printed in the support matrix. Says what is odd about this
    #: vendor, because every one of them is odd in a different way.
    notes: ClassVar[str] = ""
    #: The company a capability row should record, when `name` is the binary rather
    #: than the company (GRPH-1090). Empty means `name` is already that spelling.
    #: `canonical_vendor` reads this. The backend holds the same map and cannot
    #: import this package (PRD-22 D-e).
    vendor: ClassVar[str] = ""
    #: Which `Tuning` fields this vendor actually has. Anything else is refused, never
    #: ignored — see `TuningUnsupported`.
    tuning: ClassVar[frozenset[str]] = frozenset()
    #: The language this vendor's seat file is written in. JSON for most; grok reads
    #: TOML and nothing else; dsh reads a Cordis YAML overlay. Declared beside `seat_path`
    #: because the two are one fact: WHERE the file goes and WHAT it is written in are
    #: both vendor trivia, and getting either wrong produces the same symptom — a child
    #: with no tools and no error (GRPH-575).
    seat_format: ClassVar[str] = seat_mod.JSON

    def company_of(self, model: str) -> str:
        """The company behind `model`, for a harness that fronts several (GRPH-3689).

        "" means the model does not decide it, and `vendor` is the answer.
        """
        return ""

    def model_argv(self, model: str) -> list[str]:
        """The flag this vendor spells `--model`, or nothing when none was named.

        Per-adapter for the same reason `seat_path` and `exit_meaning` are: three CLIs,
        three spellings (`--model`, `--model`, `-m`). Returning [] for an empty model is
        what keeps the default path byte-identical to not having this feature at all.

        The supervisor does NOT choose the value. PRD-22 §1 is explicit that it "does not
        choose models for subagents", and it could not if it wanted to — a seat's role is
        fixed server-side at mint and opaque until redeemed (D-j), so there is nothing
        locally to key a policy on. The caller names the model exactly as it names the
        vendor: "Named, never inferred".
        """
        return ["--model", model] if model else []

    def tuning_argv(self, tuning: "Tuning") -> list[str]:
        """Vendor flags for the knobs this adapter declares. Empty unless overridden."""
        return []

    def same_model(self, asked: str, answered: str) -> bool:
        """Is `answered` (from the vendor's result record) the model `asked` named?

        Equality by default. Overridden only where an alias was measured to come back under
        its wire name (claude, grok); see `adapters.same_model`.
        """
        return asked == answered

    def compared_version(self, reported: str) -> tuple[int, ...]:
        """The version `resolve` checks against `support`: the first dotted run, by default.

        Overridden only where a banner names another token as the CLI surface the adapter
        depends on — grok's `[unified]` channel, whose `public` version is that surface and
        whose leading build number is not (GRPH-2613).
        """
        return parse_version(reported)

    def compared_note(self, reported: str) -> str:
        """Which token of `reported` was compared, when that is not the obvious one. "" by default."""
        return ""

    def version_refusal(self, found: Path, reported: str, version: tuple[int, ...]) -> str:
        """The line `resolve` raises when `version` is outside `support` (GRPH-2549).

        Overridden where a banner carries more than one version (grok) or where the binary
        under this adapter's name can turn out to be a different product (cursor-agent), so
        the refusal names what was printed and what was compared rather than a bare number.
        `version` is `compared_version(reported)`: the first dotted run, except where an
        adapter names another token (grok's `[unified]` public version, GRPH-2613).
        """
        return (
            f"adapter {self.name!r}: {found} reports {reported!r} (parsed {_fmt(version)}), "
            f"and this adapter supports {self.support.describe()}. Refusing to spawn."
        )

    def stream_touched(self, text: str) -> list[str]:
        """Paths this vendor's stdout says the run wrote. Default: the stream is silent.

        Empty is "named no writes", not "safe to send []". Cursor is the one adapter
        that currently parses a stream (GRPH-215); git-diff remains ground truth and
        this is extra capture for write-tool events the diff might not have seen yet.
        """
        return []

    def debug_argv(self, path: Path) -> list[str]:
        """Flags that make this vendor write a debug log to `path`, or [] if it has none.

        **Empty means "this vendor cannot", and the caller must say so.** Measured per
        vendor rather than assumed, and the answers genuinely differ: `grok` and `claude`
        both take a debug file, `cursor-agent`'s `--help` has no debug or verbose flag at
        all, and first-party `gbagent` has none either. An operator who asks for `--debug`
        and silently gets nothing extra from half the fleet has been told the fleet is
        more observable than it is, which is worse than knowing it is not.

        The flags are placed by each adapter rather than appended by the caller, because
        two of these CLIs end their argv with a positional prompt and a flag after it
        would be read as part of the prompt.
        """
        return []

    def known_models(self, binary: Path) -> frozenset[str] | None:
        """What this binary says it can run, or None when it cannot be asked.

        **None and an empty set are different answers and must stay different.** `claude`
        has no listing flag at all, so nothing can be checked and a named model has to be
        passed through. `cursor-agent --list-models` answers "No models available for this
        account" for an account with no entitlements — which is not the same claim as
        "every model you could name is wrong", and refusing a spawn on it would break a
        working setup over an unrelated entitlement.

        So: None means "unchecked, passed through"; a non-empty set means "checked". The
        support matrix prints which, because an unvalidated pass-through must not read the
        same as a verified one.
        """
        return None

    def check_tuning(self, tuning: "Tuning") -> None:
        """Refuse a spawn missing an argument this adapter will not default (GRPH-813).

        Asked by the code about to start a process, never by `launch` — building a launch to
        inspect its argv is not a spawn, and a rule that fired on both could not tell them
        apart. Default: nothing is required.
        """
        return None

    #: True when `check_catalog` asks the binary, so drain startup resolves this adapter's
    #: cells (`startup_refusal`) rather than only checking their syntax (GRPH-2341).
    reads_catalog: ClassVar[bool] = False

    def check_catalog(self, binary: Path, model: str, tuning: "Tuning | None" = None) -> str:
        """The effort a cell will run at, or an `AdapterError` refusing it (GRPH-2341).

        Asked by `resolve` at every spawn, after the model listing. Default: nothing more to
        check, and the effort is whatever the cell named. `codex` overrides it to read its
        model catalog fresh and refuse a model or effort the catalog and the API do not both
        accept.
        """
        return (tuning or Tuning()).effort

    def account_limit(self, stdout: str, stderr: str) -> str:
        """What this vendor said about the ACCOUNT when the child died, or "" (GRPH-829).

        A child that exits before registering is reported as a broken adapter, and that is the
        right default. It is the wrong answer for one whole class: the vendor account is rate
        limited or out of quota, which is neither the adapter's fault nor fixable by looking
        at it. One measured wave ended `{"ok": false, "reason": "cap", "spawned": 6}` after
        three children died in under a second each with an EMPTY stderr tail — the cause was
        67 bytes on stdout saying the session limit was hit and when it resets. Reported as
        `adapter 'claude': child exited 1`, which sends the operator to the vendor CLI.

        **Both streams are offered**, because the observed message was on stdout and the
        registration failure only ever read stderr. The base class matches NOTHING: a
        heuristic that fired on the word "limit" would relabel real crashes as billing, which
        is the same misattribution pointing the other way. Each adapter names the strings it
        has actually been seen to print.

        The return value is what to tell the operator — ideally including the reset time, so
        the answer to "what now" is a clock rather than a shrug.
        """
        return ""

    def select_entitlement(self, launch: Launch, entitlement) -> Launch:
        """Return `launch` with this entitlement's handle selected, or refuse.

        The default refuses: an adapter with no way to select a handle must not start the
        default login in its place. A `local` record has no handle, so there is nothing to
        select and nothing to fall back from (GRPH-1372).
        """
        if entitlement.kind == "local":
            return launch
        raise EntitlementUnsupported(
            f"adapter {self.name!r} cannot select the handle of entitlement "
            f"{entitlement.name!r}; refusing rather than using the default login"
        )

    def spawn_blocked(self, binary: Path) -> str:
        """Why a spawn on this adapter would fail right now, or "" when nothing says it will.

        A DIFFERENT QUESTION FROM `known_models`, and the difference is the bug this exists
        for (GRPH-805). That method's None means "cannot be asked", and its docstring is right
        that refusing every model because we could not look would break a working setup. But
        "there is no endpoint to ask" is not "we could not ask" — it is a configuration the
        adapter can check, and one it will certainly refuse on. Collapsing the two made the
        cheap tier resolve, read `[PASS]` in doctor, and exit 78 on the first spawn.

        A green check on the broken thing is worse than no check, because it is what an
        operator relies on instead of trying it.

        Answered from configuration only. Reaching a network is `known_models`' job, and a
        precondition that needed the network could not distinguish "unset" from "down" — which
        is the distinction this is for.
        """
        return ""

    def seat_path(self, worktree: Path) -> Path:
        """Where this vendor's MCP config must be written.

        Inside the worktree only where the vendor forces it. Anything under the worktree
        is a live credential in the project directory and `worktree.SEAT_FILES` has to
        know about it, or salvage will commit it.
        """
        raise NotImplementedError

    def launch(
        self, seat: Seat, tree: Worktree, instruction_file: Path, binary: Path,
        model: str = "", tuning: "Tuning | None" = None, *,
        debug_file: Path | None = None,
    ) -> Launch:
        raise NotImplementedError

    #: GRPH-2447 (P125 Warm rework). True when this vendor can continue a session it
    #: reported: `session_facts` names the id at a child's exit and `resume` turns a fresh
    #: launch into one that continues it. False means a rework always starts a fresh child.
    resumes: ClassVar[bool] = False

    def resume(self, launch: Launch, session_id: str, cwd: Path) -> Launch | None:
        """`launch`, changed to continue `session_id` with `cwd` as its working root, or None.

        None is "start fresh", never an error: an adapter with no resume, or a launch whose
        argv this adapter no longer recognises, falls back to a fresh child, which costs only
        the warm context. The instruction still arrives the way `launch` delivers it — it is
        the session's next turn.
        """
        return None

    def holds_session(self, session_id: str, env: dict[str, str]) -> bool | None:
        """Is `session_id` stored on this host for a child started with `env`? (GRPH-3101)

        None is "cannot tell": this vendor's store is not known, or could not be read. The
        rework then resumes as it would have, and a session that is not there is the
        "session gone" exit. False is only for a store that was read and lacks it.
        """
        return None

    def context_full(self, stdout: str, stderr: str) -> str:
        """What this vendor's CLI said when its context was full, or "" (GRPH-2447).

        The adapter's OWN signal — an error or exit reason its CLI reports — read here and
        nowhere else: the drain computes no token heuristic. The base class matches NOTHING,
        for the reason `account_limit` gives: a guess that fired on the word "context" would
        throw away sessions that were fine. An adapter with no such signal relies on the
        resume cap. A non-empty answer makes the next rework a fresh child with the notes.

        GRPH-2450 (part 9): a module that overrides this names the EXACT signature it
        matches as its `CONTEXT_FULL`, measured off its CLI and pinned by
        `tests/test_warm_rework_signature.py`. Anything else a failed resume printed is
        "session gone" (`warm.resume_failed`), which starts a fresh child just the same.
        """
        return ""

    def exit_detail(self, code: int, stdout: str) -> str:
        """The CLI's OWN reason for a non-zero exit, read off what it printed, or "" (GRPH-2787).

        Appended to `exit_meaning` so the attempt row says whose failure the number was: a
        vendor CLI that exits 1 after its model API refused a request is not a build that
        failed. The base class reads nothing; an adapter overrides it only for an exit
        record its CLI is measured to print.
        """
        return ""

    def exit_meaning(self, code: int, stdout: str = "") -> str:
        """What a non-zero exit means for THIS vendor.

        Default: exit 0 is the normal end of a worker's life (D-c) and anything else is
        the adapter's business to explain. Vendors that overload specific codes say so,
        and an adapter whose exit code needs its printed record to say why reads `stdout`
        (GRPH-3721: OpenCode exits 1 when it cancels a request for input a headless run
        cannot answer, which is not a run that could not start).

        A status the OS imposed is reported as such rather than as a number the program
        chose. On Windows the graceful half of `stop()` is CTRL_BREAK, so a child that
        shut down exactly as asked reports `STATUS_CONTROL_C_EXIT` — 3221225786 — and
        printing that raw makes every clean stop look like a crash.
        """
        return default_exit_meaning(code)


def default_exit_meaning(code: int) -> str:
    """The Adapter default, callable when the child is not a named vendor (tests)."""
    if code == 0:
        return "finished"
    if terminated_by_signal(code):
        return f"stopped by signal ({code})"
    return f"exited {code}"


def reports_tokens(adapter: str) -> bool:
    """Does this vendor tell us what a run cost? (GRPH-834)

    ASKED BEFORE A BUDGET IS ACCEPTED, and that is the whole reason it exists as its own
    question. A token budget over an adapter that reports nothing is not a loose budget, it is
    a budget that can never be exceeded and therefore never fires — a control that reads as
    protection and is not, which is the shape this repository keeps finding. Refusing the flag
    up front costs the operator one sentence; accepting it costs them the belief that a wave
    was bounded when it was not.

    Derived from the adapter having a `result_facts` reader rather than from a separate
    declaration, so the two cannot drift: adding the reader is what makes a vendor reportable,
    and a flag saying otherwise would be a second source for one fact.

    Which vendors answer true is a statement about the vendors rather than about this
    package — a vendor is added to `result_facts` after its record has been measured, never
    on the strength of documentation. `docs/fleet-adapters.md` lists them.
    """
    impl = ADAPTERS.get(adapter)
    return impl is not None and getattr(impl, "result_facts", None) is not None


def result_facts(adapter: str, stdout: str) -> dict:
    """What a vendor's own result record says a run cost (PRD-38 D3).

    Vendors that print one get parsed; vendors that print nothing return {} and their token
    fields stay NULL in the ledger, which the page renders as "not reported". Guessing a
    shape here would put invented numbers in the one table whose purpose is to be checkable,
    so a vendor is added to this only after its record has been measured.
    """
    impl = ADAPTERS.get(adapter)
    reader = getattr(impl, "result_facts", None) if impl is not None else None
    if reader is None:
        return {}
    try:
        return reader(stdout) or {}
    except Exception:  # noqa: BLE001 — a vendor's malformed record is not this process's crash
        return {}


def refused_tools(adapter: str, stdout: str) -> list[str]:
    """The tool calls a vendor's own result record says were refused, named, in order.

    GRPH-3145. A headless child cannot ask anyone to approve a tool call, so a call that was
    not granted is refused and the run still exits 0 with a result. A watcher reads this at
    reap so that such a child is logged as refused, never as one that looked and found
    nothing. Like `result_facts`, a vendor is added only after its record was measured; one
    with no reader, or a record that could not be read, is [] — not known, which is not
    "nothing was refused".
    """
    impl = ADAPTERS.get(adapter)
    reader = getattr(impl, "refused_tools", None) if impl is not None else None
    if reader is None:
        return []
    try:
        return list(reader(stdout) or [])
    except Exception:  # noqa: BLE001 — a vendor's malformed record is not this process's crash
        return []


def session_facts(adapter: str, stdout: str) -> dict:
    """`{"session_id": ...}` when the adapter's CLI reported its own session, else {}.

    GRPH-2449 (P125 Warm rework): the supervisor posts this on the child's attempt record so
    a rework can resume that exact session, across drain restarts. Read by each adapter's own
    module (`session_facts`), from what its CLI printed; an adapter with none, or one whose
    sessions are not kept (codex runs `--ephemeral`), returns {} and its rework starts fresh.
    """
    impl = ADAPTERS.get(adapter)
    reader = getattr(impl, "session_facts", None) if impl is not None else None
    if reader is None:
        return {}
    try:
        found = reader(stdout) or {}
    except Exception:  # noqa: BLE001 — a vendor's malformed record is not this process's crash
        return {}
    sid = found.get("session_id")
    return {"session_id": sid.strip()} if isinstance(sid, str) and sid.strip() else {}


def supports_resume(adapter: str) -> bool:
    """Can a rework on this adapter resume the builder's own session? (GRPH-2447)"""
    impl = ADAPTERS.get(adapter.partition(":")[0]) if adapter else None
    return impl is not None and bool(getattr(impl, "resumes", False))


def stored_under(root: Path, pattern: str, session_id: str) -> bool | None:
    """Does `root` hold a path matching `pattern`, its `{id}` being `session_id`? (GRPH-3101)

    None when `root` cannot be listed. A `root` that does not exist holds nothing: the CLI
    creates it with its first session.
    """
    if not session_id or "/" in session_id or os.sep in session_id:
        return False
    try:
        with os.scandir(root):
            pass
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        return next(iter(root.glob(pattern.format(id=glob.escape(session_id)))), None) is not None
    except OSError:
        return None


def home_dir(env: dict[str, str], variable: str, default: str) -> Path:
    """The CLI's state directory for a child with `env`: `variable`, else `~/<default>`."""
    named = (env.get(variable) or "").strip()
    if named:
        return Path(named)
    home = (env.get("HOME") or "").strip()
    return (Path(home) if home else Path.home()) / default


def holds_session(launch: Launch, session_id: str) -> bool | None:
    """Is `session_id` stored on this host where `launch`'s child would look? (GRPH-3101)

    None when the adapter cannot tell, an adapter whose check raised included.
    """
    impl = ADAPTERS.get(launch.adapter.partition(":")[0]) if launch.adapter else None
    if impl is None:
        return None
    try:
        return impl.holds_session(session_id, inherited_environment(launch))
    except Exception:  # noqa: BLE001 — a store that cannot be read is "cannot tell"
        return None


def resume_launch(adapter: str, launch: Launch, session_id: str, cwd: Path) -> Launch | None:
    """`launch` changed to continue `session_id`, or None to start fresh (GRPH-2447).

    None for an adapter without resume, an empty session id, and an adapter whose `resume`
    raised: a launch built on a guess would write to nobody's session, or to the wrong one.
    """
    if not session_id or not supports_resume(adapter):
        return None
    try:
        return ADAPTERS[adapter.partition(":")[0]].resume(launch, session_id, Path(cwd))
    except Exception:  # noqa: BLE001 — an adapter that cannot resume starts fresh
        return None


def context_full(adapter: str, stdout: str, stderr: str = "") -> str:
    """What `adapter`'s CLI said when its context was full, or "" (GRPH-2447).

    "" for an unknown adapter, one with no such signal, and a reader that raised.
    """
    impl = ADAPTERS.get(adapter.partition(":")[0]) if adapter else None
    reader = getattr(impl, "context_full", None) if impl is not None else None
    if reader is None:
        return ""
    try:
        said = reader(stdout or "", stderr or "")
    except Exception:  # noqa: BLE001 — a vendor's malformed output is not this process's crash
        return ""
    return said.strip() if isinstance(said, str) else ""


_API_ERROR = "[API Error:"


def _api_error_line(value) -> str:
    """The first line of `value` when that line is a vendor API error, else ""."""
    if not isinstance(value, str) or not value.strip():
        return ""
    line = value.strip().splitlines()[0].strip()
    return line if line.startswith(_API_ERROR) else ""


def _event_api_error(event) -> str:
    """An assistant text or `result` on one stream event that starts `[API Error:`."""
    if not isinstance(event, dict):
        return ""
    said = _api_error_line(event.get("result"))
    if said:
        return said
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else message
    if isinstance(content, str):
        return _api_error_line(content)
    if isinstance(content, list):
        for part in content:
            text = part.get("text") if isinstance(part, dict) else part
            said = _api_error_line(text)
            if said:
                return said
    return ""


def vendor_api_error(stdout: str) -> str:
    """The vendor's `[API Error:` line from a child's stdout, or "".

    qwen-code prints this and exits 0 (GRPH-2629). Two layouts, both measured: `-o json`
    is one JSON array of events, and stream-json is one event per line. The line is an
    assistant text or a `result` that starts `[API Error:`. A bare line of that shape
    (what `qwen -p` printed when the account lost model access) counts too.

    Stderr is not consulted. This vendor's stderr is the headless `--yolo` warning, and
    reading it is how a 403 was reported as that warning.
    """
    import json as _json

    text = stdout or ""
    stripped = text.strip()
    if not stripped:
        return ""
    if stripped.startswith("["):
        try:
            events = _json.loads(stripped)
        except ValueError:
            events = None
        if isinstance(events, list):
            for event in events:
                said = _event_api_error(event)
                if said:
                    return said
            return ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        said = _api_error_line(line)
        if said:
            return said
        if not line.startswith("{"):
            continue
        try:
            event = _json.loads(line)
        except ValueError:
            continue
        said = _event_api_error(event)
        if said:
            return said
    return ""


def result_record(stdout: str, kinds: tuple[str, ...] = ("result",)) -> dict | None:
    """The `{"type": "result", ...}` object a `--output-format json` run prints at exit.

    Claude Code and grok print the same shape (GRPH-2308) with different layout: claude puts
    the whole object on ONE line, grok pretty-prints it over many. Anything else on stdout
    (a session-limit line printed before the record) is skipped rather than fatal; a stream
    with no complete record — a child killed mid-write, or one that never reached the
    model — is None.

    `kinds` widens the `type` that counts. grok's json run that FAILS prints
    `{"type": "error", ...}` in place of the result, and on 1.0.116 that object still
    carries `usage` (GRPH-2787); its reader asks for `("result", "error")`. The default is
    the result alone, so no other caller reads an error object as a finished run.
    """
    found = result_record_span(stdout, kinds)
    return found[0] if found else None


def result_record_span(stdout: str,
                       kinds: tuple[str, ...] = ("result",)) -> tuple[dict, int, int] | None:
    """`(record, first, last)`: the result record and the stdout line range it spans.

    Scanned from the end, since the record that counts is the one printed at exit. Two
    layouts are recognised, and only those two: a record on ONE line (claude) and a record
    pretty-printed from a line that is exactly `{` (grok), whose object is decoded forward
    with `raw_decode` from that line. `first`/`last` index `stdout.splitlines()`,
    inclusive, so a caller can read the lines printed beside the record (the
    never-registered diagnostics).

    LINEAR in the stream, and that is a requirement, not a nicety: `spawn.readable_stdout`
    calls this on EVERY adapter's stdout when a child exits unregistered, and a stream-json
    vendor (qwen-code, agy, gbagent) prints thousands of `{...}` lines with no result
    record among them. Each line is parsed once on its own; a multi-line decode starts only
    at a bare `{` line, which nested pretty-printed objects never are (they are indented).
    """
    import json as _json

    text = stdout or ""
    lines = text.splitlines()
    if not text.strip():
        return None
    decoder = _json.JSONDecoder()
    offsets: list[int] | None = None
    for first in reversed(range(len(lines))):
        line = lines[first]
        if not line.startswith("{"):
            continue
        if line.rstrip() == "{":
            if offsets is None:
                offsets, pos = [], 0
                body = "\n".join(lines)
                for each in lines:
                    offsets.append(pos)
                    pos += len(each) + 1
            try:
                record, end = decoder.raw_decode(body, offsets[first])
            except ValueError:
                continue
            last = body.count("\n", offsets[first], end)
            if isinstance(record, dict) and record.get("type") in kinds:
                return record, first, first + last
            continue
        if not line.rstrip().endswith("}"):
            continue
        try:
            record = _json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") in kinds:
            return record, first, first
    return None


def usage_facts(record: dict | None) -> dict:
    """`tokens_in`, `tokens_out`, `turns_used` and `model` from a claude/grok result record.

    `tokens_in` is EVERY input token the run sent, cached or not: `input_tokens` +
    `cache_creation_input_tokens` + `cache_read_input_tokens`. Both vendors count the three
    apart — measured, claude's 1-word answer was `input_tokens: 2` beside 35,999 cache-write
    tokens, and grok's `total_tokens` equals input + cache_read + output. Reporting
    `input_tokens` alone would make a cap over a claude child read 2 while it spent 36,005.

    `model` is the one that ANSWERED: the `modelUsage` key that produced the most output.
    A run can call more than one (a cheap model for a side task), and the one that wrote
    the answer is the one the attempt is about.

    No `usage`, or a non-numeric count, is `{}` — never zeros. "Not reported" and "used
    nothing" are different facts, and the ledger renders the first as NULL.
    """
    if not isinstance(record, dict):
        return {}
    usage = record.get("usage")
    if not isinstance(usage, dict):
        return {}
    tin, tout = usage.get("input_tokens"), usage.get("output_tokens")
    if not isinstance(tin, int) or not isinstance(tout, int):
        return {}
    cached = sum(v for k in ("cache_creation_input_tokens", "cache_read_input_tokens")
                 if isinstance(v := usage.get(k), int))
    out: dict = {"tokens_in": tin + cached, "tokens_out": tout}
    if isinstance(record.get("num_turns"), int):
        out["turns_used"] = record["num_turns"]
    models = record.get("modelUsage")
    if isinstance(models, dict) and models:
        def produced(item):
            stats = item[1] if isinstance(item[1], dict) else {}
            n = stats.get("outputTokens")
            return n if isinstance(n, int) else -1
        name, stats = max(models.items(), key=produced)
        canonical = stats.get("canonicalModel") if isinstance(stats, dict) else None
        out["model"] = str(canonical or name)
    return out


def same_model(adapter: str, asked: str | None, answered: str | None) -> bool:
    """Does the model that answered satisfy the one that was asked for? (GRPH-2308)

    Equality for every vendor except where the CLI is measured to resolve a short name to a
    longer wire name: `claude --model sonnet` answers as `claude-sonnet-5-5`, and grok's
    `grok-4.7` answers as `grok-4.7-build`. Without this every claude child asked for an
    alias would be reported as a substitution — a finding manufactured from a spelling.
    """
    impl = ADAPTERS.get(adapter)
    asked, answered = str(asked or ""), str(answered or "")
    if impl is not None:
        return impl.same_model(asked, answered)
    return asked == answered


def explain_exit(adapter: str, code: int | None, stdout: str = "") -> str | None:
    """What the supervisor records: the vendor's words, not the raw status.

    `stdout` is the child's printed record, for an adapter whose exit code means one thing
    with one error event and another with a different one (GRPH-3721).
    """
    if code is None:
        return None
    impl = ADAPTERS.get(adapter)
    if impl is not None:
        return impl.exit_meaning(code, stdout)
    return default_exit_meaning(code)


def exit_detail(adapter: str, code: int | None, stdout: str) -> str:
    """`adapter`'s own words for why its CLI exited `code`, or "" (GRPH-2787).

    "" for exit 0, an unknown adapter, and a reader that raised: a vendor's malformed
    record is not this process's crash, and a guess is not the CLI's words.
    """
    if not code:
        return ""
    impl = ADAPTERS.get(adapter)
    if impl is None:
        return ""
    try:
        return str(impl.exit_detail(code, stdout) or "")
    except Exception:  # noqa: BLE001 — a vendor's malformed record is not this process's crash
        return ""


def _run_version(binary: Path, argv: tuple[str, ...]) -> str:
    try:
        proc = subprocess.run(
            [str(binary), *argv], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AdapterUnavailable(f"{binary}: could not run {' '.join(argv)}: {exc}") from exc
    return (proc.stdout or proc.stderr or "").strip()


class Resolved(NamedTuple):
    """A vendor, the binary that answered, and what it said its version was.

    The version string is carried rather than discarded because S6 puts it in every
    child's record: "adapter and resolved binary version" is the first line of the
    observability field list. A record naming the adapter but not the build is one that
    cannot answer "did this start failing when they shipped 2.2?".
    """

    adapter: "Adapter"
    binary: Path
    version: str
    #: Which token of the banner the range check compared, when it was not the first dotted
    #: run (`adapter.compared_note`). The `version` label is fitted to 32 characters and can
    #: lose that token, so it is carried whole for the doctor (GRPH-2613).
    compared: str = ""


def resolve(
    name: str, *, binary: str | Path | None = None, model: str = "",
    tuning: "Tuning | None" = None,
) -> Resolved:
    """Find the NAMED vendor's binary and refuse if its version is out of range.

    Refusing here rather than after launch is the whole point: a version mismatch that
    surfaces as a child which starts, misbehaves and never registers costs a
    registration window and blames the wrong thing.
    """
    adapter = ADAPTERS.get(name)
    if adapter is None:
        raise UnknownAdapter(
            f"no adapter named {name!r}. Known: {', '.join(sorted(ADAPTERS))}. "
            "The vendor is named, never inferred — a fleet assembled from whatever "
            "happens to be on PATH is a fleet whose composition nobody chose."
        )

    found = Path(binary) if binary else (
        Path(p) if (p := shutil.which(adapter.binary)) else None
    )
    if found is None or not found.exists():
        raise AdapterUnavailable(
            f"adapter {name!r} needs {adapter.binary!r}, which is not on PATH. "
            "Install it, or pass --binary."
        )

    reported = _run_version(found, adapter.version_argv)
    version = adapter.compared_version(reported)
    if not adapter.support.permits(version):
        raise VersionUnsupported(adapter.version_refusal(found, reported, version), parsed=version)

    asked = (tuning or Tuning()).named()
    if unsupported := asked - adapter.tuning:
        raise TuningUnsupported(
            f"adapter {name!r} has no {', '.join(sorted(unsupported))}. "
            f"It accepts: {', '.join(sorted(adapter.tuning)) or 'no tuning knobs'}. "
            "Refusing rather than ignoring it, so a caller cannot believe it asked for "
            "something it did not get."
        )

    if model:
        check_model(name, adapter, found, model)
    # GRPH-2341: read fresh at every spawn, never cached, so a catalog that dropped an effort
    # since drain startup refuses here instead of starting a child that fails its first turn.
    adapter.check_catalog(found, model, tuning)

    # Fitted once here, so the attempts the supervisor stamps and the bench posts agree (GRPH-2276).
    return Resolved(adapter=adapter, binary=found, version=fit_version(reported),
                    compared=adapter.compared_note(reported))


def check_model(name: str, adapter: "Adapter", found: Path, model: str) -> None:
    """Refuse `model` when `found` lists its models and does not list this one.

    The one place the "does not list a model named" refusal is made: `resolve` calls it before
    a spawn, and the bench plan calls it through `model_refusal` to skip a pair that could never
    run (GRPH-2278), so the two cannot disagree.
    """
    known = adapter.known_models(found)
    # `known` is None when the vendor cannot be asked, and that is NOT the same as an
    # empty set — see `known_models`. Only a non-empty listing can refuse anything.
    if known and model not in known:
        raise ModelUnsupported(
            f"adapter {name!r}: {found} does not list a model named {model!r}. "
            f"It offers: {', '.join(sorted(known))}. Refusing to spawn, because a "
            "model the vendor rejects costs a registration window and reads as a "
            "broken adapter rather than as a typo."
        )


def startup_refusal(name: str, model: str, effort: str,
                    binary: str | Path | None = None) -> str | None:
    """Why a cell on an adapter that reads its catalog cannot run, checked at drain startup.

    None for an adapter that does not read one (`reads_catalog`), whose cells keep the
    syntax-only check. For one that does, the cell is resolved exactly as a spawn resolves it,
    so startup and spawn refuse on the same grounds (GRPH-2341).
    """
    adapter = ADAPTERS.get(name)
    if adapter is None or not adapter.reads_catalog:
        return None
    try:
        resolve(name, binary=binary, model=model, tuning=Tuning(effort=effort))
    except AdapterError as exc:
        return str(exc)
    return None


def model_refusal(name: str, model: str) -> str | None:
    """`check_model`'s refusal for `model` on the named adapter's binary, else None.

    None too when the adapter is unknown, its binary is not on PATH, or its listing could not
    be run: those are other checks' reasons (doctor's), and a model that could not be looked up
    is not refused on that ground.
    """
    adapter = ADAPTERS.get(name)
    where = shutil.which(adapter.binary) if adapter is not None and model else None
    if where is None:
        return None
    try:
        check_model(name, adapter, Path(where), model)
    except ModelUnsupported as exc:
        return str(exc)
    except AdapterError:
        return None
    return None


def model_listing(harness: str) -> tuple[str, frozenset[str] | None] | None:
    """(binary version, what the harness lists) for the box's inventory (GRPH-2279).

    The listing is None when the harness cannot be asked and an empty set when it was asked and
    listed nothing; the two are never merged. None overall when the harness cannot be resolved
    here, which is the doctor's business and reports nothing.
    """
    try:
        found = resolve(harness)
    except AdapterError:
        return None
    try:
        listing = found.adapter.known_models(found.binary)
    except Exception:  # noqa: BLE001 - a harness that fails when asked is one that cannot be asked
        listing = None
    return found.version, listing


from .agy import Agy  # noqa: E402
from .claude import ClaudeCode  # noqa: E402
from .codex import Codex  # noqa: E402
from .cursor import CursorAgent  # noqa: E402
from .dsh import Dsh  # noqa: E402
from .gbagent import GbAgent  # noqa: E402
from .grok import Grok  # noqa: E402
from .opencode import OpenCode  # noqa: E402
from .qwen_code import QwenCode  # noqa: E402

#: Only vendors whose flags and version strings were read off a real binary. A fabricated
#: adapter fails as a child that starts and never registers, which costs a registration
#: window and blames the vendor for the supervisor's mistake. `codex` joined once its binary
#: was run (GRPH-2324); until then it was refused by name.
#: `gbagent` is the first-party one (PRD-24 D8). It is in this list on the same terms as
#: the rest and gets no special handling anywhere in `resolve` — G4 says deleting it must
#: change nothing about how the fleet is arbitrated.
ADAPTERS: dict[str, Adapter] = {
    a.name: a for a in (
        Agy(), ClaudeCode(), Codex(), CursorAgent(), Dsh(), GbAgent(), Grok(), OpenCode(),
        QwenCode(),
    )
}


def _company_by_alias() -> dict[str, str]:
    """Adapter name and company spelling → the company spelling each adapter declares."""
    aliases: dict[str, str] = {}
    for adapter in ADAPTERS.values():
        company = getattr(adapter, "vendor", None)
        if not isinstance(company, str) or not company.strip():
            continue
        company = company.strip()
        aliases[str(adapter.name).strip().lower()] = company
        aliases[company.lower()] = company
    return aliases


_COMPANY_BY_ALIAS = _company_by_alias()


#: agy's packaged model ids (GRPH-2295). agy 1.5.25 lists only
#: `gemini-4-hydrogen-{low,medium,high,xhigh}` and the matrix names two of them,
#: so a child that declares the model id as its vendor is Google. Only this
#: family is folded: `gemini-` alone has not been seen as a vendor string.
_GOOGLE_MODEL_PREFIXES = ("gemini-4-hydrogen-",)


def canonical_vendor(name: str) -> str:
    """One spelling per company (GRPH-1090; the grok half was GRPH-1120).

    The matrix row says the company (`Adapter.vendor`). A child that copies
    `Adapter.name`, or a grok model id `known_models` returns (`grok-4.5`,
    `grok-4.7`), writes the other spelling. They are one company. The company
    spelling is kept because that is what the matrix and measured cells are
    already keyed by. Anything else is returned as given — a vendor this
    function has not seen as an adapter name or its company is not a guess.
    A model id is not an alias except the grok prefix, which was measured,
    and agy's `gemini-4-hydrogen-` family the matrix names (GRPH-2295).

    The backend holds the same map in `app.services.fleet.canonical_vendor`
    and cannot import this package (PRD-22 D-e). Registration there stores
    only the grok fold (`recorded_vendor`): other adapter names are the key
    harness cards join on, and writing this fold onto those rows empties them.
    """
    if not isinstance(name, str):
        return name
    key = name.strip().lower()
    if not key:
        return name
    if key.startswith("grok-"):
        return _COMPANY_BY_ALIAS.get("grok", "xai")
    if key.startswith(_GOOGLE_MODEL_PREFIXES):
        return _COMPANY_BY_ALIAS.get("agy", "google")
    company = _COMPANY_BY_ALIAS.get(key)
    return company if company is not None else name


def model_company(harness: str, model: str) -> str:
    """The company `harness` running `model` declares, or "" when the harness decides it."""
    # A stand-in adapter without the method decides nothing from the model.
    company_of = getattr(ADAPTERS.get(harness), "company_of", None)
    return company_of(model) if company_of is not None and model else ""


def checked_tuning(adapter: "str | Adapter | None", tuning: "Tuning") -> "Tuning":
    """The tuning, once the adapter has agreed it can spawn with it (GRPH-813, GRPH-831).

    Here, next to `ADAPTERS`, rather than in `mcp.py` where it started. Its docstring there
    said it lived outside each call site "so a new spawn path cannot forget to ask", and the
    CLI path — which is the one `up` and `until` take — never asked: `make_adapter_factory`
    calls `adapter.launch` directly, so a gbagent spawn missing `--turns` still died as
    `child exited 2 before registering` followed by a raw argparse usage dump. A comment
    claiming a property is not the property.

    Takes a name or an adapter, because the two callers hold different things: the MCP tool
    has a string from its arguments, and the CLI has the object it just resolved. An unknown
    NAME passes through — resolving adapters is `resolve`'s job and it reports an unknown one
    far better than a lookup miss here would.
    """
    known = ADAPTERS.get(adapter) if isinstance(adapter, str) else adapter
    if known is not None:
        known.check_tuning(tuning)
    return tuning

__all__ = [
    "ADAPTERS", "Adapter", "AdapterError", "AdapterUnavailable", "Resolved", "Support",
    "UnknownAdapter", "VersionUnsupported", "canonical_vendor", "checked_tuning", "model_company",
    "default_exit_meaning", "explain_exit", "fit_version", "parse_version", "reports_tokens", "resolve",
    "session_facts",
    "exit_detail",
    "supports_resume",
    "resume_launch",
    "context_full",
    "result_record", "result_record_span", "same_model", "usage_facts",
    "vendor_api_error",
]
