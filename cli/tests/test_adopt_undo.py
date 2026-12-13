"""`gban adopt --undo` on an adopt that created its project (GRPH-2437).

A project the adopt made is the one thing undo may offer to delete without being told to: it
names it, and on a terminal asks (default no). Without a terminal it is kept unless
`--delete-project --yes` says otherwise, as for any project.
"""
from __future__ import annotations

import json

from gban import adopt, cli as cli_mod

from test_adopt import URL, creating, world  # noqa: F401


def _apply(world, monkeypatch, capsys):
    server = creating(world, monkeypatch)
    assert cli_mod.main(["--json", "--server", URL, "adopt", "--no-report", "--apply"]) == 0
    capsys.readouterr()
    return server


def _undo(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "adopt", "--undo", *extra])


def test_undo_on_a_terminal_names_the_created_project_and_asks(world, capsys, monkeypatch):
    server = _apply(world, monkeypatch, capsys)
    asked = []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "y")

    assert _undo() == 0

    captured = capsys.readouterr()
    assert "this adopt created the project repo" in captured.err
    assert "[y/N]" in captured.err and len(asked) == 1
    out = json.loads(captured.out)
    assert out["project"] == {"id": "repo", "server": URL, "created": True, "deleted": True}
    assert server.deleted == ["repo"] and adopt.manifests(world["repo"]) == []


def test_undo_on_a_terminal_keeps_it_by_default(world, capsys, monkeypatch):
    server = _apply(world, monkeypatch, capsys)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")

    assert _undo() == 0

    out = json.loads(capsys.readouterr().out)
    assert out["project"]["created"] is True and out["project"]["deleted"] is False
    assert server.deleted == []


def test_undo_without_a_terminal_keeps_it_unless_told(world, capsys, monkeypatch):
    server = _apply(world, monkeypatch, capsys)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(
        AssertionError("asked without a terminal")))

    assert _undo() == 0
    captured = capsys.readouterr()
    assert "--delete-project --yes" in captured.err
    assert server.deleted == []


def test_undo_without_a_terminal_deletes_it_with_delete_project_yes(world, capsys,
                                                                    monkeypatch):
    server = _apply(world, monkeypatch, capsys)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _undo("--delete-project", "--yes") == 0
    assert json.loads(capsys.readouterr().out)["project"]["deleted"] is True
    assert server.deleted == ["repo"]
