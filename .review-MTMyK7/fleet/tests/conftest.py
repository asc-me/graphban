from __future__ import annotations

import os
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest



#: PRD-38 D3: the supervisor posts telemetry on a REST path beside `/api/mcp`, over the same
#: transport, so a fake server that understands only JSON-RPC now sees requests it cannot
#: parse. Handlers call this FIRST and return its answer when it is not None. It is here
#: rather than repeated in each test because the alternative — every handler growing its own
#: guard — is how one of them ends up silently answering an MCP call with 200 and nothing.
def telemetry_ack(request):
    """A 200 for anything that is not the MCP endpoint, else None (the handler's own job)."""
    import httpx

    if request.url.path == "/api/mcp":
        return None
    if request.url.path == "/api/fleet/observations":
        import json

        body = json.loads(request.content or b"{}")
        if body.get("kind") == "seats":
            # GRPH-1648: the start-up seat check, answered as the real route answers a key
            # that minted every seat. A test about a refused seat answers it itself.
            return httpx.Response(200, json={"kind": "seats", "ok": True, "checked": [
                {"index": i, "seat": "", "ok": True, "minted_by": "GRPH-P1"}
                for i, _ in enumerate(body.get("seats") or [])]})
    return httpx.Response(200, json={"ok": True, "path": request.url.path})

#: How long a release-file stand-in (`works_until_released`, `talks_until_released`,
#: `silent_until_released`) stays alive when nothing releases it: this many looks at its
#: `release` file, `HELD_LOOK` seconds apart. Two minutes of looking on an idle host.
#:
#: This was `end = time.time() + 10` (GRPH-1536), described as a cap that "only bounds a
#: sabotaged run". It also bounded every passing run on a slow enough host. Under
#: `pytest -n auto` on a CI runner that three jobs share (GRPH-2462), five drains took over
#: 10 s to reach the event they hold a child open for, the child ended itself, and each test
#: read that as the loop doing the wrong thing: "the second child waited out the first".
#: `test_offline` met the same wall first and took the cap out of its own copy (GRPH-1879).
#:
#: A count, not a deadline: a look the host is late for is not charged, so a stalled machine
#: or a stepped clock cannot spend the hold. CPU contention still stretches the supervisor
#: more than it stretches a child that only sleeps, which is why the count is large: these
#: tests take 1-2 s alone and 5-6 s under 18 xdist workers on an 18-core host. Reproduced
#: with four copies of the suites that use these stand-ins running at once at background
#: priority: with the 10 s deadline `test_a_transient_spawn_failure_is_delegated_again_
#: while_another_child_runs` failed in all four (`[('GRPH-B', False), ('GRPH-A', True)]`,
#: GRPH-B's child had ended itself), with the count it passed in all four. Nothing a passing
#: test does waits this long. A test that never releases its child, and a sabotaged run that
#: makes the release unreachable, still end, in about two minutes instead of ten seconds.
#: `tests/test_held_stand_in.py` holds all of this.
HELD_LOOKS = 6000
HELD_LOOK = 0.02

#: Written beside a release-file stand-in that ran out of looks. `pytest_runtest_makereport`
#: below reads it, so a red test says its child gave up instead of only failing an ordering.
HOLD_EXPIRED = "hold-expired"


def held_until_released(looks: int = HELD_LOOKS) -> str:
    """The lines of a stand-in that wait for `here / 'release'`. Needs `here` and `time`."""
    return (
        f"for _ in range({looks}):\n"
        "    if (here / 'release').exists():\n"
        "        break\n"
        f"    time.sleep({HELD_LOOK})\n"
        "else:\n"
        "    try:\n"
        f"        (here / {HOLD_EXPIRED!r}).write_text('', encoding='utf-8')\n"
        "    except OSError:\n"
        "        pass\n"
    )


def hold_expired_note(tmp_path: Path | None) -> str | None:
    """What to add to a failed test's report when its held child ran out of looks."""
    if tmp_path is None or not (tmp_path / HOLD_EXPIRED).exists():
        return None
    return (
        f"A release-file stand-in under {tmp_path} was never released: it looked for its "
        f"`release` file {HELD_LOOKS} times, {HELD_LOOK}s apart, and ended itself. The test "
        "did not reach the event it releases the child on. If the assertion above is about "
        "ordering (\"while the child was still alive\"), the child was gone because of this, "
        "and the cause is whatever kept the event from happening for that long."
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed:
        return
    note = hold_expired_note(getattr(item, "funcargs", {}).get("tmp_path"))
    if note:
        report.sections.append(("held child", note))


#: GRPH-2484. When set, each test appends `start\t<nodeid>` and `end\t<nodeid>` to
#: `<dir>/<xdist worker>.txt`, flushed at once. A shard ended from OUTSIDE (a console
#: Ctrl-Break gives 0xC000013A) prints no FAILED line and no summary, and `-q` dots name
#: no test; the started-but-unfinished ids in this trail are the tests that were running
#: when it died. The Windows fleet job sets it and prints them on failure.
TRAIL_ENV = "GBFLEET_TEST_TRAIL"


def trail_mark(event: str, nodeid: str) -> None:
    where = os.environ.get(TRAIL_ENV)
    if not where:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    try:
        Path(where).mkdir(parents=True, exist_ok=True)
        with open(Path(where) / f"{worker}.txt", "a", encoding="utf-8") as fh:
            fh.write(f"{event}\t{nodeid}\n")
    except OSError:  # pragma: no cover - a diagnostic must never fail a test
        pass


def pytest_runtest_logstart(nodeid, location):
    trail_mark("start", nodeid)


def pytest_runtest_logfinish(nodeid, location):
    trail_mark("end", nodeid)


#: What the memory gate reads in a test that has not said otherwise (GRPH-842). Enough
#: for any wave the suite runs, so a gate meant to catch a full MACHINE cannot be tripped
#: by whatever else the developer has open.
ROOMY = 64 * 1024**3


class SchedulerRefused(AssertionError):
    """A test reached a real service-manager mutation it did not stub (GRPH-2334)."""


#: `launchctl` / `systemctl --user` / `schtasks` verbs that change what the developer's own
#: service manager runs. Reads (`list`, `is-active`, `show`, `/Query`) are left alone.
#: Lower case: Task Scheduler reads its switches in any case.
_SCHEDULER_MUTATIONS = {
    "launchctl": {"bootout", "bootstrap"},
    "systemctl": {"disable", "enable"},
    "schtasks": {"/create", "/run", "/change", "/end", "/delete"},
}


def _scheduler_mutation(cmd) -> bool:
    if not cmd:
        return False
    # Split on both separators: a Windows path must read the same on every platform.
    tool = str(cmd[0]).replace("\\", "/").rsplit("/", 1)[-1]
    args = [str(a) for a in cmd[1:]]
    if tool.lower() in ("schtasks", "schtasks.exe"):
        tool, args = "schtasks", [a.lower() for a in args]
    verbs = _SCHEDULER_MUTATIONS.get(tool)
    if not verbs:
        return False
    if tool == "systemctl" and "--user" not in args:
        return False
    return any(a in verbs for a in args)


@pytest.fixture(autouse=True)
def no_booting_out_the_real_service(monkeypatch):
    """`service._run` refuses a real `launchctl bootout|bootstrap`, a
    `systemctl --user disable|enable` or a `schtasks /Create|/Run|/Change|/End|/Delete`
    that the test did not stub (GRPH-2334, GRPH-3533).

    A fleet child that ran this suite with `GBFLEET_SERVICE_NAME=drain` inherited from the
    service that spawned it booted the developer's real drain out of launchd. A test that
    wants to see those commands stubs `service._run` itself, which replaces this guard;
    one that forgot now fails with `SchedulerRefused` instead of touching the machine.
    """
    from gbfleet import service

    real = service._run

    def guarded(cmd, timeout: float = 20.0):
        if _scheduler_mutation(cmd):
            raise SchedulerRefused(
                "test reached a real service-manager mutation it did not stub: "
                + " ".join(str(c) for c in cmd))
        return real(cmd, timeout)

    monkeypatch.setattr(service, "_run", guarded)
    # And no test reads the service name of whatever ran pytest.
    monkeypatch.delenv("GBFLEET_SERVICE_NAME", raising=False)
    monkeypatch.delenv("GBFLEET_SERVICE_EVERY", raising=False)


class VendorBinaryRefused(AssertionError):
    """A test executed a vendor CLI installed on the host (GRPH-2462)."""


#: The modules whose tests reach the installed-model probe without testing it: `doctor.run()`
#: -> `check_matrix` -> `matrix.doctor_lines` -> `installed_checker` -> `resolve` and
#: `known_models`, which ran the developer's own `cursor-agent --list-models`, `grok models`,
#: `codex debug models` and waited on each one. That made these the slowest tests in the suite
#: (20-64s each) and their outcome a report on which vendor CLIs the machine had installed.
#: The probe's own tests (`test_adapters`, `test_*_adapter`, `test_model_selection`) point it
#: at stub binaries under the test's temp directory and are not listed here.
_PROBE_FREE_MODULES = {"test_doctor", "test_matrix", "test_surface", "test_qwen_model_check"}


#: Directories a test has declared to stand for THIS MACHINE's install of the vendor CLIs
#: (`installed_vendor_clis`). They sit under the temp directory, because that is the only
#: place a test may write, and are treated as host anyway: without them the sentinel below
#: can only trip on a machine that happens to have a vendor CLI, which CI's runners do not.
_PRETEND_HOST_DIRS: list[Path] = []


def _vendor_binary_names() -> set[str]:
    from gbfleet import adapters

    return {a.binary.lower() for a in adapters.ADAPTERS.values()}


def _temp_roots(tmp_path_factory) -> list[Path]:
    import tempfile

    roots = [tmp_path_factory.getbasetemp(), Path(tempfile.gettempdir())]
    return [r.resolve() for r in roots]


def _host_vendor_binary(cmd, names: set[str], roots: list[Path]) -> bool:
    """True when `cmd` runs a vendor CLI that is not a stub this test wrote under a temp dir."""
    if isinstance(cmd, (str, bytes, os.PathLike)):
        argv0 = cmd if isinstance(cmd, os.PathLike) else None
    else:
        argv0 = cmd[0] if cmd else None
    if argv0 is None:
        return False
    path = Path(os.fsdecode(argv0))
    name = path.name.lower()
    if path.suffix.lower() in {".exe", ".cmd", ".bat"}:
        name = path.stem.lower()
    if name not in names:
        return False
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if any(resolved.is_relative_to(d) for d in _PRETEND_HOST_DIRS):
        return True
    return not any(resolved.is_relative_to(r) for r in roots)


@pytest.fixture
def vendor_binary_sentinel(monkeypatch, tmp_path_factory):
    """Fail the test if it starts a host vendor binary by ANY route (GRPH-2462).

    Guarded at `subprocess.Popen`, which `subprocess.run` and every other helper go through,
    rather than at `adapters._run_version` alone: `codex.read_catalog` calls `subprocess.run`
    directly, and a sentinel one wrapper too high would let it through. The refusal is also
    asserted at teardown, because `installed_checker` swallows any exception `known_models`
    raises ("cannot be asked") and the raise alone would not reach the test.
    """
    names = _vendor_binary_names()
    roots = _temp_roots(tmp_path_factory)
    refused: list[str] = []
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            if _host_vendor_binary(args, names, roots):
                shown = args if isinstance(args, (str, bytes)) else " ".join(map(str, args))
                refused.append(str(shown))
                raise VendorBinaryRefused(f"test executed a host vendor binary: {shown}")
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    yield refused
    assert not refused, (
        "a test executed vendor binaries installed on this machine; stub the probe "
        f"(`stub_vendor_probe`) instead: {refused}")


def _fixed_version(adapter) -> str:
    """A version string the adapter's own support range permits."""
    from gbfleet.adapters import _fmt, parse_version

    support = adapter.support
    if support.exact is not None:
        return _fmt(support.exact)
    if support.verified_against and support.permits(parse_version(support.verified_against)):
        return support.verified_against
    return _fmt(support.minimum)


@pytest.fixture
def stub_vendor_probe(monkeypatch, tmp_path_factory):
    """The installed-model probe answers for host vendor binaries without running them.

    The fixed answer: `--version` reports a version inside the adapter's support range, and
    every other probe (`--list-models`, `models`, `debug models`) prints nothing, which each
    adapter's `known_models` reads as None — "cannot be asked", never "not served" (D11). A
    stub binary the test wrote under its temp directory still runs for real, so a test that
    builds a fake vendor keeps the answer it built.
    """
    from gbfleet import adapters

    names = _vendor_binary_names()
    roots = _temp_roots(tmp_path_factory)
    by_binary = {a.binary.lower(): a for a in adapters.ADAPTERS.values()}
    real = adapters._run_version

    def fixed(binary, argv):
        if not _host_vendor_binary([binary], names, roots):
            return real(binary, argv)
        path = Path(binary)
        name = path.stem if path.suffix.lower() in {".exe", ".cmd", ".bat"} else path.name
        adapter = by_binary[name.lower()]
        if tuple(argv) == tuple(adapter.version_argv):
            return _fixed_version(adapter)
        return ""

    monkeypatch.setattr(adapters, "_run_version", fixed)
    # The harness-surface scan `doctor --surface` runs asks grok what it loads with a bare
    # `grok inspect --json`. Its fixed answer is an empty inventory: nothing loaded.
    from gbfleet import surface

    monkeypatch.setattr(surface, "grok_inspect", lambda _repo: {})


@pytest.fixture
def installed_vendor_clis(tmp_path, monkeypatch):
    """Every vendor CLI is installed on this machine, wherever the suite runs (GRPH-2462).

    One stand-in per adapter, first on PATH, in a directory `vendor_binary_sentinel` and
    `stub_vendor_probe` treat as the host's. A test that reaches the installed-model probe
    then finds something to probe on a CI runner with no vendor CLI at all, and a probe that
    is not stubbed fails there the way it fails on a developer's machine.
    """
    from gbfleet import adapters

    host = (tmp_path / "host-bin").resolve()
    host.mkdir()
    for adapter in adapters.ADAPTERS.values():
        make_stub_binary(host / adapter.binary, prints="this stand-in must never run")
    monkeypatch.setenv("PATH", str(host) + os.pathsep + os.environ.get("PATH", ""))
    _PRETEND_HOST_DIRS.append(host)
    yield host
    _PRETEND_HOST_DIRS.remove(host)


@pytest.fixture(autouse=True)
def no_host_vendor_binaries(request):
    """In the doctor, matrix and surface tests, nothing executes a host vendor binary."""
    if request.module.__name__.rsplit(".", 1)[-1] not in _PROBE_FREE_MODULES:
        return
    request.getfixturevalue("vendor_binary_sentinel")
    request.getfixturevalue("stub_vendor_probe")


@pytest.fixture(autouse=True)
def pr_reads_as_the_fakes_speak(request, monkeypatch):
    """Keep a test's PR status reads on the `gh pr view` / `gh pr list --head` argv its fake answers.

    GRPH-2828 moved those reads to REST (`gbfleet.github_pulls`) and reuses them within a
    cycle. Hundreds of merge, review and propose tests fake `gh` at the `pr view` argv and
    assert the exact call sequence; what they test is the decision made on the answer, not the
    transport. They keep that argv here, without reuse. The transport — REST endpoints, the
    reuse, the shapes, and that no GraphQL read is made — is pinned in
    `tests/test_github_graphql_budget.py`, which opts out with `@pytest.mark.rest_pr_reads`.
    """
    if request.node.get_closest_marker("rest_pr_reads"):
        return
    from gbfleet import github_pulls

    def view(repo, selector, fields, run, *, timeout=60.0):
        extra = {} if timeout == 60.0 else {"timeout": timeout}
        return run(repo, "pr", "view", selector, "--json", fields, **extra)

    def list_head(repo, branch, fields, run, *, limit=20, timeout=60.0):
        return run(repo, "pr", "list", "--head", branch, "--state", "all",
                   "--json", fields, "--limit", str(limit))

    monkeypatch.setattr(github_pulls, "view", view)
    monkeypatch.setattr(github_pulls, "list_head", list_head)


@pytest.fixture(autouse=True)
def roomy_machine(request, monkeypatch):
    """Pin `hostos.available_memory` unless a test asks for the real one.

    Without this the suite's result depends on how much Chrome is open: `Limits()` defaults
    to a 700 MB-per-child charge, the fake children this suite spawns cost nothing like
    that, and a laptop under real pressure would fail a dozen tests that have nothing to do
    with memory. A suite that passes on a quiet machine and fails on a busy one reports the
    developer's desktop, not the code.

    Opt out with `@pytest.mark.real_memory` — `test_hostos` does, because checking that the
    platform branch still answers is the one thing a pinned reader cannot check.
    """
    if request.node.get_closest_marker("real_memory"):
        return
    from gbfleet import hostos

    monkeypatch.setattr(hostos, "available_memory", lambda: ROOMY)


@pytest.fixture(autouse=True)
def no_wave_repo_from_an_earlier_test():
    """Clear `until_delegate`'s wave repository before and after every fleet test (GRPH-3217).

    `until.run` sets it once per run through `set_wave_repo`, and `_clusters` adds it as
    `repo` to every `collision_clusters` call. It is a module-level value, so a test that ran
    a wave earlier in the same worker left it set, and a later test saw a `repo` it never
    asked for — `test_shim_and_dryrun` failed only on the shards where such a test ran first.
    """
    from gbfleet import until_delegate

    until_delegate.set_wave_repo("")
    yield
    until_delegate.set_wave_repo("")


@pytest.fixture(autouse=True)
def no_ledger_on_unit_removal(monkeypatch):
    """Removing a `--prd` / `--line` unit asks the ledger to release its drain record
    (GRPH-2395). No test reaches a real server for that: the ask is refused here, which is
    the best-effort path every removal test already tolerates. A test of the release itself
    passes `connect=` or patches `drain._record_ledger` again."""
    from gbfleet import drain
    from gbfleet.client import ServerUnreachable

    def refused(**_kw):
        raise ServerUnreachable("no ledger in tests", tool="fleet_status")

    monkeypatch.setattr(drain, "_record_ledger", refused)


@pytest.fixture(autouse=True)
def no_reading_your_real_entitlements(tmp_path_factory, monkeypatch):
    """No wave in the suite may launch on the developer's own registered accounts (GRPH-1372).

    `until.run` reads the registry at wave start. Unpinned, a developer with records in
    `~/.graphban/gbfleet-entitlements.json` would get a different wave from CI. A test that
    wants records sets `GBFLEET_ENTITLEMENTS` itself or passes `records=`.
    """
    from gbfleet import entitlements

    monkeypatch.setenv(entitlements.PATH_ENV,
                       str(tmp_path_factory.mktemp("ents") / entitlements.FILENAME))


@pytest.fixture(autouse=True)
def no_asking_the_real_forge_about_ci(monkeypatch):
    """No wave in the suite may ask the real `gh` whether CI is green (GRPH-1392).

    The drain reads CI before it spawns a reviewer for a review row. Unpinned, every test
    whose ledger holds a review row shells out to whatever `gh` is on PATH, once per row per
    poll: on a developer box a shim refuses it at once, on the Windows runner it is a real
    `gh.exe` that takes its time to fail, and the timing-sensitive wave tests then read the
    runner rather than the code. `unknown` is what a repo with no CI answers, so it holds
    nothing. A test that wants a verdict patches `until_merge.ci_verdict` itself; the rollup
    parser is tested through `propose.ci_rollup`, which this does not touch.
    """
    from gbfleet import until_merge

    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("unknown", "", ""))


@pytest.fixture(autouse=True)
def no_asking_the_real_forge_about_a_pr(request, monkeypatch):
    """No wave in the suite may ask the real `gh` for a review PR's merge state (GRPH-2831).

    Since GRPH-2591 the drain reads `propose.pr_head_state` for a review row whose CI is not
    green, so a test that stubs only `ci_verdict` still ran `gh pr view` in the checkout. On
    a CI runner whose GitHub budget was spent, that call emitted a rate-limit `wait` event
    and turned an exact event list red. An unreadable PR is what a host with no `gh`
    answers, and it bounces nothing. A test that wants a PR state patches
    `propose.pr_head_state` itself. `rest_pr_reads` tests keep the real reader: they test
    it, over a `gh` they fake at `subprocess.run`.
    """
    if request.node.get_closest_marker("rest_pr_reads"):
        return
    from gbfleet import propose

    monkeypatch.setattr(propose, "pr_head_state", lambda *a, **k: propose.PrHead(False))


@pytest.fixture(autouse=True)
def no_probing_the_real_github_login(monkeypatch):
    """No test asks the real GitHub which login this host acts as, or when a spent
    budget resets (GRPH-2633).

    `until.run` binds the GitHub budget at start, which resolves the identity once through
    `gh api user`; a failure whose text names no reset reads `gh api rate_limit`. Unpinned,
    every run() test on a developer box with an authenticated gh makes a real API call —
    the same class as `no_asking_the_real_forge_about_ci`. A test of either probe patches
    `github_rate._probe_login` / `github_rate._probe_rate_reset` again.
    """
    from gbfleet import github_rate

    monkeypatch.setattr(github_rate, "_probe_login", lambda repo: None)
    monkeypatch.setattr(github_rate, "_probe_rate_reset", lambda limit: None)


@pytest.fixture(autouse=True)
def _clean_github_budget():
    """The GitHub budget is process state (GRPH-2633): a hold one test records must not
    gate the next test's gh calls. The recorder's own tests reset it again with a clock."""
    from gbfleet import github_rate

    github_rate.reset()
    yield
    github_rate.reset()


@pytest.fixture(autouse=True)
def _clean_github_token():
    """The App token is process state (GRPH-2632): a grant one test binds must not
    overlay the next test's gh or git calls."""
    from gbfleet import github_token

    github_token.reset()
    yield
    github_token.reset()


@pytest.fixture(autouse=True)
def _clean_gitlab_token():
    """The GitLab grant is process state too (GRPH-2862)."""
    from gbfleet import gitlab_remote

    gitlab_remote.reset()
    yield
    gitlab_remote.reset()


@pytest.fixture(autouse=True)
def no_sweeping_your_real_state(tmp_path_factory, monkeypatch):
    """No test may reap a worktree the developer's own supervisors recorded (GRPH-1011).

    `gbfleet mcp` and `gbfleet up` take no `--state`, so the tests that drive them through
    `cli.main` resolve the state directory the way the command does. Since GRPH-1011 that
    directory is not only read: `adopt.sweep` walks it and REMOVES every recorded worktree
    whose supervisor is gone, which is what `gc` is for. Left unpinned, `pytest` would tidy
    up the developer's abandoned clones as a side effect — invisible on a CI runner, whose
    state directory is empty, and 1.4 GB of deleted worktrees on the machine the item was
    measured on. Same class as `nowhere_near_your_home` below, and the same answer.

    Only `adopt`'s binding moves. `state_root()` itself stays under test in `test_hostos`,
    and a lock a test takes with `hold(repo)` and no state still lands where it always did.
    A test that wants the directory asks for this fixture by name.

    A subprocess is out of reach of a monkeypatch: `test_lock.MCP_ATTACH_SCRIPT` sets
    `TMPDIR` for the same reason.
    """
    from gbfleet import adopt

    home = tmp_path_factory.mktemp("gbfleet-state")
    monkeypatch.setattr(adopt, "state_root", lambda: home)
    return home


@pytest.fixture(autouse=True)
def nowhere_near_your_home(tmp_path_factory, monkeypatch):
    """No test may write a unit or a credential into the real `$HOME` (GRPH-844).

    Not hypothetical, and not caught by review: a sabotage run that disabled one guard in
    `service.install` left `~/.config/systemd/user/gbfleet-drain.service` and a key file on the
    developer's machine, and three later tests then failed because the world had changed under
    them. On a Linux box the same run would have installed a real service.

    So `CONFIG_DIR` and `unit_dir` point at a per-session temp tree for the whole suite. A test
    that wants to check a path's SHAPE asserts on the name, not on where its parent lives.
    """
    from gbfleet import service

    home = tmp_path_factory.mktemp("fake-home")
    monkeypatch.setattr(service, "CONFIG_DIR", home / "config")
    monkeypatch.setattr(service, "unit_dir", lambda kind: home / "units" / kind)
    monkeypatch.setattr(
        service, "env_path_for", lambda name: home / "config" / f"{name}.env")
    # Windows runner sources the env file; redirect it with the rest so a suite never
    # drops a `.cmd` into the real ~/.config (GRPH-852).
    monkeypatch.setattr(
        service, "runner_path_for", lambda name: home / "config" / f"{name}.cmd")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def _init(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("x\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "first")
    return root


def make_stub_binary(path: Path, prints: str = "", exit_code: int = 0) -> Path:
    """A stand-in for a vendor BINARY — a file the code under test will EXECUTE by path.

    `#!/bin/sh` is not a program on Windows. CreateProcess reports "%1 is not a valid
    Win32 application" (WinError 193), which accounted for 32 of this suite's 50 failures
    the first time it ran there (GRPH-588). A `.cmd` is the portable equivalent.

    **Returns the path to invoke, which on Windows is not the path passed in** — the
    extension is what makes the file executable, so callers must use the return value.

    For stand-ins the code runs as `[interpreter, script]` rather than by path, write a
    plain `.py` instead: there is no exec bit to set and no shebang to honour.
    """
    lines = [line for line in prints.splitlines() if line != ""] if prints else []
    if os.name == "nt":
        target = path.with_suffix(".cmd")
        body = "@echo off\n" + "".join(f"@echo {line}\n" for line in lines)
        body += f"@exit /b {exit_code}\n"
        target.write_text(body, encoding="utf-8")
        return target

    body = "#!/bin/sh\n" + "".join(f"echo '{line}'\n" for line in lines)
    body += f"exit {exit_code}\n"
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def console_script(name: str) -> Path:
    """Where pip put a console script.

    `.exe` on Windows — pip writes a real launcher there, not an extensionless shim, so
    asking for the bare name finds nothing and the test fails for a reason that has
    nothing to do with what it was checking (GRPH-588).
    """
    return Path(sys.executable).parent / (f"{name}.exe" if os.name == "nt" else name)


# How many fresh interpreters may start and exit in a row while the command under test
# shows no sign of life, and the pause before each one.
STALL_CONTROLS = 30
CONTROL_PAUSE_S = 1.0


def fresh_interpreter() -> None:
    """One unit of "what this host can do right now": start Python, exit."""
    subprocess.run([sys.executable, "-c", "pass"], check=True)


def run_to_exit(
    argv: list[str],
    out_dir: Path,
    *,
    pause: float = CONTROL_PAUSE_S,
    control: Callable[[], None] = fresh_interpreter,
) -> subprocess.CompletedProcess[str]:
    """Run a real process to its exit; fail only when it is stuck, not when the host is slow.

    GRPH-3066: `subprocess.run(timeout=30)` failed on a loaded CI host and could not say
    whether the command had hung or was just not being scheduled. So there is no limit on total
    time here. PYTHONVERBOSE makes the child write a line per import, which is its progress,
    and the yardstick is other processes on the same host: a child that writes nothing while
    `STALL_CONTROLS` fresh interpreters each start and finish is stalled. A slow host slows
    the yardstick too. The suite's per-test ceiling still bounds everything.
    """
    out, err = out_dir / "stdout", out_dir / "stderr"
    env = {**os.environ, "PYTHONVERBOSE": "1"}
    with out.open("wb") as o, err.open("wb") as e:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=o, stderr=e, env=env)
    seen, idle = -1, 0
    try:
        while True:
            try:
                child.wait(timeout=pause)
                break
            except subprocess.TimeoutExpired:
                pass
            written = out.stat().st_size + err.stat().st_size
            seen, idle = written, (idle + 1 if written == seen else 0)
            if idle >= STALL_CONTROLS:
                tail = err.read_text(encoding="utf-8", errors="replace")[-600:]
                pytest.fail(
                    f"{argv} stalled: {idle} fresh interpreters started and exited on this "
                    f"host while it made no progress. The last it wrote:\n{tail}"
                )
            control()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    return subprocess.CompletedProcess(
        argv, child.returncode,
        out.read_text(encoding="utf-8", errors="replace"),
        err.read_text(encoding="utf-8", errors="replace"),
    )


def make_stub_script(
    path: Path,
    *,
    prints: tuple[str, ...] = (),
    exit_code: int = 0,
    sleep: float = 0.0,
    numbered_lines: int = 0,
    touch: tuple[str, ...] = (),
) -> Path:
    """A stand-in the code under test runs as ARGV — `[interpreter, script]`.

    The sibling of `make_stub_binary`, for the other half of the problem. Where that one
    is handed to something that execs a path and therefore has to be a program, this one
    is named in an argv the test controls, so it can be a plain `.py`: no shebang to
    honour, no exec bit to set, and sleeping, looping and choosing an exit status are all
    just Python (GRPH-589).

    The shell scripts these replace expressed the same four things — print, exit, sleep,
    loop — in a language Windows has no interpreter for.
    """
    body = ["import sys, time"]
    if sleep:
        body.append(f"time.sleep({sleep})")
    for name in touch:
        body.append(f"open({name!r}, 'w').close()")
    for line in prints:
        body.append(f"print({line!r}, flush=True)")
    if numbered_lines:
        body.append(f"for i in range(1, {numbered_lines} + 1): print(f'line {{i}}', flush=True)")
    body.append(f"sys.exit({exit_code})")
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def stub_argv(path: Path) -> list[str]:
    """How to run a `make_stub_script` stub: through this interpreter, not by path."""
    return [sys.executable, str(path)]


def stub_command(path: Path, interpreter: Path | None = None) -> str:
    """The same, as a config string a test embeds in TOML.

    Quoted and forward-slashed: `shlex.split` eats backslashes as escapes, so a Windows
    interpreter path written raw arrives as `C:UsersAlex...`.
    """
    exe = Path(interpreter or sys.executable).as_posix()
    return f'"{exe}" "{Path(path).as_posix()}"'


def pid_alive(pid: int) -> bool:
    """Whether a process exists, on either platform.

    `os.kill(pid, 0)` is the POSIX idiom and raises `OSError: [WinError 87] The parameter
    is incorrect` on Windows — signal 0 is not a thing there. Several tests used it as a
    helper, so they failed for a reason unconnected to what they were testing
    (GRPH-588).
    """
    if os.name == "nt":
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in listed
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


@pytest.fixture
def stub_binary():
    """`make_stub_binary`, for tests that would rather take a fixture than an import."""
    return make_stub_binary


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A real repository with one commit, so `git worktree add` works."""
    return _init(tmp_path / "repo")


@pytest.fixture
def other_repo(tmp_path: Path) -> Path:
    return _init(tmp_path / "other")


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """A private state directory, so tests never touch the real one."""
    d = tmp_path / "state"
    d.mkdir()
    return d


@pytest.fixture
def linked_worktree(git_repo: Path, tmp_path: Path) -> Path:
    """A linked worktree of `git_repo` — what the supervisor itself creates."""
    wt = tmp_path / "wt-a"
    _git(git_repo, "worktree", "add", "-q", "-b", "gb/wave-a", str(wt))
    return wt


@pytest.fixture
def log_dir(tmp_path: Path) -> Path:
    d = tmp_path / "logs"
    d.mkdir()
    return d


@pytest.fixture
def scripts(tmp_path: Path) -> dict[str, Path]:
    """Stand-in vendor binaries. Real processes, real signals, real files.

    A mock cannot tell you that a full pipe wedges a child or that killing the leader
    leaves its helpers running, and both are the failure modes that matter here.
    """
    import sys

    made: dict[str, Path] = {}

    def write(name: str, body: str) -> Path:
        path = tmp_path / f"{name}.py"
        path.write_text(body, encoding="utf-8")
        made[name] = path
        return path

    write("sleeper", "import time\ntime.sleep(300)\n")

    # A worker that behaves: does a bit of work in its worktree, then exits. Exiting on
    # empty is the normal end of a run (D-c), not a failure.
    write(
        "works_then_exits",
        "import pathlib\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n",
    )

    write("exits_immediately", "pass\n")

    # A child that prints the result record `gbagent` actually prints (PRD-38 D3), so a wave
    # can be measured end to end rather than through a patched reader. GRPH-834.
    write(
        "reports_its_tokens",
        "import json, pathlib\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n"
        "print(json.dumps({'gbagent': {'turns': 3, 'tokens_in': 700, 'tokens_out': 400}}))\n",
    )

    # P30 D6: gbagent.loop EXIT_HANDOFF_FAILED / EXIT_STUCK. Distinct from a supervisor
    # crash — 70 is a failed run (item still claimed); 75 is a completed give-up.
    write(
        "exits_handoff_failed",
        "import pathlib, sys\n"
        "pathlib.Path('feature.py').write_text('x\\n')\n"
        "sys.exit(70)\n",
    )
    write(
        "exits_stuck",
        "import pathlib, sys\n"
        "pathlib.Path('feature.py').write_text('x\\n')\n"
        "sys.exit(75)\n",
    )

    # A child that is ALIVE and says nothing, which is the case the roster cannot
    # distinguish from a busy one and `progress` exists to surface (GRPH-579).
    write("silent_then_exits", "import time\ntime.sleep(1.5)\n")

    # The realistic stuck child: it worked, and then it stopped. Distinct from
    # `silent_then_exits`, which never wrote at all — that one exercises NEVER_WROTE and
    # leaves the numeric silence path untested, which sabotage caught (GRPH-579).
    write(
        "talks_then_stalls",
        "import sys, time\n"
        "sys.stdout.write('starting work\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(1.5)\n",
    )

    # ...and the one that comes back. A child quiet for a while and then productive
    # again must stop being reported as quiet, or the summary accuses a working child.
    # Held by the test, not by sleeps (GRPH-2476): quiet until `release`, then talking until
    # `done`. Both waits are counts of looks, not deadlines (see `HELD_LOOKS`): a 10 s cap
    # here would end the child before its talking phase on exactly the loaded host this
    # stand-in exists for. `HELD_LOOKS` only bounds a sabotaged run.
    # It must still be TALKING when it exits, not merely have talked once. A child that
    # speaks and then falls silent again for its last half-second is quiet at the end,
    # and reporting it is correct — the first version of this stand-in tested the
    # opposite of what it claimed.
    write(
        "stalls_then_talks",
        "import pathlib, sys, time\n"
        "here = pathlib.Path(__file__).resolve().parent\n"
        + held_until_released()
        + f"for _ in range({HELD_LOOKS}):\n"
        "    if (here / 'done').exists():\n"
        "        break\n"
        "    sys.stdout.write('back at work\\n')\n"
        "    sys.stdout.flush()\n"
        f"    time.sleep({HELD_LOOK})\n",
    )

    # ...and its control. Same lifetime, same exit, the only difference is that this one
    # produces output — so a test asserting the quiet one is reported has something to
    # compare against, rather than asserting a property nothing could fail.
    write(
        "chatty_then_exits",
        "import sys, time\n"
        "end = time.time() + 1.5\n"
        "while time.time() < end:\n"
        "    sys.stdout.write('working\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.05)\n",
    )

    # Long enough for the supervisor's wait loop to poll several times, short enough
    # that the wave ends on its own. `works_then_exits` is gone before the loop runs at
    # all, which makes it useless for anything about what happens WHILE a child works.
    write(
        "works_then_waits",
        "import pathlib, time\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n"
        "time.sleep(1.5)\n",
    )

    # A builder that stays alive until the test lets it go, so "X happened while the
    # builder was still running" is an ordering fact, not a wall-clock budget a loaded
    # CI host can blow (GRPH-1536). It notes its own exit next to itself. It gives up
    # after `HELD_LOOKS` looks, which only a sabotaged run or a forgotten release reaches.
    write(
        "works_until_released",
        "import pathlib, time\n"
        "here = pathlib.Path(__file__).resolve().parent\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n"
        + held_until_released()
        + "(here / 'builder-exited').write_text('', encoding='utf-8')\n",
    )

    # `talks_then_stalls` held open by the test instead of by a 1.5 s budget (GRPH-1608).
    # Silence is counted from the supervisor SAMPLE that first saw the output, not from
    # the write, so on a loaded host the first sample can land late enough that no later
    # one fits inside a fixed stall. This one stays quiet until the test has seen the
    # quiet reported; `HELD_LOOKS` only bounds a sabotaged run.
    write(
        "talks_until_released",
        "import pathlib, sys, time\n"
        "here = pathlib.Path(__file__).resolve().parent\n"
        "sys.stdout.write('starting work\\n')\n"
        "sys.stdout.flush()\n"
        + held_until_released(),
    )

    # `silent_then_exits` held open by the test instead of by a 1.5 s budget (GRPH-1715).
    # It writes nothing and stays alive until the test releases it, so "a live child that
    # has said nothing" is a state the test waits for, not a window a slow runner can miss.
    # `HELD_LOOKS` only bounds a sabotaged run.
    write(
        "silent_until_released",
        "import pathlib, time\n"
        "here = pathlib.Path(__file__).resolve().parent\n"
        + held_until_released(),
    )

    # Leaves an uncommitted diff and keeps running, so a partition can interrupt it with
    # work in the tree — the case where "the work survives, the claim does not" has
    # something to survive.
    write(
        "writes_then_sleeps",
        "import pathlib, time\n"
        "pathlib.Path('half-done.py').write_text('half a thought\\n', encoding='utf-8')\n"
        "time.sleep(300)\n",
    )

    # Reports where it was actually started, so the cwd assertion is not a value
    # compared against itself. /proc does not exist on macOS.
    write(
        "says_where_it_is",
        "import os, sys, time\n"
        "print(os.getcwd(), flush=True)\n"
        "print(os.environ.get('GBFLEET_PROBE', ''), flush=True)\n"
        "time.sleep(300)\n",
    )

    write("exits_badly", "import sys\nsys.stderr.write('adapter blew up\\n')\nsys.exit(3)\n")

    # Distinguishes a polite stop from a hard kill, which a plain sleeper cannot: it
    # dies to both, so a test using one cannot tell whether the grace period happened.
    #
    # SIGBREAK as well as SIGTERM. There is no SIGTERM on Windows — the graceful step is
    # CTRL_BREAK — so a stand-in that trapped only SIGTERM exited with
    # STATUS_CONTROL_C_EXIT (0xC000013A) instead of on its own terms, and the test read
    # that as "never got the chance" when it plainly had (GRPH-588).
    write(
        "notes_sigterm",
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "def bye(*a):\n"
        "    Path(sys.argv[1]).write_text('sigterm', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, bye)\n"
        "if hasattr(signal, 'SIGBREAK'):\n"
        "    signal.signal(signal.SIGBREAK, bye)\n"
        "print('ready', flush=True)\n"
        "while True: time.sleep(0.05)\n",
    )

    write(
        "ignores_sigterm",
        "import signal, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: None)\n"
        "if hasattr(signal, 'SIGBREAK'):\n"
        "    signal.signal(signal.SIGBREAK, lambda *a: None)\n"
        "print('ready', flush=True)\n"
        "while True: time.sleep(0.1)\n",
    )

    write(
        "spawns_a_helper",
        "import subprocess, sys, time\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "print(kid.pid, flush=True)\n"
        "time.sleep(300)\n",
    )

    write(
        "very_chatty",
        "import sys, time\n"
        "sys.stderr.write('x' * 1_000_000)\n"
        "sys.stderr.flush()\n"
        "print('still here', flush=True)\n"
        "time.sleep(300)\n",
    )

    return {"python": Path(sys.executable), **made}


@pytest.fixture(autouse=True)
def _quiet_github_budget(monkeypatch, tmp_path_factory):
    """No test asks `gh api rate_limit`, and no auth or listing cache leaks across tests.

    An unread snapshot is None. A cycle that did not read the limit must not log a
    spend of zero (GRPH-2635).
    """
    from gbfleet import github_budget, github_etags

    github_budget.reset()
    # GRPH-3384: stored GitHub answers go to a temp tree, never the real `~/.graphban`.
    store = tmp_path_factory.getbasetemp() / "github-reads" / uuid.uuid4().hex
    monkeypatch.setattr(github_etags, "root", lambda: store)
    # GRPH-3692: the label passes drains share, likewise; and no setting from the shell.
    from gbfleet import pr_labels

    labels = tmp_path_factory.getbasetemp() / "pr-labels" / uuid.uuid4().hex
    monkeypatch.setattr(pr_labels, "root", lambda: labels)
    monkeypatch.delenv(pr_labels.SETTING, raising=False)
    monkeypatch.setattr(github_budget, "snapshot", lambda _repo: None)
    yield
    github_budget.reset()
