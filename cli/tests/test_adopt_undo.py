"""`gban adopt` creating its project, past what GRPH-2435 added (GRPH-2437).

- A create the server refuses stops the apply at step `project` with the repo and home configs
  byte-identical, and `gban adopt --undo` then removes the manifest.
- A name taken by a project the caller cannot read stops with `--project` as the fix; no other
  name is tried, and the suffixed project the server made is deleted again.
- Undo of an adopt that created its project names it and, on a terminal, asks whether to delete
  it (default no). Without a terminal it is kept unless `--delete-project --yes`.
"""
from __future__ import annotations

import json

from gban import adopt, cli as cli_mod
from gban.client import Refused, Unreachable

from test_adopt import URL, _adopt as _adopt_core, _tree, fresh, world  # noqa: F401


def _adopt(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "adopt", "--no-report", *extra])


def _apply(capsys) -> None:
    assert _adopt("--apply") == 0
    capsys.readouterr()


def _refuse_create(server, monkeypatch, exc):
    real = server.call

    def call(method, path, body=None):
        if method == "POST" and path == "/api/projects":
            raise exc
        return real(method, path, body)
    monkeypatch.setattr(server, "call", call)


def _taken(server, monkeypatch, delete_fails=False):
    """The server's unique_slug: `repo` is held by a project the caller cannot list."""
    real = server.call

    def call(method, path, body=None):
        if method == "POST" and path == "/api/projects":
            server.writes.append(("create-project", body))
            server.projects.add("repo-2")
            return {"id": "repo-2", "name": body["name"]}
        if delete_fails and method == "DELETE" and path == "/api/projects/repo-2":
            raise Refused(403, "only an owner may delete a project", "")
        return real(method, path, body)
    monkeypatch.setattr(server, "call", call)


# ---- a refused create stops at `project` and changes nothing --------------------------------


def test_a_refused_create_stops_at_project_and_leaves_the_configs_byte_identical(
        fresh, capsys, monkeypatch):
    repo, home, server = fresh["repo"], fresh["home"], fresh["server"]
    _refuse_create(server, monkeypatch, Refused(403, "this key may not create projects", ""))
    before = _tree(repo, home)

    code = _adopt("--apply")

    captured = capsys.readouterr()
    assert code == 1
    out = json.loads(captured.out)
    assert out["stopped_at"] == "project" and out["done"] == ["manifest"]
    assert "this key may not create projects" in out["error"]
    assert "stopped at step `project`" in captured.err and "adopt --undo" in captured.err
    assert server.minted == [] and server.writes == []
    [path] = adopt.manifests(repo)
    m = json.loads(path.read_text())
    assert m["state"] == "stopped" and m["project"] == "" and m["project_created"] is None
    # Everything outside the manifest folder is as it was.
    after = {k: v for k, v in _tree(repo, home).items() if str(path.parent) not in k}
    assert after == before

    assert _adopt("--undo") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"] == {"id": None, "server": URL, "created": False, "deleted": False}
    assert adopt.manifests(repo) == [] and _tree(repo, home) == before


def test_an_unreachable_server_at_create_stops_the_same_way(fresh, capsys, monkeypatch):
    _refuse_create(fresh["server"], monkeypatch, Unreachable("connection refused"))
    assert _adopt("--apply") == 1
    assert json.loads(capsys.readouterr().out)["stopped_at"] == "project"


# ---- a taken name stops with --project as the fix -------------------------------------------


def test_a_name_taken_by_an_unreadable_project_stops_and_tries_no_other(
        fresh, capsys, monkeypatch):
    repo, home, server = fresh["repo"], fresh["home"], fresh["server"]
    _taken(server, monkeypatch)
    before = _tree(repo, home)

    code = _adopt("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["stopped_at"] == "project"
    assert "'repo' is taken by a project you cannot read" in out["error"]
    assert "--project" in out["error"] and "no other name is tried" in out["error"]
    # One create, deleted again; nothing patched, no key minted.
    assert [w[0] for w in server.writes] == ["create-project", "delete-project"]
    assert server.deleted == ["repo-2"] and server.minted == []
    [path] = adopt.manifests(repo)
    m = json.loads(path.read_text())
    assert m["project"] == "" and m["project_created"]["deleted_at"]
    after = {k: v for k, v in _tree(repo, home).items() if str(path.parent) not in k}
    assert after == before

    assert _adopt("--undo") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"]["id"] is None and out["project"]["created"] is False
    assert server.deleted == ["repo-2"] and adopt.manifests(repo) == []


def test_a_suffixed_project_that_cannot_be_deleted_is_kept_and_said(
        fresh, capsys, monkeypatch):
    server = fresh["server"]
    _taken(server, monkeypatch, delete_fails=True)

    assert _adopt("--apply") == 1
    out = json.loads(capsys.readouterr().out)
    assert "only an owner may delete a project" in out["error"]
    assert "adopt --undo` offers to delete it" in out["error"]
    m = json.loads(adopt.manifests(fresh["repo"])[0].read_text())
    assert m["project"] == "repo-2" and "deleted_at" not in m["project_created"]


# ---- undo asks about a project it created ---------------------------------------------------


def test_undo_on_a_terminal_names_the_created_project_and_asks(fresh, capsys, monkeypatch):
    server = fresh["server"]
    _apply(capsys)
    asked = []
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "y")

    assert _adopt("--undo") == 0

    captured = capsys.readouterr()
    assert "this adopt created the project repo" in captured.err
    assert "[y/N]" in captured.err and len(asked) == 1
    out = json.loads(captured.out)
    assert out["project"] == {"id": "repo", "server": URL, "created": True, "deleted": True}
    assert server.deleted == ["repo"] and adopt.manifests(fresh["repo"]) == []


def test_undo_on_a_terminal_keeps_it_by_default(fresh, capsys, monkeypatch):
    server = fresh["server"]
    _apply(capsys)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")

    assert _adopt("--undo") == 0

    out = json.loads(capsys.readouterr().out)
    assert out["project"]["created"] is True and out["project"]["deleted"] is False
    assert server.deleted == []


def test_undo_without_a_terminal_keeps_it_unless_told(fresh, capsys, monkeypatch):
    server = fresh["server"]
    _apply(capsys)
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(
        AssertionError("asked without a terminal")))

    assert _adopt("--undo") == 0
    assert "--delete-project --yes" in capsys.readouterr().err
    assert server.deleted == []


def test_undo_of_an_adopt_onto_an_existing_project_never_asks(world, capsys, monkeypatch):
    assert _adopt_core("--apply") == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(
        AssertionError("asked about a project the adopt did not create")))

    assert _adopt_core("--undo") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"] == {"id": "core", "server": URL, "created": False, "deleted": False}
