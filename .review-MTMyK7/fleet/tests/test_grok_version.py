"""GRPH-2613: a `[unified]` grok is compared on its public version, not its build number.

GRPH-2732: the headless-approval flag follows the build number instead, so the
same unified banner — public 1.x, build 2.x — is launched with `--allow`.

ms-s1-ubt's grok came from the unified channel and printed
`grok 2.0.21 (87734434fd21, public 1.0.112) [unified]`. The adapter compared 2.0.21 and
refused, though 1.0.112 — the CLI surface the `--trust` seat depends on — is inside the
1.x range, and the unified channel has no 1.x artifact to pin back to.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gbfleet import doctor
from gbfleet.adapters import ADAPTERS, VersionUnsupported, fit_version, resolve
from gbfleet.adapters.grok import (
    McpProbe, _PING_SERVER, headless_probe_argv, needs_headless_approval,
    permission_refusal, probe_grok_mcp_call,
)
from conftest import make_stub_binary  # noqa: E402

UNIFIED = "grok 2.0.21 (87734434fd21, public 1.0.112) [unified]"
UNIFIED_PUBLIC_2 = "grok 3.1.4 (87734434fd21, public 2.0.0) [unified]"
PLAIN_2 = "grok 2.0.21 (87734434fd21) [stable]"


def test_a_unified_banner_compares_its_public_version():
    grok = ADAPTERS["grok"]
    assert grok.compared_version(UNIFIED) == (1, 0, 112)
    assert grok.support.permits(grok.compared_version(UNIFIED))


def test_a_unified_grok_with_a_1_x_public_version_resolves(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=UNIFIED)
    found = resolve("grok", binary=fake)
    assert found.adapter.name == "grok"
    assert "public 1.0.112 compared" in found.compared
    assert "build 2.0.21 not compared" in found.compared


def test_doctor_passes_it_and_names_public_as_the_compared_version(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    make_stub_binary(bin_dir / "grok", prints=UNIFIED)
    monkeypatch.setenv("PATH", str(bin_dir))
    report = doctor.Report()
    doctor.check_adapter(report, "grok")
    [line] = [f for f in report.findings if f.name == "adapter grok"]
    assert line.status == doctor.PASS, line.detail
    assert "public 1.0.112 compared" in line.detail


def test_a_unified_banner_with_a_2_x_public_version_is_refused_naming_it(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=UNIFIED_PUBLIC_2)
    with pytest.raises(VersionUnsupported) as exc:
        resolve("grok", binary=fake)
    message = str(exc.value)
    assert "public 2.0.0 (compared)" in message
    assert "build 3.1.4 (not compared" in message
    assert exc.value.parsed == (2, 0, 0)


def test_a_plain_2_x_banner_is_still_refused_on_its_build_number(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "grok", prints=PLAIN_2)
    with pytest.raises(VersionUnsupported) as exc:
        resolve("grok", binary=fake)
    message = str(exc.value)
    assert "version 2.0.21 (compared)" in message
    assert exc.value.parsed == (2, 0, 21)
    assert ADAPTERS["grok"].compared_note(PLAIN_2) == ""


# --- headless approval follows the build, not the compared public version (GRPH-2732)


ONE_X = "grok 1.0.25 (f7e67d6988e2) [stable]"
REFUSAL = (
    "permission required: graphban__ping was not run, as a headless run cannot "
    "ask for approval"
)


def test_headless_approval_follows_the_build_number_not_the_public_version():
    """UNIFIED compares as public 1.0.112 and still needs the flag: that build
    is the one that refused the call. A fitted banner (what `resolve` stores,
    32 characters) keeps the build number, so the doctor probe gates on it too."""
    assert ADAPTERS["grok"].compared_version(UNIFIED) == (1, 0, 112)
    assert needs_headless_approval(UNIFIED)
    assert needs_headless_approval(PLAIN_2)
    assert needs_headless_approval(fit_version(UNIFIED))
    assert not needs_headless_approval(ONE_X)
    # 1.0.116 lists --allow and refuses graphban__ping without it. 1.0.25 does not
    # list the flag. A fitted 1.0.116 banner still carries 1.0.116.
    late = "grok 1.0.116 (d45bc0d81417) [stable]"
    assert needs_headless_approval(late)
    assert needs_headless_approval(fit_version(late))
    assert not needs_headless_approval("grok 1.0.115 (d45bc0d81417) [stable]")
    assert not needs_headless_approval("")
    # GNU true --version. The first dotted run is 9.4, which is not a grok build.
    # Sabotage: drop the is_grok_banner guard in needs_headless_approval.
    assert not needs_headless_approval("true (GNU coreutils) 9.4")
    assert not needs_headless_approval("coreutils 9.4")


def test_the_probe_argv_carries_allow_for_2_x_and_not_for_1_x(tmp_path: Path):
    prompt, cwd = tmp_path / "p.txt", tmp_path
    two = headless_probe_argv(Path("grok"), UNIFIED, prompt, cwd)
    one = headless_probe_argv(Path("grok"), ONE_X, prompt, cwd)
    assert "MCPTool(graphban__*)" in two
    assert "--always-approve" not in two and "--permission-mode" not in two
    assert "--allow" not in one


def test_doctor_fails_with_groks_permission_sentence(git_repo: Path):
    """The sentence in the report is grok's, not a paraphrase. Sabotage: stop
    calling `check_grok_headless_mcp` from `doctor.run` and this finding is
    absent."""
    def probe(binary, reported):
        return McpProbe(permission=REFUSAL)

    report = doctor.run(repo=git_repo, out=io.StringIO(), adapter="grok", grok_probe=probe)
    line = next(f for f in report.findings if f.name == "adapter grok headless mcp")
    assert line.status == doctor.FAIL
    assert line.detail == REFUSAL


def test_doctor_passes_when_the_call_lands_and_is_unknown_when_it_does_not(git_repo: Path):
    def called(binary, reported):
        return McpProbe(called=True)

    def missed(binary, reported):
        return McpProbe(detail="exited 0 without calling ping")

    ok = doctor.run(repo=git_repo, out=io.StringIO(), adapter="grok", grok_probe=called)
    missing = doctor.run(repo=git_repo, out=io.StringIO(), adapter="grok", grok_probe=missed)
    assert next(f for f in ok.findings if f.name == "adapter grok headless mcp").status == doctor.PASS
    line = next(f for f in missing.findings if f.name == "adapter grok headless mcp")
    assert line.status == doctor.UNKNOWN
    assert "without calling ping" in line.detail


def test_doctor_asks_grok_and_does_not_ask_another_adapter(git_repo: Path, monkeypatch):
    """The CALL. A probe function with thorough tests, and `doctor.run` never
    calling it, is the check that reads as done. Sabotage: delete the
    `adapter == "grok"` branch and `seen` stays empty."""
    seen = {}

    class _Found:
        binary = Path("/usr/bin/true")
        version = UNIFIED

    def fake_probe(binary, reported):
        seen["reported"] = reported
        return McpProbe(called=True)

    monkeypatch.setattr(doctor, "resolve", lambda name, **kw: _Found())
    monkeypatch.setattr(doctor, "probe_grok_mcp_call", fake_probe)

    report = doctor.run(repo=git_repo, out=io.StringIO(), adapter="grok")
    assert seen["reported"] == UNIFIED
    assert next(f for f in report.findings if f.name == "adapter grok headless mcp").status == doctor.PASS

    seen.clear()
    other = doctor.run(repo=git_repo, out=io.StringIO(), adapter="claude", grok_probe=fake_probe)
    assert seen == {}
    assert all(f.name != "adapter grok headless mcp" for f in other.findings)


def test_the_probe_runs_the_approval_argv_and_reads_the_refusal(tmp_path: Path, monkeypatch):
    """`probe_grok_mcp_call` must execute `headless_probe_argv`, not merely share
    a helper the tests call on their own. The stub prints grok's sentence and
    never sees the rules: parentheses in `MCPTool(...)` are hostile to a `.cmd`."""
    stub = make_stub_binary(tmp_path / "stub", prints=REFUSAL)
    seen = {}
    real = headless_probe_argv

    def wrapped(binary, reported, prompt, cwd):
        argv = real(binary, reported, prompt, cwd)
        seen["argv"] = argv
        return [str(stub), *argv[1:]]

    monkeypatch.setattr("gbfleet.adapters.grok.headless_probe_argv", wrapped)
    outcome = probe_grok_mcp_call(Path("/usr/bin/true"), UNIFIED, timeout=10)
    assert outcome.permission == REFUSAL
    assert outcome.called is False
    # Path, not the POSIX spelling. On Windows str(Path("/usr/bin/true")) is
    # `\usr\bin\true`, and a string compare against "/usr/bin/true" fails there.
    assert Path(seen["argv"][0]) == Path("/usr/bin/true")
    assert "MCPTool(graphban__*)" in seen["argv"]
    assert "--always-approve" not in seen["argv"]
    assert "--permission-mode" not in seen["argv"]


def test_a_1_x_probe_does_not_pass_allow(tmp_path: Path, monkeypatch):
    stub = make_stub_binary(tmp_path / "stub", prints="ok")
    seen = {}
    real = headless_probe_argv

    def wrapped(binary, reported, prompt, cwd):
        argv = real(binary, reported, prompt, cwd)
        seen["argv"] = argv
        return [str(stub), *argv[1:]]

    monkeypatch.setattr("gbfleet.adapters.grok.headless_probe_argv", wrapped)
    outcome = probe_grok_mcp_call(Path("/usr/bin/true"), ONE_X, timeout=10)
    assert outcome.permission == ""
    assert "--allow" not in seen["argv"]


def test_the_ping_server_records_a_tools_call(tmp_path: Path):
    script = tmp_path / "ping.py"
    script.write_text(_PING_SERVER, encoding="utf-8")
    marker = tmp_path / "called"
    proc = subprocess.Popen(
        [sys.executable, str(script), str(marker)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    def send(obj):
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write((json.dumps(obj) + "\n").encode())
        proc.stdin.flush()
        return json.loads(proc.stdout.readline().decode())

    try:
        init = send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2024-11-05"}})
        assert init["result"]["serverInfo"]["name"] == "gbfleet-doctor-ping"
        listed = send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed["result"]["tools"][0]["name"] == "ping"
        called = send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "ping"}})
        assert called["result"]["content"][0]["text"] == "ok"
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=5)
    assert marker.read_text(encoding="utf-8") == "called"


def test_the_probe_reuses_login_and_not_the_permission_config(tmp_path: Path, monkeypatch):
    """A fresh GROK_HOME never reaches a tool call: grok stops at login, and the
    doctor says UNKNOWN whether the flags would have been refused. The login
    file has to come along. config.toml must not: that is permission_mode, and
    copying it would make a missing --allow read as a pass.

    Sabotage: drop `seed_probe_login(home)` from `probe_grok_mcp_call` and
    `auth` stays missing.
    """
    operator = tmp_path / "real-home"
    operator.mkdir()
    (operator / "auth.json").write_text('{"token":"probe-not-a-real-secret"}\n', encoding="utf-8")
    (operator / "config.toml").write_text(
        '[ui]\npermission_mode = "always-approve"\n', encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(operator))
    seen = {}

    def fake_run(argv, **kwargs):
        home = Path(kwargs["env"]["GROK_HOME"])
        seen["auth"] = (home / "auth.json").read_text(encoding="utf-8")
        seen["config"] = (home / "config.toml").exists()
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("gbfleet.adapters.grok.subprocess.run", fake_run)
    outcome = probe_grok_mcp_call(Path("/usr/bin/true"), ONE_X, timeout=10)
    assert seen["auth"] == '{"token":"probe-not-a-real-secret"}\n'
    assert seen["config"] is False
    assert outcome.permission == ""


def test_permission_refusal_quotes_groks_line_and_ignores_other_text():
    assert permission_refusal("hello\n" + REFUSAL + "\n") == REFUSAL
    assert permission_refusal("permission required: something else") == ""
    assert permission_refusal("") == ""
