"""GRPH-3655: the operator's OPENCODE_CONFIG providers, and a model check that starts no servers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from gbfleet.adapters import ADAPTERS, AdapterUnavailable
from gbfleet.seat import Seat
from gbfleet.worktree import create

SEAT = Seat(code="WORKER-OC2", server_url="https://gb.invalid", api_key="gbk_secret")
CONFIG = [{"type": "document", "info": {"mcp": {"servers": {"railway": {"type": "local"}}}}}]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in binary is a sh script")


def _binary(tmp_path: Path) -> Path:
    """`models` records the config file it was given, as a real run would load it."""
    path = tmp_path / "opencode"
    path.write_text(
        "#!/bin/sh\ncase \"$1\" in\n--version) echo 'opencode v2.7.0';;\n"
        f"models) cp \"$OPENCODE_CONFIG\" {tmp_path}/seen.json; echo 'mine/model';;\n"
        f"debug) echo '{json.dumps(CONFIG)}';;\nesac\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _operator_file(tmp_path: Path, monkeypatch, text: str) -> None:
    named = tmp_path / "operator.json"
    named.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(named))


def test_a_provider_only_in_the_operators_file_reaches_the_child(git_repo, tmp_path, monkeypatch):
    _operator_file(tmp_path, monkeypatch, json.dumps({"provider": {"mine": {"npm": "x"}}, "model": "a/b"}))
    tree = create(git_repo, tmp_path / "wt", "wave", "1")
    instruction = tmp_path / "instr"
    instruction.write_text("go", encoding="utf-8")
    launch = ADAPTERS["opencode"].launch(SEAT, tree, instruction, _binary(tmp_path))
    assert launch.config["provider"] == {"mine": {"npm": "x"}}
    assert "model" not in launch.config


def test_an_unreadable_operator_file_is_refused_naming_the_variable(git_repo, tmp_path, monkeypatch):
    _operator_file(tmp_path, monkeypatch, "{ not json // secret")
    tree = create(git_repo, tmp_path / "wt", "wave", "1")
    with pytest.raises(AdapterUnavailable, match="OPENCODE_CONFIG") as err:
        ADAPTERS["opencode"].launch(SEAT, tree, tmp_path / "i", _binary(tmp_path))
    assert "secret" not in str(err.value)


def test_the_model_check_turns_servers_off_and_keeps_providers(tmp_path, monkeypatch):
    _operator_file(tmp_path, monkeypatch, json.dumps({"provider": {"mine": {}}}))
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"mcp": {"x": {}}, "provider": {"p": {}}}))
    models = ADAPTERS["opencode"].known_models(_binary(tmp_path))
    assert models == frozenset({"mine/model"})
    seen = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
    assert seen["mcp"]["servers"]["railway"]["disabled"] is True
    assert "mine" in seen["provider"]
