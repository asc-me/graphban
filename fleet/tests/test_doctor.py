"""GRPH-599: the preflight, and its one rule.

`up` and `stdio` both begin by creating worktrees and spending money. Every trap found
while porting this to Windows is one an operator meets on their first run, and several
are silent or attributed to the wrong component. None of them needs a child running to
be answerable.

**The rule these tests exist to hold down: a check that could not run is not a check
that passed.** Two outcomes force every unanswerable question into one of the answers,
and this repository's whole catalogue of defects is what that costs — a skip that reads
as verified, an absent file that reads as a clean tree, a `0o600` that means nothing on
the platform it was printed on. So there are three, and `UNKNOWN` is neither counted as
success nor left out of the summary.

The module earned its keep before it had tests: on its first run it found GRPH-600, a
regression that made the supervisor unable to take its own lock, and reported it as
`UNKNOWN` rather than `PASS`.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import doctor  # noqa: E402
from gbfleet.cli import main, read_seats  # noqa: E402
from gbfleet.client import Graphban  # noqa: E402
from gbfleet.doctor import FAIL, PASS, UNKNOWN, Report  # noqa: E402
from gbfleet.lock import hold  # noqa: E402
from gbfleet.state import lock_path, repo_root  # noqa: E402


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout


def _status(report: Report, name: str) -> str:
    """The outcome for one check, or a failure that says the check is MISSING.

    `next(...)` on its own raises `StopIteration`, which is how a check that was never
    reported at all arrives looking like a broken iterator. That is what CI showed when
    `check_adapter` returned early on an uninstalled vendor and the debug line was never
    added — the test failed for the right reason and said the wrong thing.
    """
    for finding in report.findings:
        if finding.name == name:
            return finding.status
    raise AssertionError(
        f"no check named {name!r} was reported at all. Present: "
        f"{[f.name for f in report.findings]}"
    )


def _grok_probe_answered(binary, reported):
    """A stand-in for the headless MCP call. These tests are not about that call,
    and the real one starts grok."""
    from gbfleet.adapters.grok import McpProbe
    return McpProbe(called=True)


def _run(repo: Path, **kw) -> Report:
    if kw.get("adapter") == "grok" and "grok_probe" not in kw:
        kw["grok_probe"] = _grok_probe_answered
    return doctor.run(repo=repo, out=io.StringIO(), **kw)


# --- the rule ------------------------------------------------------------------------

def test_every_finding_carries_one_of_the_three_outcomes(git_repo: Path):
    report = _run(git_repo)
    assert report.findings, "the doctor reported nothing at all"
    for finding in report.findings:
        assert finding.status in (PASS, FAIL, UNKNOWN), (
            f"{finding.name} reported {finding.status!r}, which is not an outcome"
        )


def test_unknown_does_not_count_as_ok_in_the_summary(git_repo: Path):
    """A summary reading "0 failed" while three questions went unanswered is the exact
    shape this module exists to avoid."""
    out = io.StringIO()
    report = Report()
    report.add("something checkable", PASS)
    report.add("something that could not be checked", UNKNOWN, "no network")
    report.render(out)
    printed = out.getvalue()

    assert "1 ok, 0 failed, 1 unknown" in printed, printed
    assert "unknown is not ok" in printed, (
        "the summary counted an unanswered question without saying it was unanswered"
    )


def test_unknown_alone_does_not_stop_a_run(git_repo: Path):
    """Deliberate. Refusing to start because a check could not be MADE would ground the
    fleet on a slow network or an unreadable temp directory — so it is printed loudly
    and the operator decides."""
    report = Report()
    report.add("unanswerable", UNKNOWN, "no server given")
    assert report.ok is True
    report.add("broken", FAIL, "a real problem")
    assert report.ok is False


# --- the traps it exists to catch ----------------------------------------------------

def test_a_repo_that_commits_a_seat_path_fails(git_repo: Path):
    """GRPH-581, front-loaded. Today this refuses at worktree creation — after the run
    has started and after the operator has committed to it."""
    target = git_repo / ".grok"
    target.mkdir()
    (target / "config.toml").write_text('[permission]\ndeny = ["Bash"]\n', encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-qm", "team grok config")

    report = _run(git_repo)
    assert _status(report, "repository does not commit a seat path") == FAIL
    assert not report.ok


def test_a_clean_repo_passes_that_check(git_repo: Path):
    """The control. A check that failed every repository would be worse than none."""
    report = _run(git_repo)
    assert _status(report, "repository does not commit a seat path") == PASS


def test_a_repo_with_no_commits_is_unknown_rather_than_clean(tmp_path: Path):
    """There is nothing to look at yet, which is not the same as having looked and found
    nothing — and it is the second reading that would let a committed seat path through
    on the next commit."""
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q", "-b", "main")

    report = _run(empty)
    assert _status(report, "repository does not commit a seat path") == UNKNOWN


def test_a_missing_api_key_fails_and_leaves_the_server_unknown(git_repo: Path):
    """Not PASS, and not silence. The server was never asked, so nothing is known about
    it, and saying so is the point."""
    report = _run(git_repo, server="https://graphban.invalid", api_key=None)
    assert _status(report, "api key") == FAIL
    assert _status(report, "server reachable") == UNKNOWN, (
        "the key was missing so the server was never contacted, and the report claimed "
        "to know something about it anyway"
    )


def test_an_unreachable_server_fails(git_repo: Path, monkeypatch):
    def unreachable(self, tool, /, **arguments):
        from gbfleet.client import ServerUnreachable

        raise ServerUnreachable("no route to host")

    monkeypatch.setattr(Graphban, "call", unreachable)
    report = _run(git_repo, server="https://graphban.invalid", api_key="k")
    assert _status(report, "server reachable") == FAIL


def test_a_reachable_server_passes(git_repo: Path, monkeypatch):
    """The control on the one above, and on the key check: without it, a doctor that
    reported every server unreachable would look just as correct."""
    monkeypatch.setattr(Graphban, "call", lambda self, tool, /, **kw: {"agents": []})
    report = _run(git_repo, server="https://graphban.invalid", api_key="k")
    assert _status(report, "server reachable") == PASS
    assert _status(report, "api key") == PASS


def test_an_adapter_without_a_debug_flag_is_unknown_not_pass(git_repo: Path):
    """`cursor-agent` and `gbagent` have no debug flag. An operator who reads a green
    line here and then turns `--debug` on would be reading an empty log wondering why.

    Deliberately does NOT require the vendor to be installed. The first version passed
    on my machine and failed in CI for that reason — and the fix was in the product, not
    here: whether a vendor has a debug flag is a property of the adapter, and an operator
    choosing between vendors wants it before installing one.
    """
    report = _run(git_repo, adapter="cursor-agent")
    status = _status(report, "adapter cursor-agent supports --debug")
    assert status == UNKNOWN, f"reported {status}, so --debug looks available when it is not"


def test_debug_support_is_reported_even_when_the_binary_is_missing(git_repo: Path, monkeypatch):
    """The property CI actually caught. `resolve` failing must not take the answer with
    it — that is the moment the answer is most wanted."""
    from gbfleet import doctor as doctor_mod
    from gbfleet.adapters import AdapterUnavailable

    def missing(name, **kw):
        raise AdapterUnavailable(f"{name}: not installed here")

    monkeypatch.setattr(doctor_mod, "resolve", missing)

    report = _run(git_repo, adapter="grok")
    assert _status(report, "adapter grok") == FAIL, "an absent binary should still fail"
    assert _status(report, "adapter grok supports --debug") == PASS, (
        "the binary was missing and the doctor forgot whether the vendor can do debug "
        "at all — which it knows without looking at any binary"
    )


def test_an_unknown_adapter_name_fails(git_repo: Path):
    report = _run(git_repo, adapter="not-a-vendor")
    assert _status(report, "adapter") == FAIL
    assert not report.ok


def test_a_missing_seats_file_fails_and_an_empty_one_too(git_repo: Path, tmp_path: Path):
    """An empty seats file spawns nothing and reports nothing, which is the quietest
    possible way for a wave to do nothing at all."""
    assert _status(_run(git_repo, seats_file=str(tmp_path / "nope")), "seats file") == FAIL

    empty = tmp_path / "empty.txt"
    empty.write_text("\n\n", encoding="utf-8")
    assert _status(_run(git_repo, seats_file=str(empty)), "seats file") == FAIL

    real = tmp_path / "seats.txt"
    real.write_text("CODE-1\nCODE-2\n", encoding="utf-8")
    report = _run(git_repo, seats_file=str(real))
    assert _status(report, "seats file") == PASS


def test_a_seats_file_of_only_comments_fails_the_same_way_up_does(
    git_repo: Path, tmp_path: Path,
):
    """THE CALL. `read_seats` skips `#` comments; doctor used to count them, so a
    first-run trap `up` exits 2 on was reported as passed (GRPH-599)."""
    comments = tmp_path / "seats.txt"
    comments.write_text("# CODE-1\n  # CODE-2\n\n", encoding="utf-8")

    assert read_seats(str(comments), "http://gb.invalid", "k") == []
    report = _run(git_repo, seats_file=str(comments))
    assert _status(report, "seats file") == FAIL
    assert not report.ok
    assert main(["doctor", "--repo", str(git_repo), "--seats-file", str(comments)]) == 1


def test_a_mistyped_seats_line_fails_doctor_the_same_way_up_does(
    git_repo: Path, tmp_path: Path,
):
    """Same rule as `up` (`read_seats` → `parse_seat_line`): a line `up` exits 2 on must
    not be counted as a seat here, or doctor passes a file the wave then refuses."""
    bad = tmp_path / "seats.txt"
    bad.write_text("CODE-1 itm=GRPH-755\n", encoding="utf-8")
    with pytest.raises(ValueError):
        read_seats(str(bad), "http://gb.invalid", "k")
    report = _run(git_repo, seats_file=str(bad))
    assert _status(report, "seats file") == FAIL
    assert any(f.name == "seats file" and "itm=GRPH-755" in f.detail for f in report.findings)

    bound = tmp_path / "bound.txt"
    bound.write_text("CODE-1 item=GRPH-755\nCODE-2 role=reviewer\n", encoding="utf-8")
    assert _status(_run(git_repo, seats_file=str(bound)), "seats file") == PASS


def test_a_held_lock_fails_and_names_the_holder(git_repo: Path):
    """THE CALL. The held-lock FAIL path was untested, which is how the lock wipe
    shipped: doctor used `hold()`, released cleanly, and truncated a crash record
    a live supervisor had not written yet — or one a dead one had (GRPH-599)."""
    with hold(git_repo) as acquired:
        report = _run(git_repo)
        assert _status(report, "supervisor lock is free") == FAIL
        finding = next(f for f in report.findings if f.name == "supervisor lock is free")
        assert str(acquired.holder.pid) in finding.detail
        assert not report.ok
        # Asking must not become holding: the live record stays the live record.
        on_disk = json.loads(acquired.path.read_text(encoding="utf-8"))
        assert on_disk["pid"] == acquired.holder.pid == os.getpid()


def test_doctor_does_not_wipe_a_crash_record(git_repo: Path):
    """Reproduced the bounce: planted holder JSON, doctor.run left the lock file
    empty, subsequent hold() had takeover is None, adopt.recover never runs."""
    path = lock_path(repo_root(git_repo))
    planted = json.dumps(
        {
            "pid": 99999,
            "repo": str(repo_root(git_repo)),
            "acquired_at": "2026-01-01T00:00:00+00:00",
            "version": "test",
        }
    )
    path.write_text(planted, encoding="utf-8")
    try:
        report = _run(git_repo)
        assert _status(report, "supervisor lock is free") == PASS, (
            "the flock is free — a leftover crash record is not a live holder"
        )
        assert path.read_text(encoding="utf-8").strip() == planted, (
            "doctor cleared the crash record; the next up would start blind"
        )

        with hold(git_repo) as acquired:
            assert acquired.takeover is not None, (
                "doctor.run left the lock empty, so the next supervisor would not "
                "adopt — adopt.recover never runs"
            )
            assert acquired.takeover.holder is not None
            assert acquired.takeover.holder.pid == 99999
    finally:
        path.unlink(missing_ok=True)


def test_a_directory_that_cannot_be_written_fails(git_repo: Path, tmp_path: Path):
    """The workspace is where every worktree goes."""
    blocker = tmp_path / "blocked"
    blocker.write_text("i am a file, not a directory", encoding="utf-8")
    report = _run(git_repo, workspace=blocker)
    assert _status(report, "workspace is writable") == FAIL


# --- the exit code -------------------------------------------------------------------

def test_the_command_exits_non_zero_only_on_a_real_failure(git_repo: Path, capsys, monkeypatch):
    monkeypatch.setattr(doctor, "check_gh_login", lambda report: None)  # host's gh login is not under test
    monkeypatch.setattr(doctor, "check_gh_version", lambda report: None)  # nor the host's gh version
    assert main(["doctor", "--repo", str(git_repo)]) == 0
    captured = capsys.readouterr().out
    assert "UNKNOWN" in captured, "a run with no server or adapter claimed to know everything"

    target = git_repo / ".cursor"
    target.mkdir()
    (target / "mcp.json").write_text("{}", encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-qm", "committed seat path")

    assert main(["doctor", "--repo", str(git_repo)]) == 1


def test_the_report_names_a_remedy_for_what_it_refuses(git_repo: Path):
    """A preflight that says "no" without saying "instead" has moved the operator's
    problem rather than solved it."""
    report = _run(git_repo, server="https://x.invalid", api_key=None)
    failed = [f for f in report.findings if f.status == FAIL]
    assert failed
    for finding in failed:
        assert finding.remedy, f"{finding.name} failed and offered nothing to do about it"


def test_the_supervision_mode_line_puts_until_on_the_deterministic_side(git_repo: Path):
    """PRD-39 D-e. `until` runs a wave with no LLM in it — that is its reason to exist — so
    it is deterministic, beside `up`. `driven` is a planner holding `gbfleet mcp`. The first
    version of this line said the opposite, and a doctor that misnames the cheap mode sends
    an operator to the expensive one."""
    report = _run(git_repo)
    line = next(f.detail for f in report.findings if f.name == "supervision mode")
    det, drv = line.split(";")
    assert "until" in det and "up" in det and "no LLM" in det, det
    assert "mcp" in drv and "until" not in drv, drv



# --- a sandboxed parent is every child's sandbox (GRPH-838) --------------------------

@pytest.fixture
def no_claude_token(monkeypatch):
    for name in doctor.CLAUDE_TOKEN_ENVS:
        monkeypatch.delenv(name, raising=False)


def _sandboxed(monkeypatch, answer):
    monkeypatch.setattr(doctor.hostos, "sandboxed", lambda: answer)


def test_no_sandbox_is_a_pass(git_repo: Path, monkeypatch):
    _sandboxed(monkeypatch, False)
    assert _status(_run(git_repo, adapter="claude"), "kernel sandbox") == PASS


def test_a_platform_that_cannot_be_asked_is_unknown_not_clean(git_repo: Path, monkeypatch):
    """The rule again. Linux has no query for Landlock; reporting PASS there would be the
    skip-that-reads-as-verified this module exists to refuse."""
    _sandboxed(monkeypatch, None)
    assert _status(_run(git_repo, adapter="claude"), "kernel sandbox") == UNKNOWN


def test_a_sandboxed_parent_fails_the_vendors_measured_to_die_in_one(
        git_repo: Path, monkeypatch, no_claude_token):
    """Measured 2026-09-10 under `grok --sandbox workspace`: claude read 'Not logged in' on a
    logged-in machine (the Keychain is unreachable from inside, and no path grant restores
    it); qwen-code and cursor-agent died writing their own home directories. Each is a FAIL
    that names the vendor's own symptom, so an operator reading a child's stderr later
    recognises it. Sabotage: report PASS here and the first wave dies four different ways."""
    _sandboxed(monkeypatch, True)

    claude = next(f for f in _run(git_repo, adapter="claude").findings
                  if f.name == "kernel sandbox")
    assert claude.status == FAIL
    assert "Not logged in" in claude.detail
    assert "CLAUDE_CODE_OAUTH_TOKEN" in claude.remedy

    for vendor, symptom in (("qwen-code", ".qwen"), ("cursor-agent", ".cursor/projects")):
        found = next(f for f in _run(git_repo, adapter=vendor).findings
                     if f.name == "kernel sandbox")
        assert found.status == FAIL, vendor
        assert symptom in found.detail, vendor
        assert 'extends = "workspace"' in found.remedy, "the remedy is the measured recipe"
        assert ".qwen" in found.remedy and ".cursor" in found.remedy


def test_a_claude_child_with_a_token_in_its_environment_passes(git_repo: Path, monkeypatch):
    """The one login a sandbox cannot hide. Presence only — the value is never read into
    the report."""
    _sandboxed(monkeypatch, True)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-not-a-real-token")

    found = next(f for f in _run(git_repo, adapter="claude").findings
                 if f.name == "kernel sandbox")
    assert found.status == PASS
    assert "not-a-real-token" not in found.detail + found.remedy


def test_a_grok_child_passes_because_the_adapter_launches_it_sandbox_off(
        git_repo: Path, monkeypatch):
    _sandboxed(monkeypatch, True)
    found = next(f for f in _run(git_repo, adapter="grok").findings
                 if f.name == "kernel sandbox")
    assert found.status == PASS
    assert "--sandbox off" in found.detail


def test_an_unmeasured_vendor_and_no_vendor_are_unknown(git_repo: Path, monkeypatch):
    """gbagent has not been run under a sandbox; saying PASS or FAIL for it would be a
    guess wearing a verdict. And with no adapter named there is nothing to judge."""
    _sandboxed(monkeypatch, True)
    assert _status(_run(git_repo, adapter="gbagent"), "kernel sandbox") == UNKNOWN
    assert _status(_run(git_repo), "kernel sandbox") == UNKNOWN


# --- how much room the machine has (GRPH-842) --------------------------------------


def _memory_finding(report: Report):
    return next(f for f in report.findings if f.name == "memory headroom")


def test_a_roomy_machine_passes_and_says_how_many_fit(monkeypatch):
    from gbfleet import headroom, hostos

    monkeypatch.setattr(
        hostos, "available_memory",
        lambda: headroom.RESERVE + 4 * headroom.DEFAULT_CHILD_MEMORY,
    )
    report = Report()
    doctor.check_memory(report)
    finding = _memory_finding(report)
    assert finding.status == PASS
    assert "room for 4" in finding.detail


def test_an_unmeasurable_host_is_unknown_not_pass(monkeypatch):
    """The reading that would otherwise pass for a roomy machine."""
    from gbfleet import hostos

    monkeypatch.setattr(hostos, "available_memory", lambda: None)
    report = Report()
    doctor.check_memory(report)
    assert _memory_finding(report).status == UNKNOWN
    assert not report.failed, "an unaskable host must not ground the fleet"


def test_a_full_machine_is_unknown_and_never_fail(monkeypatch):
    """FAIL would stop a run the gate itself would have allowed — one child always runs."""
    from gbfleet import headroom, hostos

    monkeypatch.setattr(hostos, "available_memory", lambda: headroom.RESERVE)
    report = Report()
    doctor.check_memory(report)
    finding = _memory_finding(report)
    assert finding.status == UNKNOWN
    assert "room for 0" in finding.detail
    assert report.ok


# --- whether anything supervises the supervisor (GRPH-844) --------------------------


def _service_finding(report: Report):
    return next(f for f in report.findings if f.name.startswith("fleet service"))


def _state(**kw):
    from gbfleet import service as service_mod

    base = dict(name="drain", kind="systemd", installed=True, running=True,
                unit_path=Path("/tmp/gbfleet-drain.service"), path_env="/usr/bin", linger=True)
    base.update(kw)
    return service_mod.Status(**base)


def _pretend(monkeypatch, state, *, kind="systemd", names=("drain",)):
    """A host with a supervisor and these drains on it."""
    from gbfleet import service as service_mod

    monkeypatch.setattr(service_mod, "host", lambda: service_mod.Host(kind))
    monkeypatch.setattr(service_mod, "installed_names", lambda k="": list(names))
    monkeypatch.setattr(service_mod, "status", lambda name, kind="": state)


def test_no_service_installed_is_a_pass(monkeypatch):
    """Running `until` in a terminal is a legitimate way to work; failing it is noise."""
    from gbfleet import service as service_mod

    _pretend(monkeypatch, _state(installed=False, running=None), names=())
    report = Report()
    doctor.check_service(report)
    assert _service_finding(report).status == PASS


def test_a_host_with_no_supervisor_is_unknown(monkeypatch):
    from gbfleet import service as service_mod

    monkeypatch.setattr(service_mod, "host",
                        lambda: service_mod.Host("", "no systemctl on PATH"))
    report = Report()
    doctor.check_service(report)
    assert _service_finding(report).status == UNKNOWN
    assert report.ok, "an unaskable host must not ground the fleet"


def test_a_service_installed_and_not_running_fails(monkeypatch):
    """A loaded job that has exited keeps the not-running reading (GRPH-1853).

    `not_loaded` stays false: launchd listed the label, or systemd had the unit
    loaded. Sabotage that treats every stopped drain as not loaded fails this.
    """
    from gbfleet import service as service_mod

    _pretend(monkeypatch, _state(running=False, last_exit=1, detail="failed"))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == FAIL
    assert "installed and NOT running" in finding.detail
    assert "not loaded" not in finding.detail
    assert "loads and dies" in finding.remedy


def test_a_not_loaded_unit_is_not_a_unit_that_loads_and_dies(monkeypatch):
    """GRPH-1853. The unit file exists and status says not loaded: no job, so
    KeepAlive and Restart= never fire.

    Sabotage: skip the `not_loaded` branch in `_one_service`. This then reads
    FAIL "installed and NOT running" and the loads-and-dies remedy, and the
    install command is gone.
    """
    _pretend(monkeypatch, _state(
        running=False, last_exit=None, detail="not loaded", not_loaded=True,
    ))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == FAIL
    assert "installed but not loaded" in finding.detail
    assert "will not restart" in finding.detail
    assert "gbfleet service install --name drain" in finding.detail
    assert "gbfleet service install --name drain" in finding.remedy
    assert "loads and dies" not in finding.remedy
    assert "installed and NOT running" not in finding.detail


def test_a_running_service_with_no_path_fails(monkeypatch):
    """Up is not working. A service with an empty PATH resolves no adapter, ever."""
    from gbfleet import service as service_mod

    _pretend(monkeypatch, _state(path_env=""))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == FAIL and "PATH" in finding.detail


def test_a_running_service_without_linger_is_unknown_not_pass(monkeypatch):
    """It is running now and gone at logout; 'does this survive me' was never established."""
    from gbfleet import service as service_mod

    _pretend(monkeypatch, _state(linger=False))
    report = Report()
    doctor.check_service(report)
    assert _service_finding(report).status == UNKNOWN
    assert report.ok


def test_a_running_service_with_linger_passes(monkeypatch):
    from gbfleet import service as service_mod

    _pretend(monkeypatch, _state())
    report = Report()
    doctor.check_service(report)
    assert _service_finding(report).status == PASS


def test_every_installed_drain_is_reported_not_just_the_default_name(monkeypatch):
    """The hole this closes: `--name nightly` and forget, and `doctor` says none installed."""
    from gbfleet import service as service_mod

    monkeypatch.setattr(service_mod, "host", lambda: service_mod.Host("systemd"))
    monkeypatch.setattr(service_mod, "installed_names", lambda k="": ["nightly"])
    # Keyed on the NAME it is asked about, or a check that fell back to the default name
    # would still be handed the broken drain and still look right.
    monkeypatch.setattr(
        service_mod, "status",
        lambda name, kind="": _state(name="nightly", running=False, last_exit=2,
                                     detail="failed")
        if name == "nightly" else _state(name=name, installed=False, running=None))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.name == "fleet service (nightly)", (
        "asking about the default name reports a clean box beside a broken drain"
    )
    assert finding.status == FAIL


def test_an_idle_drain_passes_the_doctor(monkeypatch):
    """Most of every cycle. A FAIL here is a check an operator learns to ignore."""
    _pretend(monkeypatch, _state(running=False, last_exit=0))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == PASS
    assert "idle between runs" in finding.detail


@pytest.mark.parametrize("reason,unready,says", [
    ("unready", 2, "2 line item(s)"),
    ("", 0, "reason unknown"),
])
def test_an_unsettled_exit_0_is_unknown_not_a_crash(monkeypatch, reason, unready, says):
    """GRPH-1698: exit 0 with `reason: unready` or no reason is not idle, and not dead.

    Sabotage: drop the `unsettled` branch in `_one_service` and this reads FAIL
    "installed and NOT running".
    """
    _pretend(monkeypatch, _state(running=False, last_exit=0, run_reason=reason,
                                 unready=unready))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == UNKNOWN
    assert says in finding.detail and "NOT running" not in finding.detail


def test_a_merge_pending_exit_0_is_not_a_drained_queue(monkeypatch):
    """GRPH-1818. Doctor must not PASS an exit-0 merge-pending drain as idle.

    Sabotage: drop the ``unsettled`` branch in ``_one_service`` and this reads FAIL
    "installed and NOT running", with no merge-pending in the detail.
    """
    _pretend(monkeypatch, _state(running=False, last_exit=0, run_reason="merge-pending"))
    report = Report()
    doctor.check_service(report)
    finding = _service_finding(report)
    assert finding.status == UNKNOWN
    assert "merge-pending" in finding.detail
    assert "idle between runs" not in finding.detail
    assert "NOT running" not in finding.detail
    assert "drained" not in finding.detail
    assert "until --line" not in finding.remedy


# ---- GRPH-2462: the doctor's tests start no vendor CLI installed on the machine ---------------

def test_the_doctor_asks_about_every_installed_vendor_cli_and_starts_none(
    git_repo: Path, installed_vendor_clis: Path, vendor_binary_sentinel, monkeypatch,
):
    """`doctor.run()` reaches the installed-model probe, and in this suite the probe is stubbed.

    Before GRPH-2462 every `doctor.run()` in this file ran the developer's own `cursor-agent
    --list-models`, `grok models` and the rest and waited on each: 20-64s a test, and a result
    that depended on what the machine had installed. `installed_vendor_clis` puts a stand-in
    for every vendor CLI on PATH, so this fails on a CI runner that has none of them too.

    Sabotage: drop `stub_vendor_probe` from `no_host_vendor_binaries` in conftest.py and this
    fails with `test executed a host vendor binary`, as does every other `doctor.run()` test
    here on a machine with a vendor CLI installed.
    """
    from gbfleet import adapters

    asked: list[tuple[Path, tuple[str, ...]]] = []
    fixed_answer = adapters._run_version

    def recorded(binary, argv):
        asked.append((Path(binary), tuple(argv)))
        return fixed_answer(binary, argv)

    monkeypatch.setattr(adapters, "_run_version", recorded)
    doctor.run(repo=git_repo, out=io.StringIO())

    # The probe was reached and it was about the installed CLIs. Without this the test
    # also passes on a doctor that never looked, which is a clean result nobody earned.
    probed = {binary for binary, _ in asked}
    assert probed, "doctor.run() never asked a vendor CLI anything"
    assert all(binary.parent == installed_vendor_clis for binary in probed), probed
    versions = {tuple(a.version_argv) for a in adapters.ADAPTERS.values()}
    assert any(argv not in versions for _, argv in asked), (
        f"only versions were asked, never a model listing: {asked}")
    assert vendor_binary_sentinel == []


def test_a_doctor_test_that_starts_an_installed_vendor_cli_fails(
    installed_vendor_clis: Path, vendor_binary_sentinel,
):
    """The sentinel itself: it refuses the start, and it remembers it for teardown.

    Teardown is the part that matters. `matrix.installed_checker` swallows whatever
    `known_models` raises ("cannot be asked"), so a refusal raised inside the probe never
    reaches the test that caused it. Sabotage: make `GuardedPopen` call `super().__init__`
    without looking and the stand-in runs.
    """
    import shutil

    binary = shutil.which("cursor-agent")
    assert binary and Path(binary).parent == installed_vendor_clis
    with pytest.raises(AssertionError, match="test executed a host vendor binary"):
        subprocess.run([binary, "--list-models"], capture_output=True, text=True)
    assert len(vendor_binary_sentinel) == 1 and "--list-models" in vendor_binary_sentinel[0]
    # Emptied on purpose: left in place, the fixture's teardown fails this test too.
    vendor_binary_sentinel.clear()


def test_push_dry_run_lines_differ_for_denied_and_ahead():
    from gbfleet import doctor

    denied = doctor.classify_push(128, "git@github.com: Permission denied (publickey).")
    ahead = doctor.classify_push(1, "! [rejected] main -> main (fetch first)")
    assert denied[0] == doctor.FAIL and "rejected the key" in denied[1]
    assert ahead[0] == doctor.FAIL and "ahead" in ahead[1]
    assert denied[1] != ahead[1]
    assert doctor.classify_push(0, "")[0] == doctor.PASS


def test_run_with_a_remote_dry_runs_the_push_and_does_not_print_the_remote_text(
        git_repo: Path, monkeypatch):
    """GRPH-2554. `classify_push` can be right while `run` never calls it, and the report
    then has no line at all — a clean doctor that never tried to push.

    A repo with a remote runs `git push --dry-run`. Permission denied and fetch-first are
    different sentences. Git's own text can carry a key, so none of it is printed.

    Sabotage: delete `check_push(report, root)` from `run` and the finding is absent.
    """
    _git(git_repo, "remote", "add", "origin", "git@github.com:example/graphban.git")
    secret = "BEGIN-OPENSSH-PRIVATE-KEY-not-real"
    answers = {
        "denied": (128, "git@github.com: Permission denied (publickey).\n" + secret),
        "ahead": (1, "! [rejected] main -> main (fetch first)\n" + secret),
    }
    pushed: list[tuple[list[str], Path, str | None]] = []
    real_run = doctor.subprocess.run

    def fake_run(argv, *args, **kwargs):
        cmd = list(argv)
        if cmd[:2] == ["git", "push"]:
            env = kwargs.get("env") or {}
            pushed.append((cmd, Path(kwargs["cwd"]), env.get("GIT_TERMINAL_PROMPT")))
            code, text = answers[fake_run.case]
            return subprocess.CompletedProcess(cmd, code, "", text)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(doctor.subprocess, "run", fake_run)

    def once(case: str) -> tuple[Report, str]:
        fake_run.case = case
        out = io.StringIO()
        return doctor.run(repo=git_repo, out=out), out.getvalue()

    denied, denied_text = once("denied")
    ahead, ahead_text = once("ahead")

    assert [(cmd, cwd.resolve(), prompt) for cmd, cwd, prompt in pushed] == [
        (["git", "push", "--dry-run"], git_repo.resolve(), "0"),
        (["git", "push", "--dry-run"], git_repo.resolve(), "0"),
    ]
    denied_line = next(f for f in denied.findings if f.name == "git push --dry-run")
    ahead_line = next(f for f in ahead.findings if f.name == "git push --dry-run")
    assert sum(f.name == "git push --dry-run" for f in denied.findings) == 1
    assert sum(f.name == "git push --dry-run" for f in ahead.findings) == 1
    assert denied_line.status == FAIL and "rejected the key" in denied_line.detail
    assert ahead_line.status == FAIL and "the remote is ahead" in ahead_line.detail
    assert denied_line.detail != ahead_line.detail
    for blob in (denied_text, ahead_text, denied_line.line(), ahead_line.line(),
                 denied_line.remedy, ahead_line.remedy):
        assert secret not in blob


def test_runbook_says_two_deploy_keys_need_two_ssh_host_aliases():
    """GRPH-2554. One GitHub deploy key cannot be attached to two repositories, and the
    runbook is where an operator reads that. Sabotage: delete the sentence.

    Open as UTF-8. Windows uses cp1252 for a bare read_text(), and the runbook's
    left arrow is UTF-8 byte 0x90, which that codec rejects before the assertions.
    """
    doc = (Path(__file__).resolve().parents[2] / "docs" / "fleet-remote.md").read_text(
        encoding="utf-8")
    assert "One GitHub deploy key cannot be attached to two repositories." in doc
    assert "two SSH `Host` aliases" in doc
    assert "HostName github.com" in doc
    assert "IdentitiesOnly yes" in doc


def test_runbook_read_rejects_the_windows_default_codec(monkeypatch):
    """The runbook's left arrow is UTF-8 byte 0x90. A bare read_text() on Windows uses
    cp1252 and raises before the assertions (Fleet tests Windows, charmap at that byte).
    Force that default and call the runbook test. Sabotage: drop encoding="utf-8" from
    its read_text() and this fails on every OS, not only Windows.
    """
    real = Path.read_text

    def as_windows(self, encoding=None, errors=None):
        # 3.12 Path.read_text has no newline argument; do not forward one.
        if encoding is None:
            encoding = "cp1252"
        return real(self, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", as_windows)
    test_runbook_says_two_deploy_keys_need_two_ssh_host_aliases()


# --- the claude login is its own line, whatever the sandbox says (GRPH-2548) ---------

@pytest.mark.parametrize("answer", [True, False, None])
def test_claude_with_no_token_is_logged_out_whatever_the_sandbox_answer(
        git_repo: Path, monkeypatch, no_claude_token, answer):
    """ms-s1-ubt: claude 2.1.348 logged out, no token set, the sandbox answer UNKNOWN on
    Linux — and the doctor said PASS, because the token was only asked about inside a
    sandbox answer of true. Sabotage: gate check_claude_login on `hostos.sandboxed()` and
    the None and False cases fail here."""
    _sandboxed(monkeypatch, answer)
    report = _run(git_repo, adapter="claude")
    login = next(f for f in report.findings if f.name == "claude login")
    assert login.status == FAIL
    assert "logged out" in login.detail
    for var in doctor.CLAUDE_TOKEN_ENVS:
        assert var in login.detail and var in login.remedy
    assert _status(report, "kernel sandbox") in (PASS, FAIL, UNKNOWN)
    assert sum(f.name == "kernel sandbox" for f in report.findings) == 1


@pytest.mark.parametrize("var", ["CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"])
@pytest.mark.parametrize("answer", [True, False, None])
def test_claude_with_either_token_is_not_logged_out(
        git_repo: Path, monkeypatch, no_claude_token, var, answer):
    _sandboxed(monkeypatch, answer)
    monkeypatch.setenv(var, "sk-ant-not-a-real-secret")
    report = _run(git_repo, adapter="claude")
    login = next(f for f in report.findings if f.name == "claude login")
    assert login.status == PASS
    for finding in report.findings:
        assert "not-a-real-secret" not in finding.detail + finding.remedy
    assert sum(f.name == "kernel sandbox" for f in report.findings) == 1


def test_the_claude_version_line_is_separate_from_the_login_line(
        git_repo: Path, monkeypatch, no_claude_token):
    """A version inside the supported range passes on its own line; the login line is
    another. Stub resolve so the test does not depend on claude being installed."""
    class _Found:
        binary, version = "/usr/bin/claude", "2.1.348"
    monkeypatch.setattr(doctor, "resolve", lambda name: _Found())
    _sandboxed(monkeypatch, None)
    report = _run(git_repo, adapter="claude")
    assert _status(report, "adapter claude") == PASS
    assert _status(report, "claude login") == FAIL


def test_other_adapters_get_no_claude_login_line(git_repo: Path, monkeypatch, no_claude_token):
    report = _run(git_repo, adapter="grok")
    assert all(f.name != "claude login" for f in report.findings)


def _host_report(fn, *a):
    r = Report()
    fn(r, *a)
    return r


def test_setup_executable_missing_fails_and_never_runs(tmp_path, monkeypatch):
    marker = tmp_path / "ran"
    (tmp_path / ".gbagent.toml").write_text(
        # a TOML literal string: a Windows path's backslashes are not escapes in it
        f"[setup]\ncommands = [\"nosuchexe-xyz install\", [\"touch\", '{marker}']]\n")
    r = _host_report(doctor.check_setup_executables, tmp_path)
    assert [f.status for f in r.findings] == [FAIL]
    assert "nosuchexe-xyz" in r.findings[0].detail
    assert not marker.exists()


def test_setup_table_entry_with_missing_executable_fails(tmp_path):
    # GRPH-2974: a `{run, cwd}` entry is checked like a string; it used to be skipped (PASS).
    (tmp_path / ".gbagent.toml").write_text(
        '[setup]\ncommands = [{ run = "nosuchexe-table install", cwd = "web" }]\n')
    r = _host_report(doctor.check_setup_executables, tmp_path)
    assert [f.status for f in r.findings] == [FAIL]
    assert "nosuchexe-table" in r.findings[0].detail


def test_no_config_adds_no_lines(tmp_path):
    assert _host_report(doctor.check_setup_executables, tmp_path).findings == []
    assert _host_report(doctor.check_required_servers, tmp_path).findings == []


def test_required_server_absent_fails_optional_does_not(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text('{"mcpServers": {"other": {"secret": "tok"}}}')
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / ".gbfleet").mkdir()
    (tmp_path / ".gbfleet" / "servers").write_text("context7\nnice?\n")
    r = _host_report(doctor.check_required_servers, tmp_path)
    assert [f.status for f in r.findings] == [FAIL]
    assert "context7" in r.findings[0].detail and "nice" not in r.findings[0].detail
    assert "tok" not in r.findings[0].line()


def _grant_home(tmp_path: Path, monkeypatch, *, claude: dict, grok: str = "") -> None:
    home = tmp_path / "home"
    (home / ".grok").mkdir(parents=True)
    if grok:
        (home / ".grok" / "config.toml").write_text(grok, encoding="utf-8")
    (home / ".claude.json").write_text(json.dumps(claude), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def _require_servers(repo: Path, text: str) -> None:
    (repo / ".gbfleet").mkdir(exist_ok=True)
    (repo / ".gbfleet" / "servers").write_text(text, encoding="utf-8")


def _assert_no_stanza_values(finding) -> None:
    """The line and the remedy name a server. They do not carry its credential."""
    text = finding.line() + "\n" + finding.remedy
    for leaked in ("header-secret", "env-secret", "tok-secret"):
        assert leaked not in text, text


def test_required_server_only_under_a_project_is_not_a_fail(tmp_path, monkeypatch):
    """GRPH-2570. `claude mcp add` writes `projects.<path>.mcpServers`. The grant
    finds the name there; doctor must not FAIL it, and must not print the stanza."""
    _grant_home(tmp_path, monkeypatch, claude={
        "mcpServers": {"other": {"env": {"TOKEN": "tok-secret"}}},
        "projects": {
            "/any/checkout": {
                "mcpServers": {
                    "context7": {
                        "headers": {"Authorization": "Bearer header-secret"},
                        "env": {"TOKEN": "env-secret"},
                    }
                }
            }
        },
    })
    _require_servers(tmp_path, "context7\n")
    r = _host_report(doctor.check_required_servers, tmp_path)
    assert [f.status for f in r.findings] == [PASS]
    _assert_no_stanza_values(r.findings[0])


def test_required_name_absent_from_every_grant_source_names_it(tmp_path, monkeypatch):
    """A name in none of the files the grant reads is still a FAIL that names it."""
    _grant_home(
        tmp_path, monkeypatch,
        grok='[mcp_servers.other]\ncommand = "x"\nenv = { TOKEN = "env-secret" }\n',
        claude={
            "mcpServers": {"other": {"headers": {"Authorization": "Bearer header-secret"}}},
            "projects": {
                "/any": {"mcpServers": {"also": {"env": {"TOKEN": "tok-secret"}}}},
            },
        },
    )
    _require_servers(tmp_path, "context7\nnice?\n")
    for adapter in ("", "grok"):
        r = _host_report(doctor.check_required_servers, tmp_path, adapter)
        assert r.findings[0].status == FAIL, adapter
        assert "context7" in r.findings[0].detail
        assert "nice" not in r.findings[0].detail
        _assert_no_stanza_values(r.findings[0])


def test_grok_source_list_counts_only_for_the_grok_adapter(tmp_path, monkeypatch):
    """`source_for('grok')` puts `~/.grok/config.toml` first. Doctor agrees with
    that grant, and a claude grant (the default) still does not see the toml."""
    _grant_home(
        tmp_path, monkeypatch,
        grok=(
            '[mcp_servers.context7]\nurl = "https://example.test"\n'
            'headers = { Authorization = "Bearer header-secret" }\n'
            'env = { TOKEN = "env-secret" }\n'
        ),
        claude={"mcpServers": {}},
    )
    _require_servers(tmp_path, "context7\n")
    grok = _host_report(doctor.check_required_servers, tmp_path, "grok")
    assert grok.findings[0].status == PASS
    _assert_no_stanza_values(grok.findings[0])
    plain = _host_report(doctor.check_required_servers, tmp_path)
    assert plain.findings[0].status == FAIL
    assert "context7" in plain.findings[0].detail
    _assert_no_stanza_values(plain.findings[0])


def test_unreadable_grant_source_fails_naming_the_server(tmp_path, monkeypatch):
    """A missing source is not a clean pass and not a traceback. The FAIL names
    the server the grant could not resolve."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _require_servers(tmp_path, "context7\n")
    r = _host_report(doctor.check_required_servers, tmp_path)
    assert r.findings[0].status == FAIL
    assert "context7" in r.findings[0].detail


def test_gh_not_logged_in_is_its_own_fail(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda n: "/bin/gh")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "not logged in"))
    r = _host_report(doctor.check_gh_login)
    assert r.findings[0].name == "gh login" and r.findings[0].status == FAIL


def _gh_version(monkeypatch, out, rc=0):
    monkeypatch.setattr(doctor.shutil, "which", lambda n: "/bin/gh")
    monkeypatch.setattr(
        doctor.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, rc, out, ""))
    return _host_report(doctor.check_gh_version)


def test_gh_older_than_the_escape_flag_names_both_versions(monkeypatch):
    """GRPH-2606: the box's Ubuntu gh 2.46 refuses `gh api --allow-escape-sequences`."""
    r = _gh_version(monkeypatch, "gh version 2.46.0 (2025-12-13 Ubuntu 2.46.0-4)\n"
                                 "https://github.com/cli/cli/releases/tag/v2.46.0\n")
    [f] = r.findings
    assert f.name == "gh version" and f.status == FAIL
    assert "2.46.0" in f.detail and "2.97.0" in f.detail
    assert "2.97.0" in f.remedy


def test_a_current_gh_passes_the_version_check(monkeypatch):
    r = _gh_version(monkeypatch, "gh version 2.106.0 (2026-11-02)\n")
    [f] = r.findings
    assert f.status == PASS and "2.106.0" in f.detail
    # Compared as numbers, not text: "2.106" sorts below "2.97" as a string.
    assert _gh_version(monkeypatch, "gh version 2.97.0 (2026-07-31)\n").findings[0].status == PASS


def test_an_unreadable_gh_version_is_unknown_and_absent_gh_adds_nothing(monkeypatch):
    assert _gh_version(monkeypatch, "garbage").findings[0].status == UNKNOWN
    monkeypatch.setattr(doctor.shutil, "which", lambda n: None)
    assert _host_report(doctor.check_gh_version).findings == []


def test_run_reports_the_three_host_gaps(git_repo, monkeypatch, tmp_path):
    """doctor.run is what prints the report. Calling the checks only from a unit
    test would stay green if run() stopped consulting them."""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text('{"mcpServers": {"other": {"secret": "tok"}}}')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (git_repo / ".gbagent.toml").write_text(
        '[setup]\ncommands = ["nosuchexe-xyz install"]\n', encoding="utf-8")
    (git_repo / ".gbfleet").mkdir()
    (git_repo / ".gbfleet" / "servers").write_text("context7\nnice?\n", encoding="utf-8")

    real_which = doctor.shutil.which

    def which(name, *args, **kwargs):
        if name == "gh":
            return "/bin/gh"
        return real_which(name, *args, **kwargs)

    real_run = doctor.subprocess.run

    def fake_run(argv, *args, **kwargs):
        if list(argv[:3]) == ["gh", "auth", "status"]:
            return subprocess.CompletedProcess(list(argv), 1, "", "not logged in")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(doctor.shutil, "which", which)
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)
    report = _run(git_repo)
    setup = next(f for f in report.findings if f.name == "setup executables")
    servers = next(f for f in report.findings if f.name == "required mcp servers")
    gh = next(f for f in report.findings if f.name == "gh login")
    assert setup.status == FAIL and "nosuchexe-xyz" in setup.detail
    assert servers.status == FAIL and "context7" in servers.detail and "nice" not in servers.detail
    assert "tok" not in servers.line()
    assert gh.status == FAIL


def test_run_passes_a_server_only_the_grant_reader_finds(git_repo, monkeypatch, tmp_path):
    """`doctor.run` is what prints the line. Calling `check_required_servers`
    only from a unit test stays green if `run` keeps the old top-level read, or
    if it stops passing the adapter into the grant's source list."""
    home = tmp_path / "home"
    (home / ".grok").mkdir(parents=True)
    (home / ".claude.json").write_text(json.dumps({
        "projects": {
            "/any/checkout": {
                "mcpServers": {
                    "context7": {
                        "headers": {"Authorization": "Bearer header-secret"},
                        "env": {"TOKEN": "env-secret"},
                    }
                }
            }
        }
    }), encoding="utf-8")
    (home / ".grok" / "config.toml").write_text(
        '[mcp_servers.docsbox]\ncommand = "docs"\nenv = { TOKEN = "tok-secret" }\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _require_servers(git_repo, "context7\ndocsbox\n")

    project_only = _run(git_repo)
    found = next(f for f in project_only.findings if f.name == "required mcp servers")
    assert found.status == FAIL and "docsbox" in found.detail and "context7" not in found.detail
    _assert_no_stanza_values(found)

    both = _run(git_repo, adapter="grok")
    found = next(f for f in both.findings if f.name == "required mcp servers")
    assert found.status == PASS
    _assert_no_stanza_values(found)
