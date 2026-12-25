"""What is wrong before a single child is spawned.

GRPH-599. `up` and `stdio` both begin by creating worktrees and spending money, and
every trap found while porting this to Windows is one an operator meets on their first
run — several of them silently, or attributed to the wrong component. A repo that
commits `.grok/config.toml` refuses at worktree creation; a rejected api key arrives
mid-wave looking like a partition; an adapter that cannot honour `--debug` says so after
it has already spawned.

None of those needs a child running to be answerable, except two. `gbfleet doctor
--adapter qwen-code --model <m>` runs a single minimal prompt and reads the model
Qwen Code recorded for it (GRPH-2662). `gbfleet doctor --adapter grok` makes one
harmless MCP call (`ping`) and fails with grok's own permission sentence when the
call is refused (GRPH-2732). Every other check still spawns nothing.

**Three outcomes, not two.** A check that could not run reports `UNKNOWN` with the
reason, and `UNKNOWN` is neither counted as success nor left out of the summary. Two
outcomes would force every unanswerable question into one of the answers, and this
whole port has been a catalogue of what that costs: a skip that reads as verified, an
absent file that reads as a clean tree, a `0o600` that means nothing on the platform it
was printed on.

Nothing here mints a seat. The supervisor may not (PRD-22 §4), and a diagnostic that
quietly acquired one would be the authority model leaking out through the back.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import __version__, headroom, hostos, server_compat, source_commit
from . import service as service_mod
from .adapters import ADAPTERS, AdapterError, resolve
from .adapters.grok import McpProbe, probe_grok_mcp_call
from .adapters.qwen_code import FREE_SIGN_IN_CAUSE, probe_served_model
from .client import Graphban, ServerUnreachable
from .lock import RepoLocked, probe
from .seat import codes_from_text, parse_seat_line
from .state import NotARepository, UnsupportedPlatform, repo_root, state_root
from .worktree import SEAT_FILES, _tracked_at, needs_workflow_scope

PASS = "PASS"  # nosec B105 — a check verdict, not a password
FAIL = "FAIL"
UNKNOWN = "UNKNOWN"

#: The floor the package declares. Named here so the check reports the same number the
#: install would have refused on, rather than a second opinion about it.
MINIMUM_PYTHON = (3, 12)


@dataclass
class Finding:
    name: str
    status: str
    detail: str = ""
    remedy: str = ""

    def line(self) -> str:
        out = f"  [{self.status:7}] {self.name}"
        if self.detail:
            out += f" — {self.detail}"
        return out


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str = "", remedy: str = "") -> Finding:
        found = Finding(name, status, detail, remedy)
        self.findings.append(found)
        return found

    @property
    def failed(self) -> list[Finding]:
        return [f for f in self.findings if f.status == FAIL]

    @property
    def unknown(self) -> list[Finding]:
        return [f for f in self.findings if f.status == UNKNOWN]

    @property
    def ok(self) -> bool:
        """FAIL is the only thing that stops a run.

        `UNKNOWN` deliberately does not: refusing to start because a check could not be
        made would ground the fleet on a slow network or an unreadable temp directory.
        It is printed loudly instead, and the caller decides.
        """
        return not self.failed

    def render(self, out) -> None:
        for finding in self.findings:
            print(finding.line(), file=out)
            if finding.remedy and finding.status != PASS:
                print(f"            {finding.remedy}", file=out)
        print("", file=out)
        counts = (
            f"{len(self.findings) - len(self.failed) - len(self.unknown)} ok, "
            f"{len(self.failed)} failed, {len(self.unknown)} unknown"
        )
        print(f"  {counts}", file=out)
        if self.unknown:
            # Said separately because a summary line that reads "0 failed" while three
            # questions went unanswered is the shape this module exists to avoid.
            print(
                "  unknown is not ok: these were not checked, not checked and found fine",
                file=out,
            )


def check_host(report: Report) -> None:
    version = ".".join(str(p) for p in sys.version_info[:3])
    if os.name not in ("posix", "nt"):
        report.add("host platform", FAIL, f"os.name={os.name!r}",
                   "gbfleet implements POSIX and Windows only; see hostos.py")
    else:
        report.add("host platform", PASS, f"{platform.system()} ({os.name})")

    if sys.version_info[:2] < MINIMUM_PYTHON:
        wanted = ".".join(str(p) for p in MINIMUM_PYTHON)
        report.add("python version", FAIL, f"{version}, needs >= {wanted}",
                   f"install Python {wanted} and reinstall gbfleet into it")
    else:
        report.add("python version", PASS, version)


#: Environment names under which a claude child can authenticate without the Keychain.
#: Presence is all that is read; the values are never printed.
CLAUDE_TOKEN_ENVS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")

#: What each vendor does at startup OUTSIDE the worktree, measured under
#: `grok --sandbox workspace` on 2026-09-10 (GRPH-838). Absent here means not measured.
SANDBOX_STARTUP_WRITES = {
    "qwen-code": "chmod ~/.qwen/extension-store/staging",
    "cursor-agent": "mkdir ~/.cursor/projects/<worktree slug>",
}


def check_sandbox(report: Report, adapter: str = "") -> None:
    """GRPH-838: the parent's kernel sandbox is every child's sandbox.

    A Grok session running `[sandbox] profile = "workspace"` hands that Seatbelt profile to
    `gbfleet mcp` and on to every vendor it spawns. Four children died at exit 1 before
    registering, each with a different vendor's symptom in stderr, and the common cause was
    in none of them. This asks the kernel directly, and says per vendor what the answer means
    — because "sandboxed" is a PASS for one vendor, a FAIL for three, and a question for the
    rest. Vendors measured under a sandbox get a verdict; the others get UNKNOWN, which is
    not the same as clean.
    """
    answer = hostos.sandboxed()
    name = "kernel sandbox"
    if answer is None:
        report.add(name, UNKNOWN, f"no way to ask on {platform.system()}",
                   "a child inherits any sandbox this process runs under; a child that exits 1 "
                   "before registering with EPERM outside the worktree is the symptom")
        return
    if not answer:
        report.add(name, PASS, "none")
        return
    home = Path.home()
    recipe = (
        "keep the sandbox and grant the vendor's home — a Grok custom profile with "
        f'extends = "workspace" and read_write = ["{home / ".qwen"}", "{home / ".cursor"}"] '
        "(absolute paths) — or run the parent with its sandbox off"
    )
    if adapter == "grok":
        report.add(name, PASS,
                   "inherited from the parent; the grok child is launched --sandbox off so it "
                   "does not re-apply the profile inside this one, and runs inside it")
    elif adapter == "claude":
        if any(os.environ.get(k) for k in CLAUDE_TOKEN_ENVS):
            report.add(name, PASS,
                       "inherited from the parent; the claude child has a token in its "
                       "environment, which is the one login a sandbox cannot hide")
        else:
            report.add(name, FAIL,
                       "inherited from the parent; a claude child cannot reach the Keychain "
                       "and reads 'Not logged in' even on a machine that is logged in, and no "
                       "path grant restores it",
                       "run the parent with its sandbox off, or give the child "
                       f"{' or '.join(CLAUDE_TOKEN_ENVS)} in its environment")
    elif adapter in SANDBOX_STARTUP_WRITES:
        report.add(name, FAIL,
                   f"inherited from the parent; a {adapter} child dies at startup on "
                   f"`{SANDBOX_STARTUP_WRITES[adapter]}` (EPERM) unless that directory is "
                   "writable from inside", recipe)
    elif adapter:
        report.add(name, UNKNOWN,
                   f"inherited from the parent, and {adapter} has not been measured under one",
                   "if the child exits 1 before registering, its stderr tail names the path "
                   "it could not write; grant it or run the parent with its sandbox off")
    else:
        report.add(name, UNKNOWN,
                   "inherited from the parent; what that does to a child depends on the vendor",
                   "pass --adapter for the verdict on the one you intend to run")


def check_memory(report: Report, per_child: int = headroom.DEFAULT_CHILD_MEMORY) -> None:
    """How many children this machine has room for right now (GRPH-842).

    Here because it is the limit an operator is least able to see and most likely to hit.
    The failure it explains looked like a fleet bug: a wave stopped mid-run with
    "the system is running low on memory", the supervisor gone and its children with it,
    and nothing anywhere saying the box was full.

    UNKNOWN when the host cannot be asked, and `Report.ok` deliberately does not fail on
    it — the gate does not bind on an unmeasured host either, so grounding the fleet here
    would be a stricter rule than the one actually enforced.

    Never FAIL. A full machine is a state the operator can fix in ten seconds and the
    fleet still runs one child on it; refusing to start would turn a slow wave into no
    wave. The gate handles it at spawn time and this says so in advance.
    """
    available = hostos.available_memory()
    name = "memory headroom"
    if available is None:
        report.add(name, UNKNOWN, f"no way to ask on {platform.system()}",
                   "the spawn-time gate does not bind on this host; watch max-workers "
                   "yourself, or the OS will pick which process dies")
        return
    fits = headroom.fits(available, per_child)
    detail = (
        f"{headroom.gigabytes(available)} available, "
        f"{headroom.gigabytes(headroom.RESERVE)} reserved, "
        f"{headroom.gigabytes(per_child)} per child: room for {fits}"
    )
    if fits:
        report.add(name, PASS, detail)
    else:
        # PASS is wrong and FAIL is wrong. The wave will run, with one child, and the
        # operator should know that before it does rather than from the summary after.
        report.add(name, UNKNOWN, detail + " beyond the first",
                   "close what else is running, or expect a one-child wave — the gate "
                   "never blocks the first child")


def check_credential_protection(report: Report) -> None:
    """Whether a seat file can actually be kept to its owner HERE.

    `chmod` is a silent no-op on Windows, on FAT32 and on many network shares, and the
    seat carries a live api key. GRPH-584 made the supervisor report that at spawn; this
    reports it before the operator commits to a run.
    """
    try:
        with tempfile.NamedTemporaryFile(delete=False) as handle:
            probe = Path(handle.name)
        try:
            if hostos.restrict_to_owner(probe) and hostos.is_owner_only(probe):
                report.add("credential files can be kept private", PASS)
            else:
                report.add(
                    "credential files can be kept private", FAIL,
                    f"could not restrict {probe.parent} to this user",
                    "seat files carry a live api key; move the workspace off this "
                    "filesystem, or accept that other users on this host can read them",
                )
        finally:
            probe.unlink(missing_ok=True)
    except OSError as exc:
        report.add("credential files can be kept private", UNKNOWN, str(exc))


def check_repository(report: Report, repo: Path) -> Path | None:
    try:
        root = repo_root(repo)
    except NotARepository as exc:
        report.add("repository", FAIL, str(exc), "run from inside a git repository")
        return None
    except UnsupportedPlatform as exc:
        report.add("repository", FAIL, str(exc))
        return None
    report.add("repository", PASS, str(root))

    # The GRPH-581 trap. A repo that commits a seat path has that file destroyed in every
    # worktree, including any `[permission]` deny rules it sets for its own agents.
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True
        )
        if head.returncode != 0:
            report.add("repository does not commit a seat path", UNKNOWN, "no commits yet")
        else:
            tracked = _tracked_at(root, head.stdout.strip(), SEAT_FILES)
            if tracked:
                report.add(
                    "repository does not commit a seat path", FAIL, f"commits {tracked}",
                    "the supervisor must write a child's seat there and would truncate "
                    "your file; use user-scope config instead (grok mcp add --scope user)",
                )
            else:
                report.add("repository does not commit a seat path", PASS)
    except OSError as exc:
        report.add("repository does not commit a seat path", UNKNOWN, str(exc))
    return root


_PUSH_TIMEOUT = 30


#: GRPH-2640. The fixed sentence for a push refused because the credential may only read.
READ_ONLY_DETAIL = ("the remote accepted the key but it is read-only "
                    "(a deploy key without write access)")
READ_ONLY_REMEDY = ("allow write access on the deploy key (repository Settings > Deploy keys > "
                    "Allow write access), or push over https with `gh auth setup-git` and an "
                    "https remote URL; see docs/fleet-remote.md")
KEY_REMEDY = "check the deploy key is attached to this repository; see docs/fleet-remote.md"

#: GRPH-2824. The fixed sentences for a push refused because it changes a workflow file and
#: the token may not. The drain writes them as an item's blocker, so they must not read as a
#: builder waiting on CI (`until_merge.is_builder_ci_blocker`), which reopens the item.
WORKFLOW_SCOPE_DETAIL = ("the remote refuses this host's token for a branch that changes a "
                         "workflow file (the token has no `workflow` scope)")
WORKFLOW_SCOPE_REMEDY = ("give the drain's token the `workflow` scope (for a GitHub App, the "
                         "Workflows write permission), or have a person push the branch")

#: Causes `probe_push` names, in the words `until` logs on `push_denied`.
PUSH_OK = "ok"
PUSH_READ_ONLY = "read_only_deploy_key"
PUSH_NO_CREDENTIAL = "no_credential"
PUSH_WORKFLOW_SCOPE = "no_workflow_scope"
PUSH_OTHER = "other"


def _read_only_answer(low: str) -> bool:
    """GitHub's answers for a credential that authenticates and may not write."""
    return ("denied to deploy key" in low or "marked as read only" in low
            or "read-only deploy key" in low or "deploy key is read-only" in low)


def classify_push(returncode: int, text: str) -> tuple[str, str]:
    """(status, detail) for a `git push`. Fixed sentences only: git's own text can carry a
    remote URL with a credential in it, so none of it is echoed.

    The workflow-scope answer only comes from a real push: GitHub does not refuse a
    `--dry-run` for it, so a passing probe does not rule it out (GRPH-2824)."""
    if returncode == 0:
        return PASS, "git push --dry-run succeeded"
    if needs_workflow_scope(text):
        return FAIL, WORKFLOW_SCOPE_DETAIL
    low = text.lower()
    if _read_only_answer(low):
        # GRPH-2640. Before the generic case: GitHub says "Permission to x denied to deploy
        # key", which the generic case would read as a key that is not attached at all.
        return FAIL, READ_ONLY_DETAIL
    if "permission denied" in low or "publickey" in low or "could not read from remote" in low \
            or "authentication failed" in low or "403" in low:
        return FAIL, "the remote rejected the key (permission denied)"
    if "fetch first" in low or "non-fast-forward" in low or "[rejected]" in low:
        return FAIL, "the remote is ahead of this clone (fetch first); authentication succeeded"
    return UNKNOWN, "git push --dry-run failed for a reason doctor does not classify"


def check_push(report: Report, root: Path | None) -> None:
    if root is None:
        return
    name = "git push --dry-run"
    try:
        remotes = subprocess.run(
            ["git", "remote"], cwd=root, capture_output=True, text=True, timeout=_PUSH_TIMEOUT
        )
        if remotes.returncode != 0 or not remotes.stdout.strip():
            return
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        proc = subprocess.run(
            ["git", "push", "--dry-run"], cwd=root, capture_output=True, text=True,
            timeout=_PUSH_TIMEOUT, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        report.add(name, UNKNOWN, type(exc).__name__)
        return
    status, detail = classify_push(proc.returncode, proc.stdout + proc.stderr)
    remedy = ""
    if status == FAIL and detail == READ_ONLY_DETAIL:
        remedy = READ_ONLY_REMEDY
    elif status == FAIL and detail == WORKFLOW_SCOPE_DETAIL:
        remedy = WORKFLOW_SCOPE_REMEDY
    elif status == FAIL and "key" in detail:
        remedy = KEY_REMEDY
    elif status == FAIL:
        remedy = "git pull --rebase in the clone, then run doctor again"
    report.add(name, status, detail, remedy)


@dataclass(frozen=True)
class PushProbe:
    """What `probe_push` found. `cause` is one of the PUSH_* names; `detail` and `remedy`
    are fixed sentences — none of git's own text, which can carry a credential."""

    cause: str
    detail: str
    remedy: str = ""
    #: How many times the remote was asked (GRPH-3037). More than one only when it answered
    #: "denied to deploy key" and was asked again.
    attempts: int = 1

    @property
    def ok(self) -> bool:
        return self.cause == PUSH_OK


#: The ref the probe dry-runs. Never created: `--dry-run` sends no objects and no update.
PROBE_REF = "refs/heads/gbfleet/push-probe"


def probe_push(root: Path, remote: str, *,
               sleep: Callable[[float], None] | None = None) -> PushProbe:
    """GRPH-2640. Can this clone create a NEW branch on `remote`?

    A dry-run push of HEAD to a ref that does not exist, which is what every new-branch
    spawn needs. Pushing the current branch is not the same question: a clone whose branch
    has no upstream answers "no upstream" without asking the remote anything, and an
    up-to-date branch answers "Everything up-to-date". GitHub refuses a read-only deploy
    key at the receive-pack handshake, so a dry run is enough to hear it.

    GRPH-3037. "denied to deploy key" is asked again, up to
    `worktree.DEPLOY_KEY_RETRY_DELAYS`, before it is reported: GitHub has given that answer
    for a key that may write, and six dry runs right after it passed. A key that really is
    read-only is refused every time and still reported, with `attempts` saying how often
    the remote was asked. Every other answer is reported on the first ask.
    """
    from . import worktree as wt_mod
    pause = sleep if sleep is not None else wt_mod._pause
    attempts = 0
    delays = iter(wt_mod.DEPLOY_KEY_RETRY_DELAYS)
    while True:
        attempts += 1
        probe, text = _probe_push_once(root, remote)
        delay = next(delays, None) if probe.cause == PUSH_READ_ONLY \
            and wt_mod.deploy_key_refused(text) else None
        if delay is None:
            return replace(probe, attempts=attempts)
        pause(delay)


def _probe_push_once(root: Path, remote: str) -> tuple[PushProbe, str]:
    """One dry-run push of HEAD to `PROBE_REF`: the probe and git's text (never echoed)."""
    # GRPH-2632. The drain's push probe uses the same App token as the pushes that
    # follow it: a host with no personal SSH key still builds when the App covers
    # the repository. `git_env` is None when there is nothing to overlay.
    from . import worktree as wt_mod
    env = wt_mod.git_env(root) or {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            ["git", "push", "--dry-run", "--no-verify", remote, f"HEAD:{PROBE_REF}"],
            cwd=root, capture_output=True, text=True, timeout=_PUSH_TIMEOUT, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return PushProbe(PUSH_OTHER,
                         f"git push --dry-run could not run ({type(exc).__name__})",
                         "run `gbfleet doctor` in the clone"), ""
    text = proc.stdout + proc.stderr
    return explain_push(proc.returncode, text), text


def explain_push(returncode: int, text: str) -> PushProbe:
    """The cause, sentence and remedy for a push that already ran."""
    status, detail = classify_push(returncode, text)
    if status == PASS:
        return PushProbe(PUSH_OK, detail)
    if detail == READ_ONLY_DETAIL:
        return PushProbe(PUSH_READ_ONLY, detail, READ_ONLY_REMEDY)
    if detail == WORKFLOW_SCOPE_DETAIL:
        return PushProbe(PUSH_WORKFLOW_SCOPE, detail, WORKFLOW_SCOPE_REMEDY)
    if "rejected the key" in detail:
        return PushProbe(PUSH_NO_CREDENTIAL,
                         "the remote refused this host's credential (no key or login it accepts)",
                         KEY_REMEDY + ", or push over https with `gh auth setup-git`")
    return PushProbe(PUSH_OTHER, detail, "run `git push --dry-run` in the clone to see why")


def check_state_and_lock(report: Report, repo: Path | None) -> None:
    try:
        root = state_root()
    except (OSError, UnsupportedPlatform) as exc:
        report.add("state directory", FAIL, str(exc))
        return
    report.add("state directory", PASS, str(root))

    if repo is None:
        report.add("supervisor lock is free", UNKNOWN, "no repository to lock")
        return
    try:
        # `probe`, not `hold`. hold() writes our pid and truncates on the way out, so a
        # planted crash record would vanish and the next `up` would start blind beside
        # live children. Asking whether the flock is taken does not need to become the
        # holder (GRPH-599).
        probe(repo)
        report.add("supervisor lock is free", PASS)
    except RepoLocked as exc:
        # Named, not merely refused: "someone has this" sends the operator looking for a
        # stale file, and the pid is what actually ends the search.
        report.add("supervisor lock is free", FAIL, str(exc.holder and exc.holder.pid),
                   "another gbfleet holds this repository — stop it, or use another checkout")
    except OSError as exc:
        report.add("supervisor lock is free", UNKNOWN, str(exc))


def check_workspace(report: Report, workspace: Path) -> None:
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        probe = workspace / ".gbfleet-doctor"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        report.add("workspace is writable", PASS, str(workspace))
    except OSError as exc:
        report.add("workspace is writable", FAIL, f"{workspace}: {exc}")


def check_adapter(report: Report, name: str) -> None:
    if name not in ADAPTERS:
        report.add("adapter", FAIL, f"{name!r} is not one of {sorted(ADAPTERS)}")
        return
    adapter = ADAPTERS[name]

    # Answered BEFORE resolve, and regardless of whether it succeeds. Whether a vendor
    # has a debug flag is a property of the adapter, not of the binary being installed —
    # and an operator choosing a vendor wants to know before installing it, which is
    # exactly when resolve fails. Reporting it only on success made the answer available
    # only to people who did not need it yet (found by CI, where cursor-agent is absent).
    if adapter.debug_argv(Path("probe.log")):
        report.add(f"adapter {name} supports --debug", PASS)
    else:
        report.add(
            f"adapter {name} supports --debug", UNKNOWN,
            "this vendor has no debug flag",
            "--debug will give this adapter output sampling only, nothing more",
        )

    try:
        found = resolve(name)
    except AdapterError as exc:
        report.add(f"adapter {name}", FAIL, str(exc))
        return
    detail = f"{found.binary} — {found.version}"
    compared = getattr(found, "compared", "")  # GRPH-2613: which banner token was compared
    report.add(f"adapter {name}", PASS, f"{detail} ({compared})" if compared else detail)


def check_grok_headless_mcp(report: Report, *, probe=None) -> None:
    """One harmless MCP call. FAIL carries grok's permission sentence when refused.

    `probe` replaces the grok process in tests. Production leaves it unset and
    runs `probe_grok_mcp_call`. A binary `resolve` will not run is UNKNOWN: the
    adapter line above is already the version refusal, and a second FAIL would
    say the call was refused when it was never made.
    """
    name = "adapter grok headless mcp"
    if probe is not None:
        binary, reported, runner = Path("grok"), "", probe
    else:
        try:
            found = resolve("grok")
        except AdapterError as exc:
            report.add(
                name, UNKNOWN, f"not probed: {exc}",
                "the adapter line above is the version refusal; this check needs a binary it can run",
            )
            return
        binary, reported, runner = found.binary, found.version, probe_grok_mcp_call
    try:
        outcome = runner(binary, reported)
    except Exception as exc:  # noqa: BLE001 — a probe that could not run is not a pass
        report.add(name, UNKNOWN, f"the probe could not run: {exc}",
                   "an unreadable probe is not a pass")
        return
    if not isinstance(outcome, McpProbe):
        report.add(name, UNKNOWN, "the probe returned nothing this check can read",
                   "an unreadable probe is not a pass")
        return
    if outcome.permission:
        report.add(
            name, FAIL, outcome.permission,
            "headless grok refuses a tool call unless the launch passes --allow "
            "for Read, Edit, Grep, Bash and MCPTool(<server>__*); a banner older "
            "than 1.0.116 is not handed that flag",
        )
        return
    if outcome.called:
        report.add(name, PASS, "one harmless MCP tool call was not refused")
        return
    report.add(
        name, UNKNOWN, outcome.detail or "the probe did not see a tool call",
        "a missing call is not a pass",
    )


def check_qwen_model(report: Report, model: str, *, probe=None) -> None:
    """One minimal prompt. PASS only when the usage record names `model`.

    An unreadable record is UNKNOWN. PASS would say the sign-in serves what was asked,
    and that is the reading a free sign-in earns by writing nothing this check can see.
    """
    name = "qwen-code served model"

    def _real(asked: str) -> str | None:
        try:
            found = resolve("qwen-code")
        except AdapterError as exc:
            raise OSError(str(exc)) from exc
        return probe_served_model(str(found.binary), asked)

    runner = probe if probe is not None else _real
    try:
        served = runner(model)
    except Exception as exc:  # noqa: BLE001 — a probe that could not run is not a pass
        report.add(name, UNKNOWN, f"the probe could not be read: {exc}",
                   "an unreadable record is not a pass")
        return
    if not isinstance(served, str) or not served.strip():
        report.add(
            name, UNKNOWN,
            f"no usage record named a model after asking for {model}",
            "an unreadable record is not a pass",
        )
        return
    served = served.strip()
    if served == model:
        report.add(name, PASS, f"recorded {served}")
        return
    report.add(name, FAIL, f"asked for {model}, {served} served", FREE_SIGN_IN_CAUSE)


def check_claude_login(report: Report) -> None:
    """GRPH-2548. Whether a claude child has a login it can carry, as its own line.

    On ms-s1-ubt `claude` 2.1.348 reported logged out, neither token variable was set, and
    the doctor said PASS: the version sat inside the supported range, and the token names
    were read only inside `check_sandbox`, after a sandbox answer of true. On Linux that
    answer is UNKNOWN, so the login was never asked about. This line does not depend on
    the sandbox answer at all. Presence only — a value is never read into the report.
    """
    name = "claude login"
    names = " or ".join(CLAUDE_TOKEN_ENVS)
    if any(os.environ.get(k) for k in CLAUDE_TOKEN_ENVS):
        report.add(name, PASS, f"a token is set ({names})")
        return
    report.add(name, FAIL,
               f"Claude logged out for a child: neither {' nor '.join(CLAUDE_TOKEN_ENVS)} "
               "is set, and a host with no Keychain the child can reach reads 'Not logged in'",
               f"export {names} in the environment the supervisor runs under")


def check_project(report: Report, server: str, api_key: str | None, project: str) -> None:
    """GRPH-718. A key that reads several projects resolves a call naming none to its
    DEFAULT, which on the walk was not the project the seats were minted on: the child
    registered elsewhere and the supervisor polled a roster it never appeared on."""
    if not api_key:
        report.add("project", UNKNOWN, "no key to ask with")
        return
    client = Graphban(base_url=server, api_key=api_key, allowed=frozenset({"get_context"}))
    try:
        ctx = client.call("get_context")
    except Exception as exc:  # noqa: BLE001 - reported, never fatal here
        report.add("project", UNKNOWN, f"get_context: {str(exc)[:120]}")
        return
    finally:
        client.close()
    readable = [p for p in (ctx.get("readable_projects") or []) if isinstance(p, str)]
    default = ctx.get("project_id")
    if project:
        if readable and project not in readable:
            report.add("project", FAIL, f"--project {project!r} is not readable by this key "
                       f"(readable: {', '.join(readable)})", "mint a key scoped to that project")
        else:
            report.add("project", PASS, f"--project {project}")
    elif len(readable) > 1:
        report.add("project", FAIL,
                   f"this key reads {len(readable)} projects and no --project was given; calls "
                   f"will land on {default!r}, and a child on a seat minted elsewhere never "
                   "appears on the roster this supervisor polls",
                   f"pass --project <id> (one of: {', '.join(readable)})")
    else:
        report.add("project", PASS, f"{default} (the key's only project)")


def _reinstall_remedy(box_channel: str = "") -> str:
    """The byte-drift remedy. Stable (and an unread channel) keep the `@latest` command.

    Beta names `--prerelease if-necessary-or-explicit` (GRPH-2672 — `allow` let
    dependencies resolve to pre-releases and killed the install). The stable spelling
    is what `tests/test_installed_matches_checkout.py` and `docs/upgrading.md` pin;
    the beta spelling still contains `graphban-fleet@latest`.
    """
    if box_channel == server_compat.CHANNEL_BETA:
        cmd = server_compat.install_command(server_compat.CHANNEL_BETA)
    else:
        cmd = "uv tool install graphban-fleet@latest"
    return (
        f"{cmd}  (`uv tool upgrade` is a no-op on a pinned "
        "install and says 'Nothing to upgrade', which reads as confirmation)"
    )


def check_release_channel(report: Report, server: str, api_key: str | None) -> str:
    """GRPH-2625. Name the install command for the box's channel, and say when this
    gbfleet is on a different one.

    Advice, never a FAIL: FAIL would make `gban doctor`'s local half fail and would
    read as a refusal to run. The command goes in the detail because a PASS hides
    its remedy. Returns the box channel when it was read (`stable` or `beta`), else
    "" so a caller does not treat "not read" as Stable.
    """
    name = "release channel"
    if not server:
        report.add(name, UNKNOWN, "no --server given")
        return ""
    if not api_key:
        report.add(name, UNKNOWN, "no key to ask the box its channel with")
        return ""
    # A short deadline: this is one more handshake beside `check_server`, and a hung
    # name must not turn `gbfleet doctor` into a 90s wait. The drain's own check uses
    # the run's client and its longer deadline.
    client = Graphban(base_url=server, api_key=api_key, timeout=2.0, deadline=2.0)
    try:
        verdict = server_compat.check(client)
    finally:
        client.close()
    box = verdict.box_channel
    fleet = verdict.fleet_channel
    known = (server_compat.CHANNEL_STABLE, server_compat.CHANNEL_BETA)
    if box in known and fleet in known:
        command = server_compat.install_command(box)
        if fleet == box:
            detail = (f"this gbfleet is on {fleet} and this box is on {box}. "
                      f"To follow the box: `{command}`")
        else:
            detail = (f"this gbfleet is on {fleet} and this box is on {box}. "
                      "Channel alignment is advice; this drain still runs. "
                      f"To follow the box: `{command}`")
        report.add(name, PASS, detail)
        return box
    if box in known:
        command = server_compat.install_command(box)
        report.add(name, UNKNOWN,
                   f"this gbfleet's version is not Stable or Beta, and this box is on {box}. "
                   f"To follow the box: `{command}`")
        return box
    if fleet in known:
        report.add(name, UNKNOWN,
                   f"the box did not say which channel it is on; this gbfleet is on {fleet}")
    else:
        report.add(name, UNKNOWN,
                   "neither this gbfleet's channel nor the box's channel was read")
    return ""


def check_server(report: Report, server: str, api_key: str | None) -> None:
    if not api_key:
        report.add("api key", FAIL, "$GBFLEET_API_KEY is not set",
                   "export GBFLEET_API_KEY=<a key with the supervisor's scope>")
        report.add("server reachable", UNKNOWN, "no key to try it with")
        return
    report.add("api key", PASS, "set")

    client = Graphban(base_url=server, api_key=api_key)
    try:
        client.fleet_status()
        report.add("server reachable", PASS, server)
    except ServerUnreachable as exc:
        report.add("server reachable", FAIL, f"{server}: {exc}",
                   "the supervisor can run offline, but it cannot START offline")
    except Exception as exc:  # noqa: BLE001 - the tool error shape is the server's
        report.add("server accepts this key", FAIL, str(exc)[:200],
                   "the key must carry the supervisor's scope (fleet_status, "
                   "propose_allocation)")
    finally:
        client.close()


def check_seats(report: Report, seats_file: str | None) -> None:
    if not seats_file:
        report.add("seats file", UNKNOWN, "none given",
                   "`up` needs one; `stdio` mints per spawn through the planner")
        return
    path = Path(seats_file)
    if not path.exists():
        report.add("seats file", FAIL, f"{path} does not exist")
        return
    try:
        # Same rule `up` uses (`cli.read_seats` → `codes_from_text`). Counting every
        # non-blank line made a file of only `#` comments PASS with N seats while
        # `up` read [] and exited 2 (GRPH-599).
        codes = codes_from_text(path.read_text(encoding="utf-8"))
        for line in codes:
            parse_seat_line(line)
    except OSError as exc:
        report.add("seats file", FAIL, f"{path}: {exc}")
        return
    except ValueError as exc:
        # `up` refuses the same line with exit 2; a doctor that counted it would PASS a
        # file the wave then refuses.
        report.add("seats file", FAIL, str(exc))
        return
    if not codes:
        report.add("seats file", FAIL, f"{path} has no seats",
                   "a wave with no seats spawns nothing and reports nothing")
        return
    report.add("seats file", PASS, f"{len(codes)} seat(s) in {path}")


def check_surface(
    report: Report, *, repo: Path, server: str = "", api_key: str | None = None,
    project: str = "", scan=None,
) -> None:
    """What each installed harness would hand a child, and where those lists differ.

    A discrepancy is not a FAIL. The machine is allowed to have context7 on grok and not
    on claude; the failure mode this exists to catch is a Harness page that compares the
    two without saying so. The check is UNKNOWN when it could not be stored, because a
    page that still shows last week's lists — or none — must not read as PASS.
    """
    from .client import Graphban
    from .surface import host_name, scan as scan_surface, summary

    try:
        inventory = (scan or scan_surface)(Path(repo))
    except Exception as exc:  # a probe that crashes must not take doctor down with it
        report.add(
            "harness surface", UNKNOWN, f"the check itself failed: {exc.__class__.__name__}",
            "run `gbfleet surface` on its own to see which harness could not be read",
        )
        return
    detail = summary(inventory)
    if not (server and api_key and project):
        report.add(
            "harness surface", UNKNOWN, detail + "; not sent to the harness view",
            "pass --server, --project and set $GBFLEET_API_KEY. `gban doctor` does this, "
            "and the Harness page shows the report once it is stored",
        )
        return
    posted = Graphban(server, api_key, project_id=project).post_surface(
        project_id=project, host=host_name(), harnesses=inventory["harnesses"],
    )
    if posted is None:
        report.add(
            "harness surface", UNKNOWN, detail + "; the ledger did not store the report",
            "the Harness page still shows the last report it has, or none. "
            "`gbfleet surface` prints the same lists",
        )
        return
    report.add("harness surface", PASS, detail + f"; posted from {host_name()}")


def check_setup_executables(report: Report, repo: Path | None) -> None:
    """GRPH-2557. `.gbagent.toml` `[setup]` names an executable this host does not have.

    The first child on a fresh host failed at `pnpm`, which was not on PATH, and the
    supervisor left it. Reads the commands and looks each first word up on PATH; it never
    runs them. A repo with no `.gbagent.toml` or no `[setup]` adds no line.
    """
    if repo is None:
        return
    path = Path(repo) / ".gbagent.toml"
    if not path.is_file():
        return
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return  # the adapter's own load names a parse error
    setup = data.get("setup")
    raw = setup.get("commands") if isinstance(setup, dict) else None
    if not isinstance(raw, list):
        return
    from gbagent.config import ConfigRefused, setup_entry

    missing: list[str] = []
    for entry in raw:
        try:
            argv, _ = setup_entry(entry)  # a `{run, cwd}` table too (GRPH-2974)
        except (ConfigRefused, ValueError):
            continue
        if argv and shutil.which(argv[0]) is None and argv[0] not in missing:
            missing.append(argv[0])
    name = "setup executables"
    if missing:
        report.add(name, FAIL,
                   f".gbagent.toml [setup] names {', '.join(missing)}, not on PATH",
                   "install it for the user the supervisor runs as, or fix [setup]")
    else:
        report.add(name, PASS, "every [setup] executable is on PATH")


def check_required_servers(report: Report, repo: Path | None, adapter: str = "") -> None:
    """A required `.gbfleet/servers` name the grant would not find (GRPH-2557, GRPH-2570).

    The names are whatever `mcpshare.available` returns for `source_for(adapter)` —
    the same `source_paths` plus `_read` / `_json_servers` the grant uses. A server
    that lives only under `projects.<path>.mcpServers` (where `claude mcp add` writes
    by default), or only in `~/.grok/config.toml` when the adapter is grok, is present
    here exactly when the child would receive it. A trailing `?` may be absent. The
    report is names only: a token, header or env value from the stanza is not copied
    onto the line. A vendor's own MCP status list is not read.
    """
    if repo is None:
        return
    from .mcpshare import (
        ShareRefused, available, describe, project_entries, source_for, split_optional,
    )

    name = "required mcp servers"
    try:
        required, _optional = split_optional(project_entries(repo))
    except ShareRefused as exc:
        report.add(name, FAIL, str(exc))
        return
    if not required:
        return
    source = source_for(adapter)
    where = describe(source)
    try:
        # Keys only. `available` returns the stanza, and a stanza holds the credential.
        have = set(available(source))
    except ShareRefused as exc:
        report.add(name, FAIL,
                   f"{', '.join(required)} named in .gbfleet/servers; {exc}",
                   "add the server to a file the grant reads; a vendor's own MCP list is not read")
        return
    absent = [n for n in required if n not in have]
    if absent:
        report.add(name, FAIL,
                   f"{', '.join(absent)} named in .gbfleet/servers, absent from {where}",
                   "add the server to a file the grant reads; a vendor's own MCP list is not read")
    else:
        report.add(name, PASS, f"every required server is in {where}")


def check_gh_login(report: Report) -> None:
    """GRPH-2557. `gh` installed but not logged in, on its own line.

    `git push --dry-run` over a deploy key succeeds without `gh`, so it says nothing here;
    the PR listing `branch_prune` needs does. Not installed adds no line.
    """
    if shutil.which("gh") is None:
        return
    name = "gh login"
    try:
        proc = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True,
                              timeout=15)
    except (OSError, subprocess.SubprocessError):
        report.add(name, UNKNOWN, "could not run `gh auth status`")
        return
    if proc.returncode == 0:
        report.add(name, PASS, "gh is logged in")
    else:
        report.add(name, FAIL, "gh is installed and not logged in; PR listing will fail",
                   "run `gh auth login`; a working git push does not stand in for it")


_GH_VERSION = re.compile(r"gh version (\d+)\.(\d+)\.(\d+)")


def check_gh_version(report: Report) -> None:
    """GRPH-2606. A gh older than the one the drain's CI-log read is written for.

    The drain reads Actions logs with `gh api --allow-escape-sequences`, a flag gh gained in
    v2.97.0. An older gh (Ubuntu packages 2.46) refuses it; the drain falls back to a read
    without it, but this names both versions so the host owner can upgrade rather than learn
    it from a bounce note. Not installed adds no line, as for `gh login`.
    """
    if shutil.which("gh") is None:
        return
    from .until_merge import GH_ESCAPE_FLAG_VERSION
    need = ".".join(map(str, GH_ESCAPE_FLAG_VERSION))
    name = "gh version"
    try:
        proc = subprocess.run(["gh", "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        report.add(name, UNKNOWN, "could not run `gh --version`")
        return
    m = _GH_VERSION.search(proc.stdout or "")
    if proc.returncode != 0 or not m:
        report.add(name, UNKNOWN, f"could not read a version from `gh --version`; need {need}+")
        return
    have = tuple(int(g) for g in m.groups())
    shown = ".".join(m.groups())
    if have >= GH_ESCAPE_FLAG_VERSION:
        report.add(name, PASS, f"gh {shown} (need {need}+)")
    else:
        report.add(name, FAIL,
                   f"gh {shown} is older than {need}, which the drain's CI-log read needs "
                   "(`gh api --allow-escape-sequences`)",
                   f"upgrade gh to {need} or later (cli.github.com); distro packages lag")


def run(
    *,
    repo: Path,
    workspace: Path | None = None,
    adapter: str = "",
    server: str = "",
    api_key: str | None = None,
    seats_file: str | None = None,
    out=None,
    project: str = "",
    matrix_path: str | None = None,
    surface: bool = False,
    surface_scan=None,
    model: str = "",
    qwen_probe=None,
    grok_probe=None,
) -> Report:
    """Every check that can be made without spawning anything.

    Except two. `model` with `adapter="qwen-code"` runs one prompt and reads the
    usage record. `adapter="grok"` makes one harmless MCP call.
    `qwen_probe` and `grok_probe` replace those processes in tests; production
    leaves them unset.

    `out` resolves at CALL time, not as a default. `out=sys.stdout` in the signature
    binds whatever stdout was when this module was imported, so anything that redirects
    it afterwards — a test harness, a caller capturing output, a log wrapper — gets
    nothing while the report goes somewhere nobody is looking.

    `surface` is off here and on in the `doctor` command. The check shells out to
    `grok inspect`; a caller that imported `run` to ask about the repo should not pay
    for that, and should not post a report it did not ask for.
    """
    out = sys.stdout if out is None else out
    report = Report()
    print(f"gbfleet {__version__} doctor", file=out)
    print(f"built from {source_commit.running().text}\n", file=out)

    check_host(report)
    check_memory(report)
    check_sandbox(report, adapter)
    check_credential_protection(report)
    root = check_repository(report, repo)
    check_state_and_lock(report, root)
    check_push(report, root)
    check_workspace(
        report,
        Path(workspace) if workspace
        else (root.parent / f"{root.name}-gbfleet" if root else Path("gbfleet-workspace")),
    )
    if adapter:
        check_adapter(report, adapter)
        if adapter == "claude":
            check_claude_login(report)
        if adapter == "qwen-code" and str(model or "").strip():
            check_qwen_model(report, str(model).strip(), probe=qwen_probe)
        if adapter == "grok":
            check_grok_headless_mcp(report, probe=grok_probe)
    else:
        report.add("adapter", UNKNOWN, "none named",
                   "pass --adapter to check the vendor you intend to run")
    if server:
        check_server(report, server, api_key)
    box_channel = check_release_channel(report, server, api_key)
    if server:
        check_project(report, server, api_key, project)
    else:
        report.add("server reachable", UNKNOWN, "no --server given")
    check_seats(report, seats_file)
    check_setup_executables(report, root)
    check_required_servers(report, root, adapter)
    check_gh_login(report)
    check_gh_version(report)
    check_supervision_mode(report)
    check_service(report)
    check_installed_matches_checkout(report, root, box_channel)
    check_matrix(report, matrix_path, server=server, api_key=api_key, project=project)
    if surface:
        check_surface(
            report, repo=repo, server=server, api_key=api_key, project=project, scan=surface_scan,
        )

    report.render(out)
    return report


def _package_digest(root: Path) -> str | None:
    """A stable digest of EVERY file under a gbfleet package tree, or None.

    Every file, not just `*.py` — that was the first version and it read a package-data change
    as a match. `matrix.toml` ships inside the package and decides model and tier selection, and
    `aac27865` (the qwen-code model row) was one of the three commits that motivated the 0.10.0
    release this check exists because of. A digest that cannot see it would have passed the
    exact drift it was written for.

    `__pycache__` and compiled artefacts are excluded because they are derived: an installed
    tree has them and a fresh checkout does not, so including them would report every install
    as drifted and the check would be ignored within a day. The build's commit stamp is
    left out for the same reason (GRPH-2916).
    """
    try:
        files = sorted(q for q in root.rglob("*")
                       if q.is_file() and "__pycache__" not in q.parts
                       and q.suffix not in (".pyc", ".pyo")
                       and q.name != source_commit.STAMP)
    except OSError:
        return None
    if not files:
        return None
    h = hashlib.sha256()
    for q in files:
        try:
            h.update(q.relative_to(root).as_posix().encode())
            h.update(q.read_bytes())
        except OSError:
            return None
    return h.hexdigest()


def _checkout_version(repo: Path) -> str | None:
    """`[project].version` of `<repo>/fleet/pyproject.toml`, or None if it cannot be read.

    None is "could not say", and the caller treats it as a version that does not match.
    """
    import tomllib

    try:
        with open(repo / "fleet" / "pyproject.toml", "rb") as fh:
            version = tomllib.load(fh).get("project", {}).get("version")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return version if isinstance(version, str) and version else None


def _installed_is_wheel_copy(installed: Path) -> bool:
    """Is the running package a copy inside site-packages, i.e. NOT an editable install?

    An editable install runs from the source tree it points at, which is never under a
    `site-packages`/`dist-packages` directory; a wheel install always is.
    """
    return any(part in ("site-packages", "dist-packages") for part in installed.parts)


def check_installed_matches_checkout(report: Report, repo: Path | str | None,
                                     box_channel: str = "") -> None:
    """Is the gbfleet RUNNING here the gbfleet in the checkout it supervises? (GRPH-984)

    `--version` cannot answer this and reads as though it can. GRPH-974's commit instruction
    merged without a version bump, so `fleet/pyproject.toml` and the installed wheel both said
    `0.9.0` while differing in behaviour, `uv tool install` had no reason to refresh, and a
    whole wave ran on the old instruction text. The near-miss was writing that wave up as field
    validation of a fix that was not running.

    Compared by CONTENT, not by version, because the version string is the thing that lied. An
    editable install resolves into the checkout itself, so the two trees are the same object and
    the digests match by construction — which is the honest answer for that setup rather than a
    special case.

    **Three outcomes.** "Could not compare" is its own result and never agreement: an
    unreadable tree, a repo with no `fleet/src`, or a package installed somewhere this cannot
    see are all UNKNOWN. Reporting those as PASS would make the check a green tick on the one
    situation it exists to catch, which is worse than not having it.

    The remedy names `uv tool install graphban-fleet@latest`, not `uv tool upgrade`: upgrade is
    a NO-OP on a pinned install and exits saying "Nothing to upgrade", which reads as
    confirmation that you are current.

    One difference is UNKNOWN, not FAIL (GRPH-2550): a wheel in site-packages that says the
    same version as this tree. That is a product clone between releases, which no published
    wheel can equal, so `@latest` is not a remedy there.
    """
    # This module lives inside the package that is RUNNING, whatever installed it.
    installed = Path(__file__).resolve().parent
    if repo is None:
        report.add("installed matches checkout", UNKNOWN, "no repository to compare against")
        return
    checkout = Path(repo).resolve() / "fleet" / "src" / "gbfleet"
    if not checkout.is_dir():
        report.add("installed matches checkout", UNKNOWN,
                   f"{checkout} is not a directory — not a gbfleet checkout")
        return
    if installed == checkout.resolve():
        report.add("installed matches checkout", PASS,
                   f"editable install, same tree ({installed})")
        return
    mine, theirs = _package_digest(installed), _package_digest(checkout)
    if mine is None or theirs is None:
        report.add("installed matches checkout", UNKNOWN,
                   "could not read one of the package trees", "check permissions on both paths")
        return
    if mine == theirs:
        report.add("installed matches checkout", PASS,
                   f"{__version__} installed at {installed} matches the checkout")
        return
    # GRPH-2550. A wheel copied into site-packages, saying the same version as this tree, and
    # differing in bytes: on a product clone that is every day between releases, because `main`
    # moves without a version bump and a published wheel cannot equal it. `@latest` cannot
    # repair it, so FAIL there was a remedy that could not succeed and a red exit that hid any
    # real failure beside it. It is still NOT agreement (GRPH-984) — the trees were compared
    # and differ — so it is UNKNOWN, and it says that, not PASS.
    #
    # Only that exact shape. An editable install of a DIFFERENT tree is code the operator can
    # point here, and a version string that differs (or cannot be read) is a reinstall that can
    # succeed: both stay FAIL.
    checkout_version = _checkout_version(Path(repo).resolve())
    if (_installed_is_wheel_copy(installed) and checkout_version is not None
            and checkout_version == __version__):
        report.add(
            "installed matches checkout", UNKNOWN,
            f"the published wheel ({__version__} at {installed}) and this tree ({checkout}) "
            f"differ in bytes; both say {__version__}, so this tree carries changes that were "
            "never released and no published wheel can be the same code",
            "to run this tree's code, install it editable: "
            f"uv tool install --editable {Path(repo).resolve() / 'fleet'}",
        )
        return
    # Which side is AHEAD cannot be answered: the version strings are equal in the case this
    # exists for, and file contents carry no order. Saying so is the honest answer — inventing
    # a direction would send an operator to reinstall when the checkout was the stale one.
    report.add(
        "installed matches checkout", FAIL,
        f"the installed gbfleet ({__version__} at {installed}) DIFFERS from {checkout}; "
        f"both report {__version__}, so the version strings cannot say which is ahead",
        _reinstall_remedy(box_channel),
    )


def check_service(report: Report, name: str = "") -> None:
    """Whether a drain on this box outlives the terminal that started it (GRPH-844).

    The other half of "why is nothing spawning". `check_supervision_mode` says which KIND of
    supervision a wave runs under; this says whether anything supervises the supervisor. A
    fleet whose `until` died with an ssh session looks, from the ledger, exactly like a fleet
    with no ready work.

    Three answers, plus one fault that is not a dead job. `not installed` is a PASS, not a
    failure — running `until` in a terminal is a legitimate and common way to work, and
    failing everyone who does it would make the check noise. What is NOT a pass is a service
    that exists and is not running, or a host nobody can ask. A unit file with no launchd or
    systemd job is installed but not loaded: it will not restart, and the remedy is
    `gbfleet service install --name` again — KeepAlive and Restart= never fire, so this is
    not a crash loop (GRPH-1853). A loaded job that has exited keeps the not-running reading.
    """
    found = service_mod.host()
    if not found.kind:
        report.add("fleet service", UNKNOWN, found.why,
                   "nothing here can supervise a drain; `gbfleet until` lives and dies with "
                   "the process that starts it, including a harness that may stop it")
        return
    # EVERY drain on this box, not the one whose name we happened to guess. A check that asks
    # about the default name only reports "none installed" beside a broken `nightly`.
    names = [name] if name else service_mod.installed_names(found.kind)
    if not names:
        report.add("fleet service", PASS,
                   f"none installed ({found.kind}); drains run in the foreground",
                   "`gbfleet service install -- <until args>` if you want one that outlives "
                   "this terminal")
        return
    for one in names:
        _one_service(report, service_mod.status(one, kind=found.kind))


def _one_service(report: Report, state) -> None:
    label = f"fleet service ({state.name})"
    if not state.installed:
        report.add(label, PASS, f"not installed ({state.kind})")
        return
    if state.running is None:
        report.add(label, UNKNOWN, f"installed at {state.unit_path}, {state.detail}")
        return
    if state.not_loaded:
        # The unit file is on disk and the supervisor has no job. The branch
        # below would say the unit loads and dies, usually from a bad PATH.
        # That is the wrong cause: nothing is loaded to die (GRPH-1853).
        # `line()` is the sentence `gbfleet service status` already prints.
        report.add(
            label, FAIL, state.line(),
            f"`gbfleet service install --name {state.name}` again",
        )
        return
    if not state.path_env:
        # Checked BEFORE the run state, because it is a property of the unit rather than of
        # the last run: a drain with no PATH resolves no adapter whether it happens to be
        # running, idle or dead at the moment somebody looks.
        report.add(label, FAIL, f"installed ({state.kind}) with an EMPTY PATH",
                   "reinstall it from a shell that can see your vendor CLIs; every adapter "
                   "resolution in that service fails")
        return
    if state.idle:
        # NOT a fault, and getting this wrong would have been worse than having no check.
        # `until` exits when there is no ready work, so a healthy drain is not running for
        # most of every cycle; a FAIL here cries wolf exactly when the fleet is correct.
        report.add(label, PASS,
                   f"idle between runs, last exit 0 ({state.kind}, {state.unit_path})")
        return
    if state.unsettled:
        # Exited 0, so not dead, and not a drained queue either. UNKNOWN, never the
        # crash-loop FAIL. ``unready`` is line work that is filed but not claimable
        # (GRPH-1698). ``merge-pending`` is a signed-off pull request still open
        # (GRPH-1818). No reason in the log is the third, and it is not either of those.
        if state.run_reason == "merge-pending":
            remedy = ("a signed-off pull request is still open; the next cycle asks again")
        else:
            remedy = (
                "unready: fixes are filed but not claimable — `gbfleet until --line` names "
                "them; reason unknown: read the drain's log in "
                f"{service_mod.CONFIG_DIR / 'logs'}")
        report.add(label, UNKNOWN, state.line(), remedy)
        return
    if not state.running:
        # `state.detail` already carries the exit code on both platforms; naming it twice
        # read as "last exit 3 — last exit 3".
        report.add(label, FAIL, f"installed and NOT running ({state.detail})",
                   f"read {service_mod.CONFIG_DIR / 'logs'}; a unit that loads and dies is "
                   "usually a PATH with no vendor CLI on it, a key file that went away, or "
                   "another supervisor already holding this repository's lock")
        return
    if state.linger is False:
        # Running now, gone at logout. Reported as UNKNOWN rather than PASS because the thing
        # being asked about — does this survive without me — has not been established.
        report.add(label, UNKNOWN, f"running, but this user has no linger",
                   f"`loginctl enable-linger {hostos.user_tag()}`, or systemd stops it when "
                   "your last session ends — which on a headless box means at logout")
        return
    report.add(label, PASS, f"running ({state.kind}, {state.unit_path})")


def check_supervision_mode(report: Report) -> None:
    """PRD-39 G4 / D-e: the two supervision modes have names, and the cheap one is the default.

    `deterministic` is `gbfleet up` AND `gbfleet until` — no LLM in the loop; `up` runs the
    seats it is handed, `until` mints just in time and stops when there is no ready work, no
    unsigned review and no live lease. `driven` is a planner holding the local stdio server
    (`gbfleet mcp`): a frontier context polls child state and adjudicates bounces for the
    length of the wave, which is the expensive loop. Deterministic is the default; driven is
    the escalation for bounce adjudication and resume. (The first version of this line called
    `until` driven — it is the opposite, and is the whole point of `until`.)
    """
    report.add(
        "supervision mode",
        PASS,
        "deterministic (gbfleet up, gbfleet until: no LLM in the loop) is the default; "
        "driven (a planner on gbfleet mcp) escalates for bounce adjudication and resume",
    )


def _probe_suggestion_lines(report: Report, suggestions: list, *, looked_up: bool) -> None:
    """Criterion 9: a probe suggestion is on the page AND in doctor.

    An empty list is "none" only after a successful lookup. Not looking it up and
    printing "none" would be the absence that reads as a clean result.
    """
    if not looked_up:
        report.add(
            "baseline suggestions", UNKNOWN, "not looked up",
            "pass --server and set GBFLEET_API_KEY; nothing runs without a person starting it",
        )
        return
    if not suggestions:
        report.add("baseline suggestions", PASS, "none")
        return
    for sug in suggestions:
        if not isinstance(sug, dict):
            continue
        vendor = sug.get("vendor") or ""
        model = sug.get("model") or ""
        trigger = sug.get("trigger") or "new_row"
        version = sug.get("binary_version") or ""
        report.add(
            f"baseline {vendor}:{model}",
            PASS,
            f"{trigger}"
            + (f" binary_version={version}" if version else "")
            + f" — run `{sug.get('command') or f'gbfleet bench run --suite template --adapter {vendor}:{model}'}`"
            + "; nothing runs without a person starting it",
        )


def check_matrix(report: Report, matrix_path: str | None = None, *, server: str = "",
                 api_key: str | None = None, project: str = "") -> None:
    """PRD-37 D11: every row against this machine, then what each tier resolves to UNDER THE
    OPERATOR'S PROFILE — read off `fleet_status` exactly as `mcp` and `until` read it at
    launch, so the doctor's answer is the answer a spawn would give. An adapter file that is
    not registered is a line here, never a silence (criterion 2)."""
    from . import matrix as matrix_mod
    from .mcp import read_status

    try:
        mat = matrix_mod.load(Path(matrix_path) if matrix_path else None)
    except Exception as exc:  # noqa: BLE001 - a bad matrix is the finding
        report.add("matrix", FAIL, f"could not load: {str(exc)[:200]}",
                   "fix the row the message names; a verified row needs evidence")
        return
    report.add("matrix", PASS, f"{len(mat.rows)} row(s) from {mat.path}")
    for name in matrix_mod.unregistered_adapter_files():
        if not any(r.harness == name and r.status == "unregistered" for r in mat.rows):
            report.add(f"matrix {name}", FAIL, "an adapter file exists but is not registered and "
                       "has no matrix row saying so", f"add a row with status = \"unregistered\" for {name}")
    profile, policy, measured, bands, cap_measured = None, None, None, None, None
    suggestions: list = []
    looked_up = False
    if server and api_key:
        client = Graphban(base_url=server, api_key=api_key, project_id=project or None)
        try:
            (profile, policy, note, measured, bands, cap_measured, suggestions,
             tier_map) = read_status(client)
            looked_up = "unreachable" not in note
        finally:
            client.close()
        report.add("matrix preferences", PASS if "unreachable" not in note else UNKNOWN, note,
                   "" if "unreachable" not in note else "the resolutions below assume no profile and no policy")
        # GRPH-1003: the tier map is ROUTING, so the resolutions below are drawn under it.
        # Printing the packaged answer for a deployment that pinned something else would have
        # the doctor contradict its own promise — that this is the answer a spawn would give.
        mat, tier_notes = tier_map.apply(mat)
        for tier_note in tier_notes:
            report.add("tier map", UNKNOWN, tier_note,
                       "the packaged rows for that cell stand; fix the map in the Fleet page")
        if not tier_map.reachable:
            report.add("tier map", UNKNOWN, "not read — the server was unreachable",
                       "the resolutions below use the packaged matrix. A saved tier map is not "
                       "being ignored, it was never asked: re-run against a reachable server")
        elif tier_map.overrides:
            report.add("tier map", PASS, "; ".join(
                f"{h}/{t} = {mdl}" for (h, t), mdl in sorted(tier_map.overrides.items())),
                "saved per deployment, so it outlives a restart and is not in the wheel")
        else:
            report.add("tier map", PASS, "no override — the packaged matrix governs",
                       "read from the server, not assumed: clearing a saved map lands here, "
                       "and never on an empty map that would route nothing")
    else:
        report.add("matrix preferences", UNKNOWN, "no server or key: resolving with no profile, no policy, nothing measured",
                   "pass --server and set GBFLEET_API_KEY to see what a spawn would actually resolve")
        report.add("tier map", UNKNOWN, "no server or key: only the packaged matrix can be shown",
                   "pass --server and set GBFLEET_API_KEY to see the tier map this deployment saved")
    _probe_suggestion_lines(report, suggestions, looked_up=looked_up)
    snapshot_at = None
    for cell in (cap_measured or {}).values():
        if isinstance(cell, dict) and cell.get("snapshot_at"):
            snapshot_at = cell["snapshot_at"]
            break
    if snapshot_at:
        report.add("platform snapshot", PASS, f"dated {snapshot_at}",
                   "shown beside the local grid; a local cell at the floor outranks it")
    elif looked_up:
        report.add("platform snapshot", PASS, "none fetched",
                   "GET /api/platform/snapshot over the sync credential")
    else:
        report.add("platform snapshot", UNKNOWN, "not looked up",
                   "pass --server and set GBFLEET_API_KEY to print the snapshot date beside the grid")
    installed = matrix_mod.installed_checker()
    for name, status, detail in matrix_mod.doctor_lines(mat, installed, profile, policy,
                                                        measured, bands, cap_measured):
        report.add(name, status, detail)
