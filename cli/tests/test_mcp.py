"""`gban mcp` resolves the project from the directory (GRPH-2686)."""
from __future__ import annotations

import io
import json
import subprocess

import pytest

from gban import config, mcp as mcp_mod


@pytest.fixture(autouse=True)
def gban_home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))


def _repo(path, remote):
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def _stored(tmp_path):
    a = _repo(tmp_path / "alpha", "https://example.invalid/o/alpha.git")
    b = _repo(tmp_path / "beta", "https://example.invalid/o/beta.git")
    config.save_supervisor_key("proj-a", "gb_sk_aaa", remotes=["example.invalid/o/alpha"],
                               names=["alpha"])
    config.save_supervisor_key("proj-b", "gb_sk_bbb", remotes=["example.invalid/o/beta"],
                               names=["beta"])
    return a, b


@pytest.fixture
def seen(monkeypatch):
    calls = []

    def fake(url, key, line):
        calls.append(key)
        return json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})
    monkeypatch.setattr(mcp_mod, "_forward", fake)
    return calls


LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"


def _serve(here):
    out = io.StringIO()
    mcp_mod.serve("http://gb.invalid", here, io.StringIO(LIST), out)
    return out.getvalue()


def test_each_directory_forwards_with_its_own_projects_key(tmp_path, seen):
    a, b = _stored(tmp_path)
    _serve(a)
    _serve(b)
    assert seen == ["gb_sk_aaa", "gb_sk_bbb"]


def test_a_directory_matching_nothing_is_a_tool_error_and_sends_nothing(tmp_path, seen):
    _stored(tmp_path)
    other = _repo(tmp_path / "gamma", "https://example.invalid/o/gamma.git")
    out = json.loads(_serve(other))
    assert seen == []
    text = json.dumps(out)
    assert "gban adopt" in text and "matches no project" in text


def test_a_tool_call_in_an_unresolved_directory_is_an_is_error_result(tmp_path, seen):
    _stored(tmp_path)
    other = _repo(tmp_path / "gamma", "https://example.invalid/o/gamma.git")
    out = io.StringIO()
    call = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                       "params": {"name": "get_context"}}) + "\n"
    mcp_mod.serve("http://gb.invalid", other, io.StringIO(call), out)
    reply = json.loads(out.getvalue())
    assert reply["result"]["isError"] is True and seen == []


def test_two_projects_claiming_one_directory_is_refused(tmp_path, seen):
    a, _ = _stored(tmp_path)
    config.save_supervisor_key("proj-c", "gb_sk_ccc", remotes=["example.invalid/o/alpha"])
    out = _serve(a)
    assert seen == [] and "several projects" in out and "gban adopt" in out


def test_a_stored_default_is_never_a_fallback(tmp_path, seen):
    _stored(tmp_path)
    config.save_settings(project="proj-a")
    other = _repo(tmp_path / "gamma", "https://example.invalid/o/gamma.git")
    _serve(other)
    assert seen == []
