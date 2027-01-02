"""OpenCode. Facts were read off 2.6.7 and 2.7.0, 2026-12-31, not recalled."""

from __future__ import annotations

import json
import sys
from pathlib import Path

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
