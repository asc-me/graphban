"""The map verbs write to the checkout's project, never to the stored default (GRPH-2892)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gban import cli, codemap_service as svc, config, stackmap
from gban.cli import main
from gban.client import EXIT_REFUSED, Unreachable
from test_codemap_since import PinnedGraph, _origin

HERE, DEFAULT = "graphban-control", "agentledger"
REPOS = {HERE: "github.com/asc-me/control", DEFAULT: "github.com/asc-me/agentledger"}


class Box:
    """A server holding two projects, spoken to through the real `mcp_caller`."""

    def __init__(self) -> None:
        self.graphs = {p: PinnedGraph() for p in REPOS}
        # What the bug would have retired: the default project's own nodes.
        self.graphs[DEFAULT].nodes = {
            f"old/{i}.py": {"path": f"old/{i}.py", "summary": "", "fresh": True} for i in range(5)}
        self.graphs[HERE].nodes = {"gone.py": {"path": "gone.py", "summary": "", "fresh": True}}
        self.stack_posts: list[str] = []
        self.down = False

    def client(self, url, token="", api_key=""):
        box = self

        class _Client:
            def call(self, method, path, body=None, timeout=None):
                if box.down:
                    raise Unreachable("could not reach the box")
                if path == "/api/projects":
                    assert token, "an API key cannot read /api/projects"
                    return [{"id": p, "name": p, "repo_url": r} for p, r in REPOS.items()]
                if path == "/api/platform/stack/app":
                    box.stack_posts.append(body["project_id"])
                    return {}
                if path == "/api/agent/code/map/pin":
                    return box.graphs[body["project_id"]](codemap_pin(), body)
                tool, args = body["params"]["name"], dict(body["params"]["arguments"])
                if tool == "list_projects":
                    out = {"results": [{"id": p, "name": p} for p in REPOS]}
                elif tool == "get_context":
                    out = {"project_id": args["project_id"], "repo_url": REPOS[args["project_id"]]}
                else:
                    out = box.graphs[args.pop("project_id")](tool, args)
                return {"result": {"structuredContent": out}}
        return _Client()

    def writes(self, project: str) -> list[dict]:
        return [a for t, a in self.graphs[project].calls if t == "describe_code"]


def codemap_pin() -> str:
    from gban import codemap
    return codemap.PIN_TOOL


def _set_origin(repo: Path, url: str) -> None:
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", url], check=True)


@pytest.fixture(params=["session", "key only"])
def box(request, tmp_path, monkeypatch):
    """Standing in graphban-control's checkout, with agentledger stored as the default."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbhome"))
    for var in (config.URL_ENV, config.PROJECT_ENV, config.API_KEY_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GBFLEET_API_KEY", "gb_sk_supersecretkey123456")
    config.save_settings(url="http://gb.invalid", project=DEFAULT)
    made = Box()
    monkeypatch.setattr(cli, "Client", made.client)
    monkeypatch.setattr("gban.client.Client", made.client)
    monkeypatch.setattr(cli, "authenticated", lambda url, **kw: made.client(url, token="t"))
    monkeypatch.setattr(cli, "_adopt_keys", lambda args: None)
    if request.param == "session":
        monkeypatch.setattr(config, "session", lambda: {"refresh_token": "r"})
    made.repo = _origin(tmp_path)  # a directory called `work`: only the remote names it
    _set_origin(made.repo, "git@github.com:asc-me/control.git")
    monkeypatch.chdir(made.repo)
    return made


def test_dry_run_reads_the_directorys_project_and_names_it(box, capsys):
    assert main(["code", "map", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert " 1 existing nodes" in out and "1 gone" in out  # HERE's one node, not DEFAULT's five
    assert out.index(f"project {HERE} (") < out.index("existing nodes")
    assert box.graphs[DEFAULT].calls == [] and box.writes(HERE) == []


def test_a_real_run_writes_only_to_the_directorys_project(box, capsys):
    """Sabotage: resolve with `config.resolve(args.project, ..., "project")` again and this
    fails, with agentledger's five nodes retired."""
    assert main(["code", "map"]) == 0
    out = capsys.readouterr().out
    assert out.index(f"project {HERE} (") < out.index("described ")
    assert box.writes(HERE)
    assert box.graphs[DEFAULT].calls == []
    assert all(n["fresh"] for n in box.graphs[DEFAULT].nodes.values())


def test_a_subdirectory_resolves_like_the_top_of_its_checkout(box, monkeypatch):
    monkeypatch.chdir(box.repo / "web")
    assert main(["code", "map"]) == 0
    assert box.writes(HERE) and box.graphs[DEFAULT].calls == []


def test_a_named_project_still_wins(box, capsys):
    assert main(["--project", DEFAULT, "code", "map", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"project {DEFAULT} (named by" in out and " 5 existing nodes" in out


def test_a_checkout_of_no_project_is_refused_not_sent_to_the_default(box, capsys):
    _set_origin(box.repo, "https://github.com/someone/else")
    assert main(["code", "map"]) == EXIT_REFUSED
    assert "Pass --project" in capsys.readouterr().err
    assert all(g.calls == [] for g in box.graphs.values())


@pytest.fixture
def mapped_stack(monkeypatch):
    built = []

    def build(start, project_id=""):
        built.append(project_id)
        return {"project_id": project_id, "mapped_sha": "a" * 40}, [], "coverage"
    monkeypatch.setattr(stackmap, "build_record", build)
    return built


def test_stack_map_posts_to_the_directorys_project(box, mapped_stack, capsys):
    assert main(["stack", "map", "--dry-run"]) == 0
    done = capsys.readouterr()
    assert json.loads(done.out)["project_id"] == HERE and f"project {HERE} (" in done.err
    assert box.stack_posts == []
    assert main(["stack", "map"]) == 0
    assert box.stack_posts == [HERE]


def test_stack_map_refuses_a_checkout_of_no_project_and_still_dry_runs(box, mapped_stack, capsys):
    _set_origin(box.repo, "https://github.com/someone/else")
    assert main(["stack", "map"]) == EXIT_REFUSED
    assert "needs a project to post" in capsys.readouterr().err
    assert box.stack_posts == []
    assert main(["stack", "map", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["project_id"] == ""


def test_stack_dry_run_needs_no_server(box, mapped_stack, capsys):
    box.down = True
    assert main(["stack", "map", "--dry-run"]) == 0
    assert "names no project" in capsys.readouterr().err


def test_service_install_writes_the_directorys_project_into_the_unit(box, monkeypatch, capsys):
    monkeypatch.setattr(svc, "host_kind", lambda: "systemd")
    monkeypatch.setattr(svc, "_run", lambda cmd, timeout=20.0: (0, ""))
    assert main(["code", "map", "service", "install"]) == 0
    unit = svc.unit_paths(svc.service_id(svc.repo_toplevel(box.repo)), "systemd")[0].read_text()
    assert f"--project {HERE} " in unit and f"--project {DEFAULT}" not in unit


def test_service_run_without_a_project_writes_to_the_directorys(box, monkeypatch, capsys):
    monkeypatch.setattr(svc, "record_run", lambda sid, top, call, nightly, **kw: (
        call("get_code_map", {"limit": 0}), {"outcome": "ok", "project": kw["project"]})[1])
    assert main(["code", "map", "service", "run"]) == 0
    assert json.loads(capsys.readouterr().out)["project"] == HERE
    assert box.graphs[HERE].calls and box.graphs[DEFAULT].calls == []


def test_service_run_that_cannot_name_a_project_is_logged_as_failed(box, capsys):
    _set_origin(box.repo, "https://github.com/someone/else")
    assert main(["code", "map", "service", "run"]) == EXIT_REFUSED
    last = svc.read_log(svc.service_id(svc.repo_toplevel(box.repo)))[-1]
    assert (last["outcome"], last["stage"]) == ("failed", "project")
    assert all(g.calls == [] for g in box.graphs.values())


def test_scan_plans_the_directorys_project(box, monkeypatch):
    seen = []
    monkeypatch.setattr(cli.scan_mod, "run_scan", lambda start, sha, call, **kw: (
        seen.append(call("get_context", {})["project_id"]), {"sha": "x", "dry_run": True})[1])
    assert main(["scan", "--dry-run"]) == 0
    assert seen == [HERE]
