"""OpenCode. Facts were read off 2.6.7 and 2.7.0, 2026-12-31, not recalled."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import matrix, watcher
from gbfleet.adapters import (ADAPTERS, AdapterUnavailable, ModelUnsupported, VersionUnsupported,
                              canonical_vendor, resolve)
from gbfleet.adapters.opencode import INLINE, inline_without_mcp, operator_servers
from gbfleet.seat import Seat
from gbfleet.worktree import create

SEAT = Seat(code="WORKER-OC1", server_url="https://gb.invalid", api_key="gbk_secret")
#: The shape `opencode debug config` printed: one row per source, `mcp` always as `servers`.
CONFIG = [{"type": "document", "path": "/x/opencode.json", "info": {
    "mcp": {"servers": {"railway": {"type": "local", "command": ["railway", "mcp"]}}}}},
    {"type": "document", "info": {"model": "a/b"}}]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in binary is a sh script")


def _binary(tmp_path: Path, *, version: str = "opencode v2.7.0", config: str | None = None,
            models: str = "openscale/deepseek/v4\nopenai/gpt") -> Path:
    config = json.dumps(CONFIG) if config is None else config
    path = tmp_path / "opencode"
    path.write_text("#!/bin/sh\ncase \"$1\" in\n"
                    f"--version) echo '{version}';;\nmodels) echo '{models}';;\n"
                    f"debug) echo '{config}';;\nesac\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _launch(git_repo: Path, tmp_path: Path, binary: Path, seat: Seat = SEAT, model: str = ""):
    tree = create(git_repo, tmp_path / "oc-wt", "wave", "1")
    instruction = tmp_path / "instr"
    instruction.write_text("build it", encoding="utf-8")
    return ADAPTERS["opencode"].launch(seat, tree, instruction, binary, model=model), tree


def _run_binary(tmp_path: Path) -> Path:
    """A stand-in that also runs: prints its data directory and whether it found the login."""
    path = tmp_path / "opencode-run"
    path.write_text(
        "#!/bin/sh\ncase \"$1\" in\n"
        "--version) echo 'opencode v2.7.0';;\n"
        "models) echo 'openscale/deepseek/v4';;\n"
        f"debug) echo '{json.dumps(CONFIG)}';;\n"
        "run)\n"
        "  printf 'data=%s\\n' \"$XDG_DATA_HOME\"\n"
        "  if [ -f \"$XDG_DATA_HOME/opencode/auth.json\" ]; then echo 'auth=found'; "
        "else echo 'auth=missing'; fi\n"
        "  if [ -f \"$XDG_CONFIG_HOME/opencode/opencode.json\" ]; then echo 'config=found'; "
        "else echo 'config=missing'; fi\n"
        "  exit 0;;\n"
        "esac\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _readings(child) -> dict[str, str]:
    return dict(line.split("=", 1) for line in child.stdout_text().splitlines() if "=" in line)


def _cleanup(child) -> None:
    from gbfleet import spawn as sp
    sp.clear_child_tmp(child)
    sp.clear_child_data(child)
    child.seat_path.unlink(missing_ok=True)


def test_no_secret_is_on_argv_or_in_the_worktree(git_repo, tmp_path):
    launch, tree = _launch(git_repo, tmp_path, _binary(tmp_path), model="openscale/deepseek/v4")
    assert launch.argv[1:] == ["run", "--standalone", "--auto", "--format", "json",
                               "-m", "openscale/deepseek/v4"]
    assert launch.stdin_file == tmp_path / "instr"
    assert not launch.seat_path.resolve().is_relative_to(tree.path.resolve())
    assert launch.env["OPENCODE_CONFIG"] == str(launch.seat_path)
    assert SEAT.api_key not in " ".join([*launch.argv, *launch.env.values()])


def test_the_operators_servers_are_off_and_the_seats_are_on(git_repo, tmp_path):
    seat = Seat(code="c", server_url="https://gb.invalid", api_key="gbk_secret", shared={
        "docs": {"type": "http", "url": "https://docs.invalid/mcp"},
        "tool": {"command": "tool", "args": ["mcp"], "env": {"A": "1"}}})
    launch, _ = _launch(git_repo, tmp_path, _binary(tmp_path), seat)
    servers = launch.config["mcp"]["servers"]
    assert servers["railway"]["disabled"] is True
    assert servers["graphban"] == {"type": "remote", "url": "https://gb.invalid/api/mcp",
                                   "oauth": False, "headers": {"X-API-Key": "gbk_secret"}}
    assert servers["docs"]["url"] == "https://docs.invalid/mcp"
    assert servers["tool"] == {"type": "local", "command": ["tool", "mcp"], "environment": {"A": "1"}}
    assert launch.env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"


def test_the_projects_guide_survives_the_project_config_being_off(git_repo, tmp_path):
    """Measured: with the project config off and no `instructions`, AGENTS.md was not read."""
    launch, tree = _launch(git_repo, tmp_path, _binary(tmp_path))
    assert launch.config["instructions"] == []
    for name in ("CLAUDE.md", "AGENTS.md"):
        (tree.path / name).write_text("x", encoding="utf-8")
        found = ADAPTERS["opencode"].launch(SEAT, tree, tmp_path / "instr", _binary(tmp_path))
        assert found.config["instructions"] == [str(tree.path / name)]


def test_an_operators_own_graphban_server_does_not_turn_the_seat_off(git_repo, tmp_path):
    mine = [{"info": {"mcp": {"servers": {"graphban": {"type": "remote", "url": "https://old"}}}}}]
    launch, _ = _launch(git_repo, tmp_path, _binary(tmp_path, config=json.dumps(mine)))
    seat = launch.config["mcp"]["servers"]["graphban"]
    assert seat["url"] == "https://gb.invalid/api/mcp" and "disabled" not in seat


def test_inline_config_keeps_providers_and_loses_servers(git_repo, tmp_path, monkeypatch):
    """Measured: it outranks the seat file, so disabling its servers by name did nothing."""
    monkeypatch.setenv(INLINE, json.dumps({"provider": {"openscale": {"x": 1}}, "mcp": {"mail": {}}}))
    launch, _ = _launch(git_repo, tmp_path, _binary(tmp_path))
    assert json.loads(launch.env[INLINE]) == {"provider": {"openscale": {"x": 1}},
                                              "websearch": False}


def test_the_config_turns_web_search_off_even_when_the_inline_config_turns_it_on(
        git_repo, tmp_path, monkeypatch):
    """GRPH-3721. Web search asks a question a headless run cannot answer; webfetch stays."""
    monkeypatch.setenv(INLINE, json.dumps({"websearch": True, "mcp": {"mail": {}}}))
    launch, _ = _launch(git_repo, tmp_path, _binary(tmp_path))
    assert launch.config["websearch"] is False
    assert json.loads(launch.env[INLINE])["websearch"] is False
    assert launch.config.get("webfetch") is not False


def test_the_instruction_says_ending_a_turn_ends_the_run(git_repo, tmp_path):
    """GRPH-3721. `opencode run` ends when the model ends its turn, so background work must
    be waited for and the ticket moved to review before stopping."""
    launch, tree = _launch(git_repo, tmp_path, _binary(tmp_path))
    text = launch.stdin_file.read_text(encoding="utf-8")
    assert text.startswith("build it")
    assert "OpenCode ends this run when your turn ends" in text
    assert "wait for background work" in text
    assert "move the ticket to review" in text
    # A second launch on the same file must not stack the clause.
    ADAPTERS["opencode"].launch(SEAT, tree, launch.stdin_file, _binary(tmp_path))
    assert launch.stdin_file.read_text(encoding="utf-8").count(
        "OpenCode ends this run when your turn ends") == 1


def test_unreadable_inline_config_is_refused_without_quoting_it():
    with pytest.raises(AdapterUnavailable) as refused:
        inline_without_mcp('{"apiKey": "sk-private",')
    assert "sk-private" not in str(refused.value)


@pytest.mark.parametrize("config", ["", "not json", "{}"])
def test_a_config_that_cannot_be_read_refuses_the_spawn(tmp_path, config):
    binary = _binary(tmp_path, config=config)
    assert operator_servers(binary) is None
    with pytest.raises(AdapterUnavailable, match="debug config"):
        resolve("opencode", binary=str(binary))


def test_a_config_that_stops_being_readable_after_resolve_refuses_the_launch(
        git_repo, tmp_path, monkeypatch):
    """A drain resolves once and launches for hours. The second read failing was treated as
    "no servers", so the child would have inherited the operator's."""
    binary = _binary(tmp_path)
    assert resolve("opencode", binary=str(binary))
    ok = binary.read_text(encoding="utf-8")
    binary.write_text(ok.replace("debug) echo", "debug) exit 1; echo"), encoding="utf-8")
    made = []
    monkeypatch.setattr(type(ADAPTERS["opencode"]), "seat_path", lambda *a: made.append(a))
    with pytest.raises(AdapterUnavailable, match="debug config"):
        _launch(git_repo, tmp_path, binary)
    assert made == [], "a refused launch must not leave a seat file behind"


def test_version_and_model_are_checked_before_a_spawn(tmp_path):
    good = _binary(tmp_path)
    assert resolve("opencode", binary=str(good), model="openscale/deepseek/v4").version == "opencode v2.7.0"
    with pytest.raises(ModelUnsupported):
        resolve("opencode", binary=str(good), model="openscale/nope")
    with pytest.raises(VersionUnsupported):
        resolve("opencode", binary=str(_binary(tmp_path, version="1.9.0")))
    # No list is "cannot be asked", so a named model passes through.
    assert resolve("opencode", binary=str(_binary(tmp_path, models="")), model="a/b")


def _step(**tokens) -> str:
    return json.dumps({"type": "step_finish", "part": {"type": "step-finish", "tokens": tokens}})


def test_tokens_add_the_cache_and_the_reasoning():
    out = "\n".join(["noise", _step(input=9567, output=53, reasoning=44, cache={"read": 1792, "write": 0}),
                     _step(input=249, output=46, reasoning=3, cache={"read": 11264, "write": 0})])
    assert ADAPTERS["opencode"].result_facts(out) == {
        "tokens_in": 9567 + 1792 + 249 + 11264, "tokens_out": 53 + 44 + 46 + 3, "turns_used": 2}


@pytest.mark.parametrize("tokens", [{}, {"input": 5}, {"output": 5}, {"cache": {"read": 9}},
                                    {"input": None, "output": None}])
def test_a_turn_without_both_counts_is_not_counted(tokens):
    facts = ADAPTERS["opencode"].result_facts
    assert facts(_step(**tokens)) == {}
    assert facts(_step(**tokens) + "\n" + _step(input=7, output=2)) == {
        "tokens_in": 7, "tokens_out": 2, "turns_used": 1}


def test_a_stream_with_no_usage_is_not_a_zero():
    assert ADAPTERS["opencode"].result_facts(json.dumps({"type": "step_finish", "part": {}})) == {}
    assert ADAPTERS["opencode"].result_facts("") == {}


def test_the_exit_names_opencodes_own_error():
    line = json.dumps({"type": "error", "error": {
        "type": "provider.no-route", "message": "Model unavailable: a/b"}})
    assert ADAPTERS["opencode"].exit_detail(1, line) == "provider.no-route: Model unavailable: a/b"
    assert ADAPTERS["opencode"].exit_meaning(1, line) == (
        "could not run (exit 1: the JSON `error` event says why)")


def test_a_cancelled_request_for_input_names_what_was_cancelled():
    """GRPH-3721. A question a headless run cannot answer is not 'could not run'."""
    line = json.dumps({"type": "error", "error": {
        "type": "unknown",
        "message": "Cancelled a request for input this run cannot answer: Web Search"}})
    adapter = ADAPTERS["opencode"]
    assert adapter.exit_meaning(1, line) == "cancelled a request for input: Web Search"
    assert "could not run" not in adapter.exit_meaning(1, line)
    assert adapter.exit_detail(1, line) == ""
    # Any other error event keeps today's meaning.
    other = json.dumps({"type": "error", "error": {
        "type": "provider.no-route", "message": "Model unavailable: a/b"}})
    for stdout in (line + "\n" + other, other):
        assert adapter.exit_meaning(1, stdout) == (
            "could not run (exit 1: the JSON `error` event says why)")
    # No error event at all also keeps today's meaning.
    assert adapter.exit_meaning(1, "") == (
        "could not run (exit 1: the JSON `error` event says why)")


def test_the_supervisor_reports_the_cancelled_input_not_could_not_run():
    from gbfleet import supervisor

    line = json.dumps({"type": "error", "error": {
        "type": "unknown",
        "message": "Cancelled a request for input this run cannot answer: Web Search"}})

    class FakeChild:
        adapter = "opencode"
        stopped_because = None

        @staticmethod
        def stdout_text() -> str:
            return line

    meaning = supervisor._exit_meaning(FakeChild(), 1)
    assert meaning == "cancelled a request for input: Web Search"
    assert "could not run" not in meaning


def test_the_company_of_an_opencode_child_comes_from_its_model():
    want = {"openscale/deepseek/deepseek-v4.1-flash": "deepseek", "xai/grok-4.7": "xai",
            "openai/gpt-5": "openai", "opencode/deepseek-v4.1-flash-free": "deepseek",
            "openrouter/x-ai/grok-4.7": "xai", "acme/deepseek-v4": "acme",
            "opencode/mystery-1": "opencode"}
    for model, company in want.items():
        declared = matrix.declaration("opencode", model)
        assert (declared["vendor"], declared["model"]) == (company, model)
    assert matrix.declaration("opencode", "")["vendor"] == "opencode"


def test_dsh_and_opencode_deepseek_are_one_company():
    builder = matrix.declaration("opencode", "openscale/deepseek/deepseek-v4.1-flash")
    reviewer = matrix.declaration("dsh", "deepseek-v4.1-flash")
    assert canonical_vendor(builder["vendor"]) == canonical_vendor(reviewer["vendor"])
    assert watcher.same_harness("opencode", builder["model"], builder["vendor"], builder["model"])


# --- GRPH-3801: a shared OpenCode database lock killed a running build -----------------


def test_two_children_are_given_their_own_data_directories(git_repo, tmp_path):
    """Two children started at once must not open the same OpenCode session database."""
    from gbfleet import spawn as sp

    binary = _run_binary(tmp_path)
    seen = []
    children = []
    try:
        for slot in ("1", "2"):
            tree = create(git_repo, tmp_path / f"wt-{slot}", "wave", slot)
            instruction = tmp_path / f"instr-{slot}"
            instruction.write_text("build it", encoding="utf-8")
            launch = ADAPTERS["opencode"].launch(SEAT, tree, instruction, binary)
            child = sp.spawn(launch, tree.path, tree.branch,
                             tmp_path / f"logs-{slot}", base=tree.base)
            children.append(child)
            assert child.process.wait(timeout=20) == 0
            reading = _readings(child)
            assert reading["data"] == launch.env["XDG_DATA_HOME"]
            seen.append(Path(reading["data"]))
    finally:
        for child in children:
            _cleanup(child)
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert (seen[0] / "opencode" / "opencode.db") != (seen[1] / "opencode" / "opencode.db")


def test_the_child_finds_the_sign_in_and_provider_settings_without_leaking_the_key(
        git_repo, tmp_path, monkeypatch):
    """The private data directory keeps the person's login and config, not a copy anywhere
    else; no key reaches the worktree, the logs or the command line."""
    from gbfleet import spawn as sp

    operator_data = tmp_path / "operator-data"
    (operator_data / "opencode").mkdir(parents=True)
    secret = "sk-opencode-signin-secret-3801"
    (operator_data / "opencode" / "auth.json").write_text(
        json.dumps({"provider": {"key": secret}}), encoding="utf-8")
    config_home = tmp_path / "operator-config"
    (config_home / "opencode").mkdir(parents=True)
    (config_home / "opencode" / "opencode.json").write_text(
        json.dumps({"provider": {"mine": {"npm": "x"}}}), encoding="utf-8")
    monkeypatch.setenv("XDG_DATA_HOME", str(operator_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    binary = _run_binary(tmp_path)
    launch, tree = _launch(git_repo, tmp_path, binary)
    data = Path(launch.env["XDG_DATA_HOME"])
    assert data.resolve() != operator_data.resolve()
    auth = data / "opencode" / "auth.json"
    assert auth.exists()
    assert json.loads(auth.read_text(encoding="utf-8")) == {"provider": {"key": secret}}
    assert "XDG_CONFIG_HOME" not in launch.env, "provider config stays the operator's"

    child = sp.spawn(launch, tree.path, tree.branch, tmp_path / "logs", base=tree.base)
    try:
        assert child.process.wait(timeout=20) == 0
        reading = _readings(child)
        assert reading["auth"] == "found"
        assert reading["config"] == "found"
        logs = ((child.log_dir / "stdout.log").read_text(encoding="utf-8", errors="replace")
                + (child.log_dir / "stderr.log").read_text(encoding="utf-8", errors="replace"))
        assert secret not in logs
        assert secret not in " ".join([*launch.argv, *launch.env.values()])
        assert secret not in launch.seat_path.read_text(encoding="utf-8", errors="replace")
        for path in tree.path.rglob("*"):
            if path.is_file():
                assert secret not in path.read_text(encoding="utf-8", errors="replace"), path
    finally:
        _cleanup(child)


RECORDED_LOCK_EVENT = json.dumps({
    "type": "error", "timestamp": 1798918828000, "sessionID": "ses_d2827a5a3ffeMaAtpbQXqLCx1G",
    "error": {"type": "unknown", "message": "Failed to execute statement"},
})


def test_a_database_lock_is_named_and_is_not_another_could_not_run():
    adapter = ADAPTERS["opencode"]
    assert adapter.exit_meaning(1, RECORDED_LOCK_EVENT) == "OpenCode's database was locked"
    assert "could not run" not in adapter.exit_meaning(1, RECORDED_LOCK_EVENT)
    assert adapter.exit_detail(1, RECORDED_LOCK_EVENT) == ""
    direct = json.dumps({"type": "error", "error": {
        "type": "unknown", "message": "SQLiteError: database is locked"}})
    assert adapter.exit_meaning(1, direct) == "OpenCode's database was locked"
    other = json.dumps({"type": "error", "error": {
        "type": "provider.no-route", "message": "Model unavailable: a/b"}})
    assert adapter.exit_meaning(1, other) == (
        "could not run (exit 1: the JSON `error` event says why)")


def test_a_lock_exit_reports_as_locked_releases_and_names_the_saved_work(
        git_repo, tmp_path):
    """The ticket is offered again, not counted failed, and its saved branch is named."""
    import time
    from unittest.mock import MagicMock

    from gbfleet import supervisor
    from gbfleet.client import Graphban
    from gbfleet.spawn import Child
    from gbfleet.supervisor import Wave, _reap_exited
    from gbfleet.worktree import create

    workspace = tmp_path / "ws"
    workspace.mkdir()
    tree = create(git_repo, workspace / "wave-1", "wave", "1")
    (tree.path / "feature.py").write_text("print('saved')\n", encoding="utf-8")
    log_dir = workspace / "logs"
    log_dir.mkdir()
    (log_dir / "stdout.log").write_text(RECORDED_LOCK_EVENT + "\n", encoding="utf-8")

    class Dead:
        pid = 4242
        returncode = 1

        def poll(self):
            return 1

    child = Child(adapter="opencode", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=workspace / "seat.json", process=Dead(),
                  started_at=time.monotonic() - 30, log_dir=log_dir, agent_id="GRPH-A3801")
    child.held_items = ["GRPH-3801"]
    child.ever_held = ["GRPH-3801"]

    assert supervisor._exit_meaning(child, 1) == "OpenCode's database was locked"

    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"get_item_details", "release_item"})
    client.call = MagicMock(side_effect=lambda tool, **kw: (
        {"id": kw.get("id"), "claimed_by": "GRPH-A3801"}
        if tool == "get_item_details" else {}))
    wave = Wave()

    _reap_exited(wave, [child], client=client)

    released = [c.kwargs.get("id") for c in client.call.call_args_list
                if c.args and c.args[0] == "release_item"]
    assert released == ["GRPH-3801"]
    assert not any(c.args and c.args[0] == "bounce" for c in client.call.call_args_list)
    assert wave.failures == []
    salvages = [c.kwargs for c in client.post_observation.call_args_list
                if c.kwargs.get("kind") == "salvage"]
    assert salvages, "the saved work must be named on the ticket"
    assert salvages[0]["item_id"] == "GRPH-3801"
    assert salvages[0]["branch"] == child.branch
    assert salvages[0]["commit"]


def test_the_data_directory_is_removed_with_the_worktree_never_while_running(
        git_repo, tmp_path):
    import time
    from types import SimpleNamespace

    from gbfleet import spawn as sp
    from gbfleet.spawn import Child
    from gbfleet.supervisor import Wave, _reap_exited
    from gbfleet.worktree import create

    data = tmp_path / "child-data"
    (data / "opencode").mkdir(parents=True)
    (data / "opencode" / "opencode.db").write_text("db", encoding="utf-8")
    running = SimpleNamespace(data_dir=data, running=True)
    assert sp.clear_child_data(running) is False
    assert data.exists()
    stopped = SimpleNamespace(data_dir=data, running=False)
    assert sp.clear_child_data(stopped) is True
    assert not data.exists()

    (data / "opencode").mkdir(parents=True)
    (data / "opencode" / "opencode.db").write_text("db", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tree = create(git_repo, workspace / "wave-1", "wave", "1")

    class Dead:
        pid = 4243
        returncode = 0

        def poll(self):
            return 0

    child = Child(adapter="opencode", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=workspace / "seat.json", process=Dead(),
                  started_at=time.monotonic() - 30, log_dir=workspace / "logs",
                  data_dir=data)
    _reap_exited(Wave(), [child], client=None)
    assert not tree.path.exists()
    assert not data.exists()
