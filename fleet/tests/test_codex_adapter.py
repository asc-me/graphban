"""The codex adapter (GRPH-2324), measured against codex-cli 0.174.0.

Everything here runs without the vendor binary: resolution goes through a stub that prints
what the real binary prints, and the launch is inspected rather than run. The live facts these
tests pin (the stub MCP server receiving the header, the operator config's hash unchanged)
are recorded in `adapters/codex.py` and `docs/fleet-adapters.md`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import gbfleet.adapters as adapters_mod
from gbfleet import seat as seat_mod
from gbfleet.adapters import ADAPTERS, VersionUnsupported, resolve
from gbfleet.adapters.codex import Codex
from gbfleet.seat import Seat, UnrenderableSeat
from gbfleet.worktree import create, seat_key

from conftest import make_stub_binary  # noqa: E402

SEAT = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_secret")


def _launch(git_repo: Path, tmp_path: Path, seat: Seat = SEAT, model: str = ""):
    tree = create(git_repo, tmp_path / "w-codex", "wave", "1")
    instruction = tmp_path / "instr"
    instruction.write_text(f"code={seat.code}", encoding="utf-8")
    return tree, instruction, ADAPTERS["codex"].launch(
        seat, tree, instruction, Path("/opt/bin/codex"), model=model)


def _overrides(argv: list[str]) -> dict[str, str]:
    """The `-c key=value` pairs on argv."""
    return dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-c")


# --- resolution -----------------------------------------------------------------------


def test_codex_is_registered_and_resolves_the_version_the_binary_prints(tmp_path: Path):
    fake = make_stub_binary(tmp_path / "codex", prints="codex-cli 0.174.0")

    found = resolve("codex", binary=fake)

    assert "codex" in ADAPTERS
    assert found.binary == fake
    assert found.version == "codex-cli 0.174.0"


@pytest.mark.parametrize("printed", ["codex-cli 0.173.9", "codex-cli 1.0.0", "codex-cli"])
def test_a_version_outside_the_range_is_refused(tmp_path: Path, printed: str):
    fake = make_stub_binary(tmp_path / "codex", prints=printed)

    with pytest.raises(VersionUnsupported) as exc:
        resolve("codex", binary=fake)
    assert printed in str(exc.value)


def test_a_model_the_catalog_does_not_list_is_refused_and_one_it_does_is_not(monkeypatch):
    catalog = {"models": [{"slug": "gpt-6.2-sol", "visibility": "list"},
                          {"slug": "gpt-reserve", "visibility": "hide"}, {"slug": ""}, {}]}
    asked = []

    def fake_run(binary, argv):
        asked.append(argv)
        return json.dumps(catalog)

    monkeypatch.setattr(adapters_mod, "_run_version", fake_run)

    known = Codex().known_models(Path("/opt/bin/codex"))

    assert asked == [("debug", "models")]
    assert known == frozenset({"gpt-6.2-sol", "gpt-reserve"})


@pytest.mark.parametrize("printed", ["", "not json", "[]", '{"models": {}}', '{"models": []}'])
def test_an_unreadable_catalog_is_unchecked_not_empty(monkeypatch, printed: str):
    monkeypatch.setattr(adapters_mod, "_run_version", lambda binary, argv: printed)

    assert Codex().known_models(Path("/opt/bin/codex")) is None


# --- the launch -----------------------------------------------------------------------


def test_the_launch_is_a_headless_exec_in_the_childs_worktree(git_repo: Path, tmp_path: Path):
    tree, instruction, launch = _launch(git_repo, tmp_path)
    argv = launch.argv

    # str(binary) on argv: compare as paths so Windows' backslashes read the same.
    assert Path(argv[0]) == Path("/opt/bin/codex") and argv[1] == "exec"
    assert "--json" in argv
    assert argv[argv.index("--cd") + 1] == str(tree.path)
    # Without it `codex exec` turns down every approval request, so the first command fails.
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    # The instruction arrives on stdin, and `-` is the positional that says so.
    assert argv[-1] == "-"
    assert launch.stdin_file == instruction
    assert SEAT.code not in " ".join(argv)


def test_the_child_holds_only_the_seats_servers(git_repo: Path, tmp_path: Path):
    """Measured: the default loads the operator's servers and nine codex_apps groups; these
    two flags leave only graphban."""
    _, _, launch = _launch(git_repo, tmp_path)

    assert "--ignore-user-config" in launch.argv
    assert launch.argv[launch.argv.index("--disable") + 1] == "apps"
    assert "--trust" not in launch.argv, "--trust writes the operator's config"
    # GRPH-2447: the session is KEPT, because a bounce resumes it (`codex exec resume`). The
    # cost is that it is listed in the operator's ~/.codex history.
    assert "--ephemeral" not in launch.argv


def test_the_seat_reaches_the_child_without_putting_the_key_on_argv(git_repo: Path, tmp_path: Path):
    _, _, launch = _launch(git_repo, tmp_path)
    pairs = _overrides(launch.argv)

    assert pairs["mcp_servers.graphban.url"] == '"https://gb.invalid/api/mcp"'
    header = pairs["mcp_servers.graphban.env_http_headers"]
    var = header.split('"')[1]
    assert header == f'{{ X-API-Key = "{var}" }}'
    assert launch.env[var] == SEAT.api_key
    assert SEAT.api_key not in " ".join(launch.argv)


def test_the_seat_file_is_outside_the_worktree_and_carries_no_credential(
    git_repo: Path, tmp_path: Path
):
    tree, _, launch = _launch(git_repo, tmp_path)

    assert seat_key(launch.seat_path, tree.path) is None
    seat_mod.write(launch.seat_path, launch.config, launch.seat_format)
    text = Path(launch.seat_path).read_text(encoding="utf-8")
    assert SEAT.api_key not in text
    assert json.loads(text)["mcp_servers"]["graphban"]["url"] == "https://gb.invalid/api/mcp"


def test_building_a_launch_leaves_the_operators_codex_home_alone(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    config = home / ".codex" / "config.toml"
    config.write_text('[mcp_servers.node_repl]\ncommand = "node"\n', encoding="utf-8")
    before = config.read_bytes()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))

    _, _, launch = _launch(git_repo, tmp_path)
    seat_mod.write(launch.seat_path, launch.config, launch.seat_format)

    assert config.read_bytes() == before
    assert sorted(p.name for p in (home / ".codex").iterdir()) == ["config.toml"]
    assert not str(launch.seat_path).startswith(str(home))


def test_a_named_model_is_passed_with_dash_m_before_the_prompt(git_repo: Path, tmp_path: Path):
    _, _, launch = _launch(git_repo, tmp_path, model="gpt-6.2-sol")

    i = launch.argv.index("-m")
    assert launch.argv[i + 1] == "gpt-6.2-sol"
    assert i < len(launch.argv) - 1 and launch.argv[-1] == "-"
    assert launch.model == "gpt-6.2-sol"


# --- shared servers (GRPH-816) -----------------------------------------------------------


def test_shared_servers_are_given_with_their_secrets_in_the_environment(
    git_repo: Path, tmp_path: Path
):
    seat = Seat(code=SEAT.code, server_url=SEAT.server_url, api_key=SEAT.api_key, shared={
        "context7": {"type": "http", "url": "https://mcp.context7.invalid/mcp",
                     "headers": {"CONTEXT7_API_KEY": "ctx_secret"}},
        "browser": {"type": "stdio", "command": "npx", "args": ["-y", "@pw/mcp"],
                    "env": {"BROWSER_TOKEN": "br_secret"}},
    })
    _, _, launch = _launch(git_repo, tmp_path, seat=seat)
    pairs = _overrides(launch.argv)
    joined = " ".join(launch.argv)

    for secret in ("ctx_secret", "br_secret", SEAT.api_key):
        assert secret not in joined
        assert secret in launch.env.values()
    assert pairs["mcp_servers.context7.url"] == '"https://mcp.context7.invalid/mcp"'
    assert "CONTEXT7_API_KEY" in pairs["mcp_servers.context7.env_http_headers"]
    assert pairs["mcp_servers.browser.command"] == '"npx"'
    assert pairs["mcp_servers.browser.args"] == '["-y", "@pw/mcp"]'
    assert pairs["mcp_servers.browser.env_vars"] == '["BROWSER_TOKEN"]'
    assert launch.env["BROWSER_TOKEN"] == "br_secret"
    # The seat's own server is still there, and named graphban.
    assert "mcp_servers.graphban.url" in pairs


@pytest.mark.parametrize("shared", [
    {"bad.name": {"type": "http", "url": "https://x.invalid"}},
    {"docs": {"type": "http", "url": "https://x.invalid", "timeout": 5}},
    {"docs": {"type": "sse", "url": "https://x.invalid"}},
    {"docs": {"type": "http", "command": "npx"}},
])
def test_a_shared_server_codex_cannot_be_told_about_is_refused(
    git_repo: Path, tmp_path: Path, shared: dict
):
    seat = Seat(code=SEAT.code, server_url=SEAT.server_url, api_key=SEAT.api_key, shared=shared)

    with pytest.raises(UnrenderableSeat):
        _launch(git_repo, tmp_path, seat=seat)
