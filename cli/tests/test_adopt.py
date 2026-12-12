"""`gban adopt` writes one manifest before it changes anything (GRPH-P123, GRPH-2413).

The failure these tests exist for: `gban setup` wrote to about ten places and kept a scatter of
`.bak-<stamp>` copies with no index of what it had changed. A repo that cannot be put back is a
trial nobody can risk, so the manifest is the precondition, not a report: if it cannot be
written, nothing else is.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tomllib
from pathlib import Path

import pytest

from gban import adopt, cli as cli_mod, config, doctor as doctor_mod, harness as harness_mod
from gban import setup as setup_mod
from gban.client import Refused

URL = "http://gb.invalid"
OTHER = "/somewhere/else/repo"


class Server:
    """Mints a key and answers `get_context` for the keys it issued, as test_setup's does."""

    def __init__(self):
        self.minted, self.issued, self.by_id = [], set(), {}
        self.revoked, self.deleted, self.projects = [], [], {"core"}
        self.rules = [{"id": "R1", "title": "Two agents per change",
                       "summary": "A builder never\n  signs off its own work.",
                       "enforcement": "observe"}]
        self.pack = None  # `/api/playbooks`; None answers 404, as a server with no pack does

    def call(self, method, path, body=None):
        if path == "/api/playbooks":
            if self.pack is None:
                raise Refused(404, "no pack", "")
            return self.pack
        if path == "/api/api-keys" and method == "POST":
            self.minted.append(body)
            fresh = f"gb_sk_new{len(self.minted)}"
            self.issued.add(fresh)
            self.by_id[f"key_{len(self.minted)}"] = fresh
            return {"id": f"key_{len(self.minted)}", "plaintext": fresh}
        if method == "DELETE" and path.startswith("/api/api-keys/"):
            kid = path.rsplit("/", 1)[1]
            self.revoked.append(kid)
            self.issued.discard(self.by_id.get(kid))
            return {}
        if method == "DELETE" and path.startswith("/api/projects/"):
            self.deleted.append(path.rsplit("/", 1)[1])
            self.projects.discard(path.rsplit("/", 1)[1])
            return {}
        if method == "GET" and path.startswith("/api/rules?project_id="):
            return {"version": "x", "rules": self.rules}
        raise AssertionError(f"unexpected {method} {path}")


def _context(server):
    def call(self, method, path, body=None):
        if self.api_key not in server.issued:
            raise Refused(401, "invalid api key", "")
        ctx = {"project_id": "core", "writable_projects": ["core"], "key_project_id": "core",
               "eligible_roles": ["planner", "worker"], "fleet_wave": None, "missing_tiers": []}
        return {"result": {"content": [{"text": json.dumps(ctx)}]}}
    return call


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tree(*roots: Path) -> dict[str, bytes]:
    """Every file under each root (bar `.git`), so 'byte-identical' is a dict comparison."""
    out = {}
    for root in roots:
        if root.is_file():
            out[str(root)] = root.read_bytes()
            continue
        for p in sorted(root.rglob("*")):
            if p.is_file() and ".git" not in p.relative_to(root).parts:
                out[str(p)] = p.read_bytes()
    return out


UNIT = Path("/tmp/gban-test-units/com.graphban.harness.plist")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """A repo with its own agent config, and a home whose `~/.claude.json` serves another repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
         "commit", "--allow-empty", "-qm", "init")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.local.json").write_text(
        json.dumps({"permissions": {"allow": ["Bash(ls:*)"]}}, indent=2) + "\n", encoding="utf-8")

    home = tmp_path / "home"
    home.mkdir()
    claude = home / ".claude.json"
    claude.write_text(json.dumps({"projects": {OTHER: {"mcpServers": {
        "graphban": {"type": "http", "url": "http://x/api/mcp",
                     "headers": {"X-API-Key": "gb_sk_other"}}}}}}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    grok = home / ".grok" / "config.toml"
    grok.parent.mkdir()
    grok.write_text('[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
                    f'args = ["mcp", "--repo", "{OTHER}", "--project", "elsewhere"]\n',
                    encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_PATH", str(claude))
    monkeypatch.setattr(setup_mod, "grok_home", lambda: grok)
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
    monkeypatch.chdir(repo)

    server = Server()
    monkeypatch.setattr(setup_mod.Client, "call", _context(server))
    monkeypatch.setattr(cli_mod, "authenticated", lambda url, act="": server)
    monkeypatch.setattr(doctor_mod, "find_supervisor", lambda: "")
    monkeypatch.setattr(doctor_mod, "install_supervisor", lambda: (False, "uv is not here"))
    # A bridge installed by the adopt, on a server that counts as local.
    monkeypatch.setattr(harness_mod, "installed", lambda *a, **k: False)
    uninstalled = []
    monkeypatch.setattr(harness_mod, "uninstall",
                        lambda *a, **k: uninstalled.append(str(UNIT)) or [str(UNIT)])
    real_step = setup_mod.harness_step
    monkeypatch.setattr(setup_mod, "harness_step", lambda url, install=True: real_step(
        url, install, local=True, which=lambda b: "/bin/" + b if b == "claude" else None,
        installer=lambda: (UNIT, []), healthy=lambda port, token: harness_mod.RUNNING,
        prober=lambda name: {"state": "available"}))
    return {"repo": repo, "home": home, "claude": claude, "grok": grok, "server": server,
            "uninstalled": uninstalled}


def _adopt(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "--project", "core", "adopt",
                         "--no-report", *extra])


def test_apply_writes_one_manifest_listing_everything_with_both_hashes(world, capsys):
    repo, claude, grok = world["repo"], world["claude"], world["grok"]
    before = {rel: (repo / rel).read_bytes()
              for rel in (".gitignore", ".claude/settings.local.json")}

    code = _adopt("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    [path] = adopt.manifests(repo)
    assert out["manifest"] == str(path)
    assert path.parent.parent == (repo / ".graphban" / "adopt").resolve()
    m = json.loads(path.read_text())
    assert m["server"] == URL and m["project"] == "core" and m["state"] == "applied"
    assert m["credential"] == {"id": "key_1", "reused": False}
    assert m["services"] == [{"name": "harness bridge", "unit": str(UNIT)}]

    files = {f["path"]: f for f in m["files"]}
    # The files that existed: their before hash, a byte copy beside the manifest, the after hash.
    for rel, data in before.items():
        f = files[rel]
        assert f["existed"] is True
        assert f["sha256_before"] == _sha(data)
        assert (path.parent / f["copy"]).read_bytes() == data
        assert f["sha256_after"] == _sha((repo / rel).read_bytes())
        assert f["sha256_after"] != f["sha256_before"], rel
    # Files the adopt created: absent before, hashed after.
    for slug in setup_mod.shipped_slugs():
        f = files[f".claude/skills/{slug}/SKILL.md"]
        assert f["existed"] is False and f["sha256_before"] is None and f["copy"] is None
        assert f["sha256_after"] == _sha((repo / f["path"]).read_bytes())
    assert files[".graphban/playbooks.json"]["existed"] is False
    assert not any(p.startswith(".graphban/adopt") for p in files)

    # Home configs: only the entries, keyed by project. The other repo's entry is not copied.
    entries = {(e["config"], tuple(e["key"])): e for e in m["home_entries"]}
    here = str(repo.resolve())
    for name in ("graphban", "gbfleet"):
        e = entries[(str(claude), ("projects", here, "mcpServers", name))]
        assert e["action"] == "add" and e["old"] is None and e["written"] is True
        assert e["project"] == here
    replaced = entries[(str(grok), ("mcp_servers", "gbfleet"))]
    assert replaced["action"] == "replace"
    assert replaced["old"]["args"] == ["mcp", "--repo", OTHER, "--project", "elsewhere"]
    assert entries[(str(grok), ("mcp_servers", "graphban"))]["action"] == "add"
    assert "gb_sk_other" not in path.read_text(), "another project's entry was copied"
    assert json.loads(claude.read_text())["projects"][OTHER]["mcpServers"]["graphban"]

    # Every .gitignore line it appended, the manifest folder's own first among them.
    added = m["gitignore_lines"]
    # (`.claude/settings.local.json` is appended only when git does not already ignore it,
    # which a global excludes file may.)
    assert adopt.IGNORE in added and ".mcp.json" in added
    gi = (repo / ".gitignore").read_text()
    assert gi.startswith("node_modules/\n") and all(line in gi.splitlines() for line in added)
    ignored = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", str(path)])
    assert ignored.returncode == 0, "the manifest (which copies credentials) is committable"

    # No .bak-<stamp> anywhere: the manifest is the backup.
    assert not [p for p in (*repo.rglob("*.bak-*"), *world["home"].rglob("*.bak-*"))]


def test_the_manifest_is_written_before_any_other_change(world, monkeypatch):
    """The first change adopt makes is `.gitignore`; by then the manifest is on disk and
    already holds the files that existed, byte copies included."""
    calls = []
    real_ensure = setup_mod.gitignore.ensure

    def ensure(repo):
        if not calls:
            m = json.loads(adopt.active().path.read_text())
            files = {f["path"]: f for f in m["files"]}
            assert {".gitignore", ".claude/settings.local.json"} <= set(files)
            assert (adopt.active().dir / files[".gitignore"]["copy"]).read_text() \
                == "node_modules/\n"
            assert (world["repo"] / ".gitignore").read_text() == "node_modules/\n"
            assert world["server"].minted == []
        calls.append(repo)
        return real_ensure(repo)
    monkeypatch.setattr(setup_mod.gitignore, "ensure", ensure)

    assert _adopt("--apply") == 0


def test_a_manifest_that_cannot_be_written_changes_nothing(world, monkeypatch, capsys):
    repo = world["repo"]
    before = _tree(repo, world["home"])

    def broken(self):
        raise OSError("disk full")
    monkeypatch.setattr(adopt.Manifest, "save", broken)

    code = _adopt("--apply")

    assert code != 0
    assert "could not write the adopt manifest" in capsys.readouterr().err
    assert _tree(repo, world["home"]) == before
    assert not (repo / ".graphban").exists()
    assert world["server"].minted == [], "a credential was minted with no manifest"


def test_an_unwritable_graphban_folder_changes_nothing(world, capsys):
    repo = world["repo"]
    (repo / ".graphban").write_text("not a folder\n", encoding="utf-8")
    before = _tree(repo, world["home"])

    assert _adopt("--apply") != 0
    assert _tree(repo, world["home"]) == before
    assert world["server"].minted == []


def test_an_adopted_repo_is_refused_with_its_manifest_path(world, capsys):
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(world["repo"])
    capsys.readouterr()
    before = _tree(world["repo"], world["home"])

    code = _adopt("--apply")

    err = capsys.readouterr().err
    assert code != 0
    assert str(path) in err and "--undo" in err
    assert _tree(world["repo"], world["home"]) == before


def test_without_apply_nothing_is_written(world, capsys):
    before = _tree(world["repo"], world["home"])

    assert _adopt() == 0

    out = json.loads(capsys.readouterr().out)
    assert out["applied"] is False
    assert ".claude/settings.local.json" in out["plan"]["files"]
    assert _tree(world["repo"], world["home"]) == before
    assert world["server"].minted == []


# ---- undo (GRPH-2417) ---------------------------------------------------------------------------
#
# The failure these exist for: a trial nobody can back out of is a trial nobody risks. Undo must
# put back exactly what was there, and must never overwrite what somebody changed since — a file
# edited after the adopt, or a home entry another repo's adopt has taken over.

def _undo(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "adopt", "--undo", *extra])


def _bare(tree: dict[str, bytes]) -> dict[str, bytes]:
    """The tree without the manifest folder, which part 2 (GRPH-2418) removes.

    Matched on the path's parts, not on a `/`-joined string: `_tree` keys are `str(Path)`,
    which is `\\`-separated on Windows, where a `/` pattern filtered nothing and every
    byte-identical comparison failed on the manifest folder (the red Windows job on daa902f2).
    """
    return {p: b for p, b in tree.items() if not _in_manifest_folder(p)}


def _in_manifest_folder(path: str) -> bool:
    parts, root = Path(path).parts, adopt.ROOT.parts
    return any(parts[i:i + len(root)] == root for i in range(len(parts)))


def test_undo_returns_every_repo_file_and_home_config_byte_identical(world, capsys):
    repo, home, server = world["repo"], world["home"], world["server"]
    before = _tree(repo, home)
    assert _adopt("--apply") == 0
    capsys.readouterr()
    assert _bare(_tree(repo, home)) != before

    code = _undo()

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert _bare(_tree(repo, home)) == before
    assert out["left"] == [] and out["failed"] == []
    assert ".gitignore" in out["restored"] and ".graphban/playbooks.json" in out["deleted"]
    # The adopt's service is gone; its credential is revoked and authenticates no one.
    assert world["uninstalled"] == [str(UNIT)]
    assert server.revoked == ["key_1"] and "gb_sk_new1" not in server.issued
    with pytest.raises(Refused):
        setup_mod.Client(URL, api_key="gb_sk_new1").call("POST", "/api/mcp", {})
    # The project, its rules and history stay on the server.
    assert server.projects == {"core"} and server.deleted == []
    assert out["project"] == {"id": "core", "server": URL, "deleted": False}
    # Undone: the manifest folder is removed last, so the repo is byte-identical with nothing
    # filtered out; it can be adopted again, and a second undo has nothing to do.
    assert _tree(repo, home) == before
    assert out["manifest_removed"] is True and out["manifest_kept"] is None
    assert not (repo / ".graphban").exists()
    assert adopt.current(repo) is None
    assert _undo() != 0


# ---- the manifest folder is removed last (GRPH-2418) --------------------------------------------
#
# The failure these exist for: the manifest holds the only copy of what the repo looked like
# before. Removing it after a step that failed would leave an undo that cannot be finished.

def test_a_partial_undo_keeps_the_manifest_and_a_second_run_completes_it(world, capsys,
                                                                         monkeypatch):
    repo, home, server = world["repo"], world["home"], world["server"]
    before = _tree(repo, home)
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(repo)
    capsys.readouterr()
    uninstalled = world["uninstalled"]
    flaky = {"fail": True}

    def uninstall(*a, **k):
        if flaky["fail"]:
            raise RuntimeError("launchctl is busy")
        uninstalled.append(str(UNIT))
        return [str(UNIT)]
    monkeypatch.setattr(harness_mod, "uninstall", uninstall)

    assert _undo() == 1

    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert [f["step"] for f in out["failed"]] == ["service harness bridge"]
    assert out["manifest_removed"] is False and out["manifest_kept"] == str(path.parent)
    # The manifest stays, not marked undone, with the byte copies of what was there before.
    assert path.is_file() and adopt.current(repo) == path
    assert json.loads(path.read_text(encoding="utf-8"))["undone_at"] is None
    # Everything else is already back, and the credential revoked.
    assert _bare(_tree(repo, home)) == before
    assert server.revoked == ["key_1"] and uninstalled == []

    flaky["fail"] = False
    assert _undo() == 0

    out = json.loads(capsys.readouterr().out)
    assert out["failed"] == [] and out["left"] == []
    assert out["services_removed"] == [{"name": "harness bridge", "removed": [str(UNIT)]}]
    assert out["manifest_removed"] is True
    assert _tree(repo, home) == before
    assert adopt.current(repo) is None


def test_a_partial_undo_prints_what_remains_and_how_to_finish(world, capsys, monkeypatch):
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(world["repo"])
    capsys.readouterr()
    monkeypatch.setattr(harness_mod, "uninstall",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("busy")))

    assert cli_mod.main(["--server", URL, "adopt", "--undo"]) == 1

    out = capsys.readouterr().out
    assert "did not finish" in out and "FAILED service harness bridge" in out
    assert f"manifest kept: {path.parent}" in out and "adopt --undo` again" in out


def test_a_failed_project_delete_keeps_the_manifest(world, capsys, monkeypatch):
    repo, server = world["repo"], world["server"]
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(repo)
    capsys.readouterr()
    real = server.call

    def call(method, path_, body=None):
        if method == "DELETE" and path_.startswith("/api/projects/"):
            raise Refused(503, "server busy", "")
        return real(method, path_, body)
    monkeypatch.setattr(server, "call", call)

    assert _undo("--delete-project", "--yes") == 1

    out = json.loads(capsys.readouterr().out)
    assert [f["step"] for f in out["failed"]] == ["delete project"]
    assert out["project"]["deleted"] is False and path.is_file()

    monkeypatch.setattr(server, "call", real)
    assert _undo("--delete-project", "--yes") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"]["deleted"] is True and out["manifest_removed"] is True
    assert server.deleted == ["core"] and not path.parent.exists()


def test_a_manifest_folder_that_cannot_be_removed_is_named_and_not_undone_twice(
        world, capsys, monkeypatch):
    repo = world["repo"]
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(repo)
    capsys.readouterr()
    monkeypatch.setattr(adopt, "_rmtree", lambda folder: (_ for _ in ()).throw(
        PermissionError("in use")))

    assert _undo() == 1

    out = json.loads(capsys.readouterr().out)
    assert [f["step"] for f in out["failed"]] == ["manifest folder"]
    assert out["manifest_kept"] == str(path.parent)
    # Every step ran, so the manifest reads as undone: a rerun does not reverse it again.
    assert adopt.current(repo) is None


def test_a_file_changed_after_the_adopt_is_left_and_named_with_both_hashes(world, capsys):
    repo = world["repo"]
    before = _tree(repo, world["home"])
    assert _adopt("--apply") == 0
    capsys.readouterr()
    [path] = adopt.manifests(repo)
    written = {f["path"]: f for f in json.loads(path.read_text(encoding="utf-8"))["files"]}
    settings = repo / ".claude" / "settings.local.json"
    settings.write_text('{"mine": true}\n', encoding="utf-8")
    slug = setup_mod.shipped_slugs()[0]
    skill = repo / ".claude" / "skills" / slug / "SKILL.md"
    skill.write_text("my own notes\n", encoding="utf-8")
    gi = repo / ".gitignore"
    gi.write_text(gi.read_text(encoding="utf-8") + "dist/\n", encoding="utf-8")

    assert _undo() == 0

    out = json.loads(capsys.readouterr().out)
    left = {l["path"]: l for l in out["left"]}
    for target, rel in ((settings, ".claude/settings.local.json"),
                        (skill, f".claude/skills/{slug}/SKILL.md")):
        assert left[rel]["sha256_written"] == written[rel]["sha256_after"]
        assert left[rel]["sha256_now"] == _sha(target.read_bytes())
        assert left[rel]["sha256_now"] != left[rel]["sha256_written"]
    assert settings.read_text(encoding="utf-8") == '{"mine": true}\n'
    assert skill.read_text(encoding="utf-8") == "my own notes\n"
    # .gitignore loses only the adopt's lines; the person's own line stays.
    assert gi.read_text(encoding="utf-8") == "node_modules/\ndist/\n"
    assert adopt.IGNORE in out["gitignore_removed"]
    # Everything not touched since is back.
    now = _bare(_tree(repo, world["home"]))
    changed = {str(settings), str(skill), str(gi)}
    assert {p: b for p, b in now.items() if p not in changed} == \
        {p: b for p, b in before.items() if p not in changed}


def test_a_step_failing_mid_apply_stops_names_it_and_undo_puts_it_back(world, capsys,
                                                                       monkeypatch):
    repo, home = world["repo"], world["home"]
    before = _tree(repo, home)

    def broken(repo):
        raise RuntimeError("the skills folder vanished")
    # `skill` runs after the home entries, the credential and .gitignore are written.
    monkeypatch.setattr(setup_mod, "skill", broken)

    code = _adopt("--apply")

    err = capsys.readouterr().err
    assert code != 0
    assert "stopped at step `setup`" in err and "--undo" in err
    [path] = adopt.manifests(repo)
    m = json.loads(path.read_text(encoding="utf-8"))
    assert m["state"] == "stopped" and m["stopped_at"]["step"] == "setup"
    assert _bare(_tree(repo, home)) != before
    assert world["uninstalled"] == []

    assert _undo() == 0

    out = json.loads(capsys.readouterr().out)
    assert out["left"] == [], out["left"]
    assert _bare(_tree(repo, home)) == before
    assert world["server"].revoked == ["key_1"]
    assert world["uninstalled"] == [], "undo removed a service the adopt never installed"


def test_a_service_that_was_there_before_stays(world, capsys, monkeypatch):
    monkeypatch.setattr(harness_mod, "installed", lambda *a, **k: True)
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(world["repo"])
    assert json.loads(path.read_text(encoding="utf-8"))["services"] == []

    assert _undo() == 0
    assert world["uninstalled"] == []


def test_delete_project_only_after_confirmation(world, capsys, monkeypatch):
    repo, server = world["repo"], world["server"]
    assert _adopt("--apply") == 0
    capsys.readouterr()
    adopted = _tree(repo, world["home"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _undo("--delete-project") != 0
    assert "--yes" in capsys.readouterr().err
    assert server.deleted == [] and server.revoked == []
    assert _tree(repo, world["home"]) == adopted, "an unconfirmed undo changed something"

    assert _undo("--delete-project", "--yes") == 0
    out = json.loads(capsys.readouterr().out)
    assert server.deleted == ["core"] and out["project"]["deleted"] is True


def test_delete_project_takes_the_typed_name_at_a_terminal(world, capsys, monkeypatch):
    server = world["server"]
    assert _adopt("--apply") == 0
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "nope")
    assert _undo("--delete-project") != 0
    assert server.deleted == []
    monkeypatch.setattr("builtins.input", lambda prompt="": "core")
    assert _undo("--delete-project") == 0
    assert server.deleted == ["core"]


def test_export_writes_the_rules_into_the_marked_section_of_the_right_file(world, capsys):
    repo = world["repo"]
    (repo / "CLAUDE.md").write_text("# House rules\n\nBe kind.\n", encoding="utf-8")
    assert _adopt("--apply") == 0
    capsys.readouterr()

    assert _undo("--export") == 0

    out = json.loads(capsys.readouterr().out)
    claude_md = repo / "CLAUDE.md"
    assert Path(out["exported"]).samefile(claude_md)
    assert not (repo / "AGENTS.md").exists()
    text = claude_md.read_text(encoding="utf-8")
    assert text.startswith("# House rules\n\nBe kind.\n\n" + adopt.EXPORT_START)
    section = text.split(adopt.EXPORT_START, 1)[1].split(adopt.EXPORT_END, 1)[0]
    assert "**Two agents per change** — A builder never signs off its own work. (observe)" \
        in section


def test_export_prefers_agents_md_and_else_creates_it(tmp_path):
    repo = tmp_path
    section = adopt.render_rules("core", [])
    assert adopt.write_export(repo, section) == repo / "AGENTS.md"
    (repo / "CLAUDE.md").write_text("x\n", encoding="utf-8")
    again = adopt.write_export(repo, adopt.render_rules("core", [{"title": "T"}]))
    assert again == repo / "AGENTS.md"
    text = again.read_text(encoding="utf-8")
    assert text.count(adopt.EXPORT_START) == 1 and "**T**" in text  # replaced, not appended
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "x\n"


def test_without_export_no_instructions_file_changes(world, capsys):
    repo = world["repo"]
    (repo / "CLAUDE.md").write_text("# House rules\n", encoding="utf-8")
    assert _adopt("--apply") == 0
    assert _undo() == 0
    assert (repo / "CLAUDE.md").read_text(encoding="utf-8") == "# House rules\n"
    assert not (repo / "AGENTS.md").exists()


def test_undo_order_never_matters_a_shared_entry_another_adopt_changed_is_left(
        world, capsys, monkeypatch, tmp_path):
    repo_a, claude, grok = world["repo"], world["claude"], world["grok"]
    assert _adopt("--apply") == 0
    repo_b = tmp_path / "repo-b"
    repo_b.mkdir()
    _git(repo_b, "init", "-q")
    _git(repo_b, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
         "commit", "--allow-empty", "-qm", "init")
    monkeypatch.chdir(repo_b)
    assert _adopt("--apply") == 0
    after_b = grok.read_text(encoding="utf-8")
    b_entries = json.loads(claude.read_text(encoding="utf-8"))["projects"][str(repo_b.resolve())]
    capsys.readouterr()

    monkeypatch.chdir(repo_a)
    assert _undo() == 0

    out = json.loads(capsys.readouterr().out)
    left = {l["entry"] for l in out["left"] if l["what"] == "entry"}
    # gbfleet in Grok's file is one table for every repo; repo B now holds it, so it stays.
    assert f"{grok}: mcp_servers.gbfleet" in left
    assert "--repo" in after_b and str(repo_b) in tomllib.loads(grok.read_text(encoding="utf-8"))[
        "mcp_servers"]["gbfleet"]["args"]
    # Entries only repo A wrote are gone; repo B's and the other repo's are as they were.
    projects = json.loads(claude.read_text(encoding="utf-8"))["projects"]
    assert str(repo_a.resolve()) not in projects
    assert projects[str(repo_b.resolve())] == b_entries
    assert projects[OTHER]["mcpServers"]["graphban"]["headers"]["X-API-Key"] == "gb_sk_other"


def test_a_toml_table_comes_back_in_place_byte_for_byte(tmp_path):
    """Grok's file holds other tables around ours; the replaced one returns where it was."""
    cfg = tmp_path / ".grok" / "config.toml"
    cfg.parent.mkdir()
    original = ('# my grok\n[ui]\ntheme = "dark"\n\n[mcp_servers.gbfleet]\ncommand = "x"\n'
                'args = ["a", "[b]"]\n\n[mcp_servers.gbfleet.env]\nK = "v"\n\n'
                '[mcp_servers.other]\ncommand = "y"\n')
    cfg.write_text(original, encoding="utf-8")
    old, _ = adopt.read_entry(cfg, ["mcp_servers", "gbfleet"])
    rec = {"key": ["mcp_servers", "gbfleet"], "old": old,
           **adopt._capture(cfg, ["mcp_servers", "gbfleet"])}
    add = {"key": ["mcp_servers", "graphban"], **adopt._capture(cfg, ["mcp_servers", "graphban"])}
    setup_mod.write_grok_toml(cfg, {"graphban": {"url": "http://u"},
                                    "gbfleet": {"command": "gbfleet", "args": ["mcp"]}})
    assert cfg.read_text(encoding="utf-8") != original

    adopt._undo_toml(cfg, [rec], [add])

    assert cfg.read_text(encoding="utf-8") == original


# Line endings. Undo reads a config as text, which folds `\r\n` to `\n`, and writing it back
# with the platform's ending is not "byte-identical": it turns an LF file into CRLF on Windows
# and a CRLF file into LF everywhere else. Both endings run on every platform, written as
# bytes so the fixture's own platform does not pick one.

def _with_newline(path: Path, newline: bytes) -> None:
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", newline))


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_undo_returns_home_configs_with_the_line_endings_they_had(world, capsys, newline):
    repo, home = world["repo"], world["home"]
    for path in (world["claude"], world["grok"], repo / ".gitignore"):
        _with_newline(path, newline)
    before = _tree(repo, home)
    assert _adopt("--apply") == 0

    assert _undo() == 0

    after = _bare(_tree(repo, home))
    for path in (world["claude"], world["grok"]):
        assert after[str(path)] == before[str(path)], path.name
    assert after == before


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_a_gitignore_changed_after_the_adopt_keeps_its_line_endings(world, capsys, newline):
    gi = world["repo"] / ".gitignore"
    _with_newline(gi, newline)
    assert _adopt("--apply") == 0
    gi.write_bytes(gi.read_bytes() + b"dist/" + newline)

    assert _undo() == 0

    assert gi.read_bytes() == b"node_modules/" + newline + b"dist/" + newline


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_export_keeps_the_instructions_files_line_endings(tmp_path, newline):
    md = tmp_path / "AGENTS.md"
    md.write_bytes(b"# House rules" + newline + newline + b"Be kind." + newline)

    adopt.write_export(tmp_path, adopt.render_rules("core", [{"title": "T"}]))

    data = md.read_bytes()
    assert data.startswith(b"# House rules" + newline + newline + b"Be kind." + newline)
    assert adopt.EXPORT_END.encode() + newline in data
    # One ending throughout: every `\n` is part of a `\r\n` in a CRLF file, none is in an LF one.
    assert data.count(b"\r\n") == (data.count(b"\n") if newline == b"\r\n" else 0)


# ---- GRPH-2414: what the repo already has ---------------------------------------------------

def _commit(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        # Bytes: `kept` compares the file's sha256 with the pack's and the receipt's, and
        # `write_text` on Windows writes `\r\n` for `\n`, which is a different file.
        (repo / rel).write_bytes(text.encode("utf-8"))
    _git(repo, "add", "-f", *files)
    _git(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T", "commit", "-qm", "config")


OWN_HOOKS = '{"version": 1, "hooks": {"afterFileEdit": [{"command": "./mine.sh"}]}}\n'
PACK_AGENT = "---\nname: gb-worker\n---\nwork\n"


def test_a_pack_path_holding_the_repos_own_file_is_kept_with_what_it_leaves_off(world, capsys):
    repo = world["repo"]
    _commit(repo, {".cursor/hooks.json": OWN_HOOKS, ".claude/agents/gb-worker.md": PACK_AGENT,
                   ".cursor/rules/graphban.mdc": "---\nalwaysApply: true\n---\nmine\n"})
    world["server"].pack = {"git_sha": "abc", "files": [
        {"kind": "hook", "path": ".cursor/hooks.json", "body": '{"hooks": {}}\n'},
        {"kind": "hook", "path": ".cursor/hooks/gb_claim_manifest.py", "body": "print()\n"},
        {"kind": "loop", "path": ".claude/agents/gb-worker.md", "body": PACK_AGENT},
        {"kind": "loop", "path": ".cursor/rules/graphban.mdc", "body": "pack rule\n"}]}
    before = _tree(repo, world["home"])

    assert _adopt() == 0

    plan = json.loads(capsys.readouterr().out)["plan"]
    assert plan["pack_read"] is True
    assert plan["kept"] == [
        {"path": ".cursor/hooks.json", "kept": "yours",
         "leaves_off": "Cursor's Graphban hooks (claim manifest, session start, stop, edit "
                       "tracking) are not registered"},
        {"path": ".cursor/rules/graphban.mdc", "kept": "yours",
         "leaves_off": "the Graphban Cursor rule `graphban`"}]
    # The same bytes as the pack (adopted as is) and a path not on disk are not "yours".
    assert _tree(repo, world["home"]) == before

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    out = capsys.readouterr().out
    assert ".cursor/hooks.json  kept: yours — leaves off Cursor's Graphban hooks" in out


def test_a_file_graphban_wrote_is_not_kept_as_yours(world):
    repo = world["repo"]
    _commit(repo, {".cursor/hooks.json": OWN_HOOKS})
    receipt = repo / ".graphban" / "playbooks.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps({"files": {".cursor/hooks.json": _sha(OWN_HOOKS.encode())}}))
    pack = {"git_sha": "abc", "files": [
        {"kind": "hook", "path": ".cursor/hooks.json", "body": "{}\n"}]}
    assert adopt.plan(repo, pack=pack)["kept"] == []
    receipt.unlink()
    assert [k["path"] for k in adopt.plan(repo, pack=pack)["kept"]] == [".cursor/hooks.json"]
    # An unreadable pack claims nothing about its paths.
    p = adopt.plan(repo, pack={"files": [{"kind": "hook", "path": "../x", "body": ""}]})
    assert p["kept"] == [] and p["pack_read"] is False


def test_a_server_with_no_pack_says_kept_is_unknown(world, capsys):
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    assert "unknown: the server's pack could not be read" in capsys.readouterr().out


def test_detect_reads_config_at_head_and_in_the_working_tree(world):
    repo = world["repo"]
    _commit(repo, {".pre-commit-config.yaml": "repos: []\n", ".husky/pre-push": "npm test\n",
                   ".claude/settings.json": "{}\n", ".codex/agents/reviewer.toml": "",
                   ".github/pull_request_template.md": "## Summary\n"})
    (repo / ".cursor" / "rules").mkdir(parents=True)
    (repo / ".cursor" / "rules" / "draft.mdc").write_text("---\nglobs: *.ts\n---\n")
    (repo / ".husky" / "pre-push").unlink()
    (repo / "README.md").write_text("not config\n")

    got = {d["path"]: (d["head"], d["working_tree"]) for d in adopt.detect(repo)}

    assert got == {".pre-commit-config.yaml": (True, True), ".husky/pre-push": (True, False),
                   ".claude/settings.json": (True, True), ".codex/agents/reviewer.toml": (True, True),
                   ".github/pull_request_template.md": (True, True),
                   ".cursor/rules/draft.mdc": (False, True)}


def test_rules_import_ships_the_config_for_the_servers_parsers(world):
    from gban import rules
    repo = world["repo"]
    _commit(repo, {".claude/settings.json": '{"permissions": {"deny": ["Read(.env)"]}}\n',
                   ".cursor/rules/ts.mdc": "---\nglobs: *.ts\n---\nbody\n",
                   "lefthook.yml": "pre-commit:\n  commands: {}\n",
                   "commitlint.config.js": "module.exports = {extends: ['x']}\n",
                   ".claude/agents/reviewer.md": "secret prompt\n",
                   ".husky/_/husky.sh": "internal\n"})
    files = rules.import_body(repo)["files"]
    assert files[".claude/settings.json"].startswith('{"permissions"')
    assert files[".cursor/rules/ts.mdc"].endswith("body\n")
    assert "lefthook.yml" in files and "commitlint.config.js" in files
    assert files[".claude/agents/reviewer.md"] == ""  # listed by name, its text not sent
    assert ".husky/_/husky.sh" not in files
