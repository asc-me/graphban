"""`gban adopt` writes one manifest before it changes anything (GRPH-P123, GRPH-2413).

The failure these tests exist for: `gban setup` wrote to about ten places and kept a scatter of
`.bak-<stamp>` copies with no index of what it had changed. A repo that cannot be put back is a
trial nobody can risk, so the manifest is the precondition, not a report: if it cannot be
written, nothing else is.
"""
from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest

from gban import adopt, cli as cli_mod, config, doctor as doctor_mod, harness as harness_mod
from gban import codemap_service, playbooks, setup as setup_mod
from gban.client import Refused

URL = "http://gb.invalid"
OTHER = "/somewhere/else/repo"


class Server:
    """Mints a key and answers `get_context` for the keys it issued, as test_setup's does."""

    def __init__(self):
        self.minted, self.issued, self.by_id, self.key_project = [], set(), {}, {}
        self.revoked, self.deleted, self.projects = [], [], {"core"}
        self.archived = []  # each project archived, in order (GRPH-2500)
        self.listing = [{"id": "core", "name": "Core", "repo_url": None}]  # GET /api/projects
        self.rules = [{"id": "R1", "title": "Two agents per change",
                       "summary": "A builder never\n  signs off its own work.",
                       "enforcement": "observe"}]
        self.pack = None  # `/api/playbooks`; None answers 404, as a server with no pack does
        self.writes = []  # every server-state change, in order (GRPH-2416)
        self.recommendation = {
            "run_id": 3, "commit": "abc123def4567", "level": {
                "profile": "standard", "title": "Standard",
                "held": [{"rule_id": "review.sabotage_required"}],
                "missing": [{"rule_id": "merge.done_predicates"}], "keep_current": []},
            "tightenings": [{"rule_id": "review.tests_broken", "kind": "library",
                             "params": {"min_tests_failed": 1}}],
            "kept_outside": [{"path": ".pre-commit-config.yaml", "lines": "1-4",
                              "label": "ruff on commit", "bucket": "external"}]}
        self.trial = {"level": "standard", "observing": ["merge.done_predicates",
                                                         "review.sabotage_required"],
                      "applied": ["merge.done_predicates", "review.sabotage_required"],
                      "custom_rules": [], "left": []}
        self.previews = []  # each preview's body: a preview is a read, never a write
        self.preview_refusal = None  # a `Refused` the preview raises, as the scan would
        self.now = None  # the real run's `expect`, when it differs from the preview's
        self.governed = None  # GRPH-2439: the preview's `governed`/`in_force`/`would`

    def call(self, method, path, body=None):
        # `/api/projects` and its rule routes, for any project id (GRPH-2435).
        if method == "GET" and path == "/api/projects":
            return [dict(p) for p in self.listing if not p.get("archived_at")]
        if method == "GET" and path == "/api/projects?include_archived=true":
            return [dict(p) for p in self.listing]
        if method == "POST" and path.startswith("/api/projects/") and \
                path.rsplit("/", 1)[1] in ("archive", "unarchive"):
            pid, act = path.split("/")[3], path.rsplit("/", 1)[1]
            self.writes.append((f"{act}-project", pid))
            if act == "archive":
                self.archived.append(pid)
            for p in self.listing:
                if p["id"] == pid:
                    p["archived_at"] = "2026-12-14T00:00:00Z" if act == "archive" else None
            return {"id": pid}
        if method == "POST" and path == "/api/projects":
            pid = setup_mod.slug(body["name"])
            self.writes.append(("create-project", body))
            self.listing.append({"id": pid, "name": body["name"], "repo_url": None})
            self.projects.add(pid)
            return {"id": pid, "name": body["name"]}
        if method == "PATCH" and path.startswith("/api/projects/"):
            pid = path.rsplit("/", 1)[1]
            self.writes.append(("patch-project", pid, body))
            for p in self.listing:
                if p["id"] == pid:
                    p.update(body)
            return {"id": pid, **body}
        if path.startswith("/api/projects/") and "/rules/" in path:
            path = "/api/projects/core/rules/" + path.split("/rules/", 1)[1]
        if path == "/api/playbooks":
            if self.pack is None:
                raise Refused(404, "no pack", "")
            return self.pack
        if method == "GET" and path == "/api/api-keys":
            return [{"prefix": key[:10], "unowned": False, "revoked": False}
                    for key in sorted(self.issued)]
        if path == "/api/api-keys" and method == "POST":
            self.minted.append(body)
            fresh = f"gb_sk_new{len(self.minted)}"
            self.issued.add(fresh)
            self.key_project[fresh] = body.get("project_id") or "core"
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
            self.writes.append(("delete-project", path.rsplit("/", 1)[1]))
            return {}
        if method == "GET" and path.startswith("/api/rules?project_id="):
            return {"version": "x", "rules": self.rules}
        if method == "POST" and path == "/api/projects/core/rules/import-runs/preview":
            # Writes nothing (GRPH-2438): not appended to `writes`.
            self.previews.append(body)
            if self.preview_refusal is not None:
                raise self.preview_refusal
            rec = {**self.recommendation, "run_id": None, "previewed": True}
            return {**rec, "expect": adopt.expect_of(rec),
                    **(self.governed or {"governed": False, "in_force": [], "would": []})}
        if method == "POST" and path == "/api/projects/core/rules/import-runs/scan":
            self.writes.append(("import", body))
            return {"id": 9, "commit": body["commit"], "findings": [], "sources_unread": []}
        if method == "POST" and path == "/api/projects/core/rules/adopt-trial":
            self.writes.append(("adopt-trial", body))
            if self.now is not None and body.get("expect") != self.now:
                return {"applied": False, "drift": True, "previewed": body.get("expect"),
                        "now": self.now, "level": self.now["profile"]}
            return self.trial
        raise AssertionError(f"unexpected {method} {path}")


def _context(server):
    def call(self, method, path, body=None):
        if self.api_key not in server.issued:
            raise Refused(401, "invalid api key", "")
        pid = server.key_project.get(self.api_key, "core")
        ctx = {"project_id": pid, "writable_projects": [pid], "key_project_id": pid,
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
    # The code map service, on a launchd box, installed by the adopt; its uninstall recorded.
    real_codemap = setup_mod.codemap_step
    monkeypatch.setattr(setup_mod, "codemap_step", lambda url, project, repo, install=True:
                        real_codemap(url, project, repo, install, kind="launchd",
                                     installer=lambda plan, key: [],
                                     present=lambda sid, kind: False))
    codemap_removed = []
    monkeypatch.setattr(codemap_service, "uninstall",
                        lambda sid, kind="": codemap_removed.append(sid) or [sid])
    # The pack: reached, nothing to write (a server with no pack, as Server answers).
    monkeypatch.setattr(playbooks, "poll", lambda url, repo, **kw: {
        "polled": True, "note": "no pack on this server"})
    return {"repo": repo, "home": home, "claude": claude, "grok": grok, "server": server,
            "uninstalled": uninstalled, "codemap_removed": codemap_removed}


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
    sid = codemap_service.service_id(repo)
    assert m["services"] == [
        {"name": "harness bridge", "unit": str(UNIT)},
        {"name": "code map service",
         "unit": str(codemap_service.unit_paths(sid, "launchd")[0])}]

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
    return cli_mod.main(["--json", "--server", URL, "adopt", "--undo", "--apply", *extra])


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
    # The code map service by its bare id, not the unit's label-prefixed stem.
    assert world["codemap_removed"] == [codemap_service.service_id(world["repo"])]
    assert server.revoked == ["key_1"] and "gb_sk_new1" not in server.issued
    with pytest.raises(Refused):
        setup_mod.Client(URL, api_key="gb_sk_new1").call("POST", "/api/mcp", {})
    # The project, its rules and history stay on the server.
    assert server.projects == {"core"} and server.deleted == []
    assert out["project"] == {"id": "core", "server": URL, "created": False, "archived": False}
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
    # The code map service, removed on the first run, is asked again: a no-op once gone.
    assert {"name": "harness bridge", "removed": [str(UNIT)]} in out["services_removed"]
    assert out["manifest_removed"] is True
    assert _tree(repo, home) == before
    assert adopt.current(repo) is None


def test_a_partial_undo_prints_what_remains_and_how_to_finish(world, capsys, monkeypatch):
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(world["repo"])
    capsys.readouterr()
    monkeypatch.setattr(harness_mod, "uninstall",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("busy")))

    assert cli_mod.main(["--server", URL, "adopt", "--undo", "--apply"]) == 1

    out = capsys.readouterr().out
    assert "did not finish" in out and "FAILED service harness bridge" in out
    assert f"manifest kept: {path.parent}" in out and "gban adopt --undo  # again" in out


def test_a_failed_project_archive_keeps_the_manifest(world, capsys, monkeypatch):
    repo, server = world["repo"], world["server"]
    assert _adopt("--apply") == 0
    [path] = adopt.manifests(repo)
    capsys.readouterr()
    real = server.call

    def call(method, path_, body=None):
        if method == "POST" and path_.endswith("/archive"):
            raise Refused(503, "server busy", "")
        return real(method, path_, body)
    monkeypatch.setattr(server, "call", call)

    assert _undo("--delete-project", "--yes") == 1

    out = json.loads(capsys.readouterr().out)
    assert [f["step"] for f in out["failed"]] == ["archive project"]
    assert out["project"]["archived"] is False and path.is_file()

    monkeypatch.setattr(server, "call", real)
    assert _undo("--delete-project", "--yes") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"]["archived"] is True and out["manifest_removed"] is True
    assert server.archived == ["core"] and server.deleted == [] and not path.parent.exists()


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
    assert [s["name"] for s in json.loads(path.read_text(encoding="utf-8"))["services"]] \
        == ["code map service"]

    assert _undo() == 0
    assert world["uninstalled"] == []


def test_delete_project_archives_only_after_confirmation(world, capsys, monkeypatch):
    repo, server = world["repo"], world["server"]
    assert _adopt("--apply") == 0
    capsys.readouterr()
    adopted = _tree(repo, world["home"])
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert _undo("--delete-project") != 0
    assert "--yes" in capsys.readouterr().err
    assert server.archived == [] and server.revoked == []
    assert _tree(repo, world["home"]) == adopted, "an unconfirmed undo changed something"

    assert _undo("--delete-project", "--yes") == 0
    out = json.loads(capsys.readouterr().out)
    assert server.archived == ["core"] and out["project"]["archived"] is True
    assert server.deleted == []


def test_delete_project_takes_the_typed_name_at_a_terminal(world, capsys, monkeypatch):
    server = world["server"]
    assert _adopt("--apply") == 0
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "nope")
    assert _undo("--delete-project") != 0
    assert server.archived == []
    monkeypatch.setattr("builtins.input", lambda prompt="": "core")
    assert _undo("--delete-project") == 0
    assert server.archived == ["core"] and server.deleted == []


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
    # GRPH-2686: Grok's gbfleet entry is the one directory-resolved form for every repo, so
    # repo B's adopt wrote the same value repo A's did and nothing marks it changed. Known
    # limit: undoing A removes the shared entry (no reference count across manifests).
    assert "--repo" not in after_b and str(repo_b) not in after_b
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

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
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
    text = capsys.readouterr().out
    assert "unknown: the server's pack could not be read" in text
    assert text.index("Needs attention:") < text.index("unknown: the server's pack") < (
        text.index("Details:"))
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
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


# ---- GRPH-2416: the plan, and the apply in order ---------------------------------------------
#
# The failure these exist for: a trial that changes something it did not show first, or that
# blocks somebody's work on day one. The plan must touch nothing — repo, home, services or
# server — and name everything; the apply must end with every rule it applied observing.

def test_the_plan_changes_nothing_anywhere_and_names_every_item(world, capsys):
    repo, server = world["repo"], world["server"]
    before = _tree(repo, world["home"])

    assert _adopt() == 0

    out = json.loads(capsys.readouterr().out)
    plan = out["plan"]
    assert _tree(repo, world["home"]) == before
    assert server.minted == [] and server.writes == [], "the plan changed server state"
    assert world["uninstalled"] == [] and not adopt.manifests(repo)
    states = {f["path"]: f["state"] for f in plan["repo_files"]}
    assert states[".gitignore"] == "edited" and states[".claude/settings.local.json"] == "edited"
    assert states[".graphban/playbooks.json"] == "new"
    assert {e["config"] for e in plan["home_entries"]} >= {str(world["claude"])}
    assert [s["name"] for s in plan["services"]] == ["supervisor", "harness bridge",
                                                     "code map service"]
    assert plan["recommendation"]["level"]["profile"] == "standard"
    # The level comes from the preview (GRPH-2438), which ships the scan's own body.
    assert len(server.previews) == 1 and "commit" in server.previews[0]
    assert any(".pre-commit-config.yaml:1-4: ruff on commit" in o for o in plan["outside"])
    assert plan["steps"] == list(adopt.STEPS)

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    human = capsys.readouterr().out
    for want in (".gitignore  (edited)", ".graphban/playbooks.json  (new)",
                 "code map service: ", "level: Standard previewed at abc123def456",
                 "review.sabotage_required (the repo holds it)",
                 "merge.done_predicates (new to the repo)",
                 "tightening: review.tests_broken", "all applied observing",
                 "stays outside Graphban:", "uv tool uninstall graphban-fleet",
                 "ruff on commit (external, stays where it is)",
                 "manifest, gitignore, setup, playbook pack, services, rules import, level"):
        assert want in human, want
    assert _tree(repo, world["home"]) == before


def test_apply_runs_the_steps_in_order_and_ends_with_every_rule_observing(world, capsys,
                                                                          monkeypatch):
    order = []
    real_run, real_codemap = setup_mod.run, setup_mod.codemap_step
    real_poll, real_call = playbooks.poll, world["server"].call
    monkeypatch.setattr(setup_mod, "run", lambda *a, **k: order.append(
        ("setup", k.get("supervise"))) or real_run(*a, **k))
    monkeypatch.setattr(playbooks, "poll", lambda *a, **k: order.append(
        ("playbook pack", None)) or real_poll(*a, **k))
    monkeypatch.setattr(setup_mod, "codemap_step", lambda *a, **k: order.append(
        ("services", None)) or real_codemap(*a, **k))
    monkeypatch.setattr(world["server"], "call", lambda m, p, b=None: (
        order.append((p.rsplit("/", 1)[-1], None)) if m == "POST" and "/rules/" in p else None)
        or real_call(m, p, b))

    assert _adopt("--apply") == 0

    out = json.loads(capsys.readouterr().out)
    assert order == [("preview", None), ("setup", False), ("playbook pack", None),
                     ("services", None), ("scan", None), ("adopt-trial", None)]
    assert out["done"] == list(adopt.STEPS)
    assert out["import_run"] == 9
    # The trial is told what was previewed: the profile and each tightening (GRPH-2438).
    assert world["server"].writes[1] == ("adopt-trial", {"run_id": 9, "expect": {
        "profile": "standard",
        "tightenings": [{"rule_id": "review.tests_broken", "params": {"min_tests_failed": 1}}]}})
    assert out["rules"]["observing"] == out["rules"]["applied"]
    rules_line = next(l for l in out["lines"] if l["name"] == "rules")
    assert "2 rules observing" in rules_line["detail"]
    assert "blocks a claim, a review or a merge" in rules_line["detail"]


@pytest.mark.parametrize("step,break_it", [
    ("playbook pack", lambda w, mp: mp.setattr(playbooks, "poll", lambda *a, **k: {
        "polled": False, "failed": True, "note": "could not poll /health: refused"})),
    ("rules import", lambda w, mp: mp.setattr(cli_mod.rules_mod, "import_body", lambda repo: (
        _ for _ in ()).throw(cli_mod.rules_mod.Unreadable("git show failed")))),
    ("level", lambda w, mp: setattr(w["server"], "trial", None) or mp.setattr(
        w["server"], "call", (lambda real: lambda m, p, b=None: (_ for _ in ()).throw(
            Refused(422, "a rule refused", "")) if p.endswith("/adopt-trial") else real(m, p, b))(
            w["server"].call))),
])
def test_a_failing_step_stops_the_apply_names_it_and_says_undo(world, capsys, monkeypatch,
                                                               step, break_it):
    break_it(world, monkeypatch)

    code = _adopt("--apply")

    captured = capsys.readouterr()
    assert code == 1
    assert f"stopped at step `{step}`" in captured.err and "gban adopt --undo" in captured.err
    out = json.loads(captured.out)
    assert out["stopped_at"] == step and out["undo"] == "gban adopt --undo"
    assert out["done"] == list(adopt.STEPS[:adopt.STEPS.index(step)])
    [path] = adopt.manifests(world["repo"])
    m = json.loads(path.read_text(encoding="utf-8"))
    assert m["state"] == "stopped" and m["stopped_at"]["step"] == step
    if step != "level":
        assert not any(w[0] == "adopt-trial" for w in world["server"].writes)


def test_no_install_installs_no_service(world, capsys, monkeypatch):
    assert _adopt("--apply", "--no-install") == 0
    [path] = adopt.manifests(world["repo"])
    assert json.loads(path.read_text(encoding="utf-8"))["services"] == []


# ---- a repo no project matches: the adopt creates one (GRPH-2435) -------------------------------


def _adopt_unnamed(*extra: str) -> int:
    """`gban adopt` as a person runs it in a fresh repo: no --project, no stored default."""
    return cli_mod.main(["--json", "--server", URL, "adopt", "--no-report", *extra])


@pytest.fixture()
def fresh(world, monkeypatch):
    """A server with no projects, and a checkout with an origin remote."""
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    _git(world["repo"], "remote", "add", "origin", "git@github.com:Acme/Repo.git")
    world["server"].listing = []
    world["server"].projects = set()
    return world


def test_the_plan_names_the_project_it_will_create_and_changes_nothing(fresh, capsys):
    repo, server = fresh["repo"], fresh["server"]
    before = _tree(repo, fresh["home"])

    code = _adopt_unnamed()

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["applied"] is False and out["project"] is None
    assert out["plan"]["project"] == {"action": "create", "name": "repo",
                                      "repo_url": "github.com/acme/repo"}
    assert out["plan"]["steps"][:3] == ["manifest", "project", "gitignore"]
    assert server.writes == [] and server.listing == [] and server.minted == []
    assert _tree(repo, fresh["home"]) == before


def test_the_human_plan_says_create(fresh, capsys):
    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0
    text = capsys.readouterr().out
    assert "project: create repo (repo_url github.com/acme/repo)" in text


def test_apply_creates_the_project_first_and_the_manifest_records_it(fresh, capsys):
    repo, server = fresh["repo"], fresh["server"]

    code = _adopt_unnamed("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["project"] == "repo" and out["project_created"] is True
    assert out["done"][:3] == ["manifest", "project", "gitignore"]
    # Created, then given the remote, before the credential is minted — and minted in it.
    assert server.writes[0] == ("create-project", {"name": "repo"})
    assert server.writes[1] == ("patch-project", "repo", {"repo_url": "github.com/acme/repo"})
    assert [k["project_id"] for k in server.minted] == ["repo"]
    assert server.listing == [{"id": "repo", "name": "repo", "repo_url": "github.com/acme/repo"}]
    [path] = adopt.manifests(repo)
    m = json.loads(path.read_text())
    assert m["project"] == "repo" and m["state"] == "applied"
    assert m["project_created"]["id"] == "repo"
    assert m["project_created"]["repo_url"] == "github.com/acme/repo"


def test_without_a_remote_the_created_project_has_no_repo_url(fresh, capsys):
    _git(fresh["repo"], "remote", "remove", "origin")
    assert _adopt_unnamed("--apply") == 0, capsys.readouterr()
    assert [w[0] for w in fresh["server"].writes].count("patch-project") == 0
    assert fresh["server"].writes[0] == ("create-project", {"name": "repo"})


def test_a_project_matching_the_remote_or_name_is_used_and_nothing_is_created(fresh, capsys):
    server = fresh["server"]
    server.listing = [{"id": "core", "name": "Core", "repo_url": "github.com/acme/repo"}]
    server.projects = {"core"}

    code = _adopt_unnamed("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["project"] == "core" and out["project_created"] is False
    assert not [w for w in server.writes if w[0] == "create-project"]
    m = json.loads(adopt.manifests(fresh["repo"])[0].read_text())
    assert m["project"] == "core" and m["project_created"] is None


@pytest.mark.parametrize("listing", [
    [{"id": "a", "name": "A", "repo_url": "github.com/acme/repo"},
     {"id": "b", "name": "B", "repo_url": "github.com/acme/repo"}],
    [{"id": "repo", "name": "x", "repo_url": None},
     {"id": "y", "name": "Repo", "repo_url": None}],
])
def test_several_matches_are_still_refused_and_nothing_is_created(fresh, capsys, listing):
    fresh["server"].listing = listing
    before = _tree(fresh["repo"])

    code = _adopt_unnamed("--apply")

    assert code == cli_mod.EXIT_REFUSED
    assert "matches several projects" in capsys.readouterr().err
    assert fresh["server"].writes == [] and _tree(fresh["repo"]) == before


def test_undo_keeps_a_created_project_and_delete_project_archives_it(fresh, capsys):
    server = fresh["server"]
    assert _adopt_unnamed("--apply") == 0
    capsys.readouterr()

    assert _adopt_unnamed("--undo", "--apply") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"] == {"id": "repo", "server": URL, "created": True, "archived": False}
    assert "repo" in server.projects and server.deleted == []

    assert _adopt_unnamed("--apply") == 0
    capsys.readouterr()
    assert _adopt_unnamed("--undo", "--apply", "--delete-project", "--yes") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"]["archived"] is True and server.archived == ["repo"]
    assert server.deleted == []


# ---- undo archives, a re-adopt unarchives (GRPH-2500) ----------------------------------------
#
# The failure these exist for: `--undo --delete-project` deleted the project, which freed its id
# and tag, so the next project made on the box was issued the same tag and `TAG-1` named two
# different items.


def _calls(server, monkeypatch) -> list:
    seen, real = [], server.call

    def call(method, path, body=None):
        seen.append((method, path))
        return real(method, path, body)
    monkeypatch.setattr(server, "call", call)
    return seen


def test_undo_delete_project_archives_and_never_calls_delete(fresh, capsys, monkeypatch):
    server = fresh["server"]
    assert _adopt_unnamed("--apply") == 0
    capsys.readouterr()
    seen = _calls(server, monkeypatch)

    assert _adopt_unnamed("--undo", "--apply", "--delete-project", "--yes") == 0

    out = json.loads(capsys.readouterr().out)
    assert out["project"] == {"id": "repo", "server": URL, "created": True, "archived": True}
    assert ("POST", "/api/projects/repo/archive") in seen
    assert not any(m == "DELETE" and p.startswith("/api/projects/") for m, p in seen), seen
    [row] = [p for p in server.listing if p["id"] == "repo"]
    assert row["archived_at"] and "repo" in server.projects


def test_adopt_after_an_archiving_undo_plans_unarchive_and_apply_brings_it_back(
        fresh, capsys, monkeypatch):
    server = fresh["server"]
    assert _adopt_unnamed("--apply") == 0
    assert _adopt_unnamed("--undo", "--apply", "--delete-project", "--yes") == 0
    capsys.readouterr()
    before = [dict(p) for p in server.listing]
    writes = len(server.writes)

    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0  # the plan, in words
    assert "project: unarchive repo" in capsys.readouterr().out
    assert _adopt_unnamed() == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["plan"]["project"]["action"] == "unarchive"
    assert plan["plan"]["project"]["id"] == "repo" and plan["project"] == "repo"
    assert server.writes[writes:] == [] and server.listing == before  # the plan changed nothing

    assert _adopt_unnamed("--apply") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project"] == "repo" and out["project_unarchived"] is True
    assert out["project_created"] is False and out["done"][:2] == ["manifest", "project"]
    assert ("unarchive-project", "repo") in server.writes
    assert not any(w[0] == "create-project" for w in server.writes[writes:])
    assert [p["id"] for p in server.listing] == [p["id"] for p in before]  # no new project
    [row] = [p for p in server.listing if p["id"] == "repo"]
    assert not row.get("archived_at")


def test_a_live_match_wins_over_an_archived_one(fresh, capsys):
    server = fresh["server"]
    server.listing += [{"id": "repo", "name": "repo", "repo_url": None,
                        "archived_at": "2026-12-01T00:00:00Z"},
                       {"id": "repo-live", "name": "Repo", "repo_url": None}]

    assert _adopt_unnamed() == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["project"] == "repo-live" and plan["plan"]["project"]["action"] == "use"


# ---- the plan previews the import; the apply applies only what was previewed (GRPH-2438) -------
#
# The failure these exist for: a plan that says "none" when the server refused to answer, and an
# apply that applies rules nobody was shown because the repo changed in between.

def test_a_refused_preview_prints_unknown_with_the_servers_reason_and_the_rest_of_the_plan(
        world, capsys):
    world["server"].preview_refusal = Refused(403, "read-only access to this project's project")

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert text.index("Needs attention:") < text.index(
        "rules: unknown — read-only access to this project's project") < text.index("Details:")

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0

    human = capsys.readouterr().out
    assert "rules: unknown — read-only access to this project's project" in human
    assert "level: none" not in human
    for want in (".gitignore  (edited)", "stays outside Graphban:",
                 "manifest, gitignore, setup, playbook pack, services, rules import, level"):
        assert want in human, want
    assert world["server"].writes == []


def test_the_plan_for_a_project_it_will_create_says_previewed_once_it_exists(fresh, capsys):
    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0
    human = capsys.readouterr().out
    assert "rules: previewed once the project exists" in human
    assert fresh["server"].previews == []  # nothing to preview against yet


def _drift(server):
    server.now = {"profile": "exploratory", "tightenings": []}


def test_apply_on_drift_exits_0_keeps_every_step_and_names_both_levels(world, capsys):
    _drift(world["server"])

    code = _adopt("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["done"] == list(adopt.STEPS)
    assert out["rules"]["drift"] is True and out["rules"]["applied"] is False
    line = next(l for l in out["lines"] if l["name"] == "rules")["detail"]
    assert "previewed level standard + review.tests_broken" in line
    assert "now level exploratory" in line
    assert "import run 9 on the web Rules page" in line
    [path] = adopt.manifests(world["repo"])
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "applied"


def test_apply_on_drift_prints_both_levels_to_a_person(world, capsys):
    _drift(world["server"])
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--apply",
                         "--no-report"]) == 0
    human = capsys.readouterr().out
    assert "previewed level standard" in human and "now level exploratory" in human
    assert "web Rules page" in human


def test_a_project_the_adopt_created_stays_created_on_drift(fresh, capsys):
    _drift(fresh["server"])

    code = _adopt_unnamed("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["project_created"] is True and out["rules"]["drift"] is True
    assert ("delete-project", "repo") not in fresh["server"].writes
    [path] = adopt.manifests(fresh["repo"])
    assert json.loads(path.read_text())["project_created"]["id"] == "repo"


def test_a_failed_preview_applies_no_level_and_the_adopt_completes(world, capsys):
    world["server"].preview_refusal = Refused(503, "the server is busy")

    code = _adopt("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert not any(w[0] == "adopt-trial" for w in world["server"].writes)
    assert out["rules"]["skipped"] is True
    line = next(l for l in out["lines"] if l["name"] == "rules")["detail"]
    assert "the preview failed: the server is busy" in line


# ---- GRPH-2439: a governed project's rules are never changed by a trial --------------------------
#
# The failure: an owner adopting their clone of a governed project loosens it for the team. The
# plan says so up front, with the count and what the trial would have set; the apply reports it.

WOULD = [{"rule_id": "review.sabotage_required",
          "now": {"on": True, "params": {"min_effort": 2}, "state": "active"},
          "trial": {"on": True, "state": "observing", "params": {"min_effort": 5}}},
         {"rule_id": "merge.done_predicates", "now": {"on": False, "params": None,
                                                      "state": "active"},
          "trial": {"on": True, "state": "observing"}}]


def _govern(server):
    server.governed = {"governed": True, "in_force": ["review.sabotage_required"],
                       "would": WOULD}
    server.trial = {"applied": False, "governed": True, "drift": False,
                    "in_force": ["review.sabotage_required"], "would": WOULD,
                    "level": "standard", "observing": [], "custom_rules": []}


def test_the_plan_says_up_front_the_project_has_rules_in_force(world, capsys):
    _govern(world["server"])

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0

    human = capsys.readouterr().out.splitlines()
    up_front = next(i for i, l in enumerate(human) if "already has rules in force" in l)
    assert up_front < next(i for i, l in enumerate(human) if "repo files" in l)
    assert "(1 rule: review.sabotage_required)" in human[up_front]
    assert "the adopt will not change them" in human[up_front]
    text = "\n".join(human)
    assert "It would have set:" in text
    assert ("review.sabotage_required: on, active {'min_effort': 2} -> on, observing "
            "{'min_effort': 5}") in text
    assert "merge.done_predicates: off -> on, observing" in text
    assert "all applied observing" not in text
    assert world["server"].writes == []


def test_apply_on_a_governed_project_completes_and_reports_what_it_would_have_set(world,
                                                                                  capsys):
    _govern(world["server"])

    code = _adopt("--apply")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["done"] == list(adopt.STEPS)
    assert out["rules"]["governed"] is True and out["rules"]["applied"] is False
    line = next(l for l in out["lines"] if l["name"] == "rules")
    assert line["status"] == doctor_mod.PASS
    assert "already has rules in force (1 rule" in line["detail"]
    assert "the adopt did not change them" in line["detail"]
    assert "review.sabotage_required: on, active" in line["detail"]


def test_a_project_with_no_rules_in_force_plans_as_before(world, capsys):
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    human = capsys.readouterr().out
    assert "rules in force" not in human and "all applied observing" in human


# ---- plan output (GRPH-2442) --------------------------------------------------------------------
#
# The failure these exist for: a plan of one line per skill file (32 lines for 16 skills) that
# buries the project, how it was matched, and a Grok entry it takes from another repo.

def _skill_lines(text: str) -> list[str]:
    return [l for l in text.splitlines() if "/SKILL.md" in l]


def test_the_plan_prints_one_line_for_the_skills_and_verbose_every_file(world, capsys):
    repo = world["repo"]
    slugs = setup_mod.shipped_slugs()
    assert slugs, "no shipped skills to summarise"
    mine = repo / setup_mod.SKILL_DEST_DIRS[0] / slugs[0] / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine\n", encoding="utf-8")
    n = len(slugs) * len(setup_mod.SKILL_DEST_DIRS)

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert _skill_lines(text) == []
    want = (f"{len(slugs)} skills in .claude/skills and .agents/skills "
            f"({n} files: 1 edited, {n - 1} new)")
    # The default plan counts files by group; the skills line itself is the verbose plan's.
    assert "Repository: " in text and "Nothing is written until --apply" in text
    assert want not in text and len(text.splitlines()) <= 25

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report",
                         "--verbose"]) == 0
    text = capsys.readouterr().out
    assert len(_skill_lines(text)) == n
    assert f"{mine.relative_to(repo).as_posix()}  (edited)" in text
    assert " skills in " not in text

    assert _adopt() == 0
    plan = json.loads(capsys.readouterr().out)["plan"]
    assert plan["skills"] == {"count": len(slugs), "folders": list(setup_mod.SKILL_DEST_DIRS),
                              "files": n, "edited": 1, "new": n - 1}
    # Every field the JSON had stays: each skill file is still a repo file.
    assert sum(1 for f in plan["repo_files"] if f["skill"]) == n
    assert all({"path", "state"} <= set(f) for f in plan["repo_files"])


def test_the_first_lines_name_the_server_the_project_and_how_it_matched(world, capsys):
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    lines = capsys.readouterr().out.split("Details:\n")[1].splitlines()
    assert lines[0].strip() == f"server: {URL}"
    assert lines[1].strip() == "project: core — named"

    assert _adopt() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["server"] == URL and out["project_how"] == "named"


def test_the_verbose_plan_ends_with_the_apply_as_its_next_step(world, capsys):
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "Next:", f"  gban adopt --server {URL} --project core --no-report --apply"
                 "  # make these changes"]


def test_a_matched_or_created_project_says_how(fresh, capsys):
    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0
    lines = capsys.readouterr().out.split("Details:\n")[1].splitlines()
    assert lines[0].strip() == f"server: {URL}"
    assert lines[1].strip().startswith("project: create repo (repo_url github.com/acme/repo) — will be created")

    fresh["server"].listing = [{"id": "core", "name": "Core",
                                "repo_url": "github.com/acme/repo"}]
    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0
    lines = capsys.readouterr().out.split("Details:\n")[1].splitlines()
    assert lines[1].strip() == "project: core — matched the git remote 'github.com/acme/repo'"


def test_a_grok_entry_another_repo_uses_is_named(world, capsys):
    want = ("replaces the entry elsewhere uses (" + OTHER + "); that repo's Grok will point "
            "here until it is re-adopted")
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert text.count(want) == 1, text
    assert text.index("Needs attention:") < text.index(want) < text.index("Details:")
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    text = capsys.readouterr().out
    assert text.count(want) == 1, text

    assert _adopt() == 0
    entries = json.loads(capsys.readouterr().out)["plan"]["home_entries"]
    grok = [e for e in entries if e["config"] == str(world["grok"])]
    fleet = [e for e in grok if e["key"][-1] == setup_mod.FLEET_SERVER]
    assert fleet and fleet[0]["replaces"] == {"repo": OTHER, "project": "elsewhere"}
    assert all(e["replaces"] is None for e in entries if e["config"] == str(world["claude"]))


def test_a_grok_entry_for_this_repo_is_not_a_clash(world, capsys):
    world["grok"].write_text('[mcp_servers.gbfleet]\ncommand = "gbfleet"\n'
                             f'args = ["mcp", "--repo", "{world["repo"]}", "--project", "core"]\n',
                             encoding="utf-8")
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    assert "replaces the entry" not in capsys.readouterr().out


# ---- `gban adopt --all`: every checkout here, one manifest per repo (GRPH-2502) ---------------
#
# The failure these exist for: several repos meant `cd` + `gban adopt` + confirm once per repo,
# and the only multi-repo path (`gban setup --auto`) kept no manifest and had no undo.


def _all(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "adopt", "--all", "--no-report", *extra])


def _checkout(path: Path, remote: str | None = None) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "-c", "user.email=t@e.invalid", "-c", "user.name=T",
         "commit", "--allow-empty", "-qm", "init")
    if remote:
        _git(path, "remote", "add", "origin", remote)
    return path


@pytest.fixture()
def several(world, monkeypatch):
    """A parent holding three checkouts: `alpha` matches project `core` by remote, `beta`
    matches nothing, `gamma` is already adopted. Machine-wide steps are counted."""
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    parent = world["repo"].parent / "box" / "work"  # no git checkout beside it
    alpha = _checkout(parent / "alpha", "git@github.com:Acme/Alpha.git")
    beta = _checkout(parent / "beta", "git@github.com:Acme/Beta.git")
    gamma = _checkout(parent / "gamma")
    old = gamma / adopt.ROOT / "20261201T000000Z"
    old.mkdir(parents=True)
    (old / adopt.MANIFEST).write_text(json.dumps({"state": "applied"}), encoding="utf-8")
    server = world["server"]
    server.listing = [{"id": "core", "name": "Core", "repo_url": "github.com/acme/alpha"}]
    server.projects = {"core"}
    counts = {"supervisor": 0, "harness": 0}
    real_sup, real_harness = setup_mod.supervisor, setup_mod.harness_step

    def sup(install):
        counts["supervisor"] += 1
        return real_sup(install)

    def harness(url, install=True):
        counts["harness"] += 1
        return real_harness(url, install)
    monkeypatch.setattr(setup_mod, "supervisor", sup)
    monkeypatch.setattr(setup_mod, "harness_step", harness)
    monkeypatch.chdir(parent)
    return {**world, "parent": parent, "alpha": alpha, "beta": beta, "gamma": gamma,
            "counts": counts}


def _claude_entries(claude: Path) -> set[str]:
    data = json.loads(claude.read_text())
    return {k for k, v in (data.get("projects") or {}).items() if v.get("mcpServers")}


def test_all_plans_one_row_per_checkout_and_writes_nothing(several, capsys):
    server, claude = several["server"], several["claude"]
    before = _tree(several["parent"], several["home"])
    config_before = _tree(Path(str(config.home()))) if Path(str(config.home())).exists() else {}

    code = _all()

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["applied"] is False
    rows = {Path(r["path"]).name: r for r in out["rows"]}
    assert set(rows) == {"alpha", "beta", "gamma"}
    assert rows["alpha"]["action"] == "use" and rows["alpha"]["project"] == "core"
    assert rows["beta"]["action"] == "create" and rows["beta"]["project"] == "beta"
    assert rows["beta"]["repo_url"] == "github.com/acme/beta"
    assert rows["gamma"]["action"] == "skipped" and "already adopted" in rows["gamma"]["reason"]
    # Nothing written: no manifest, no config, no project created.
    assert server.writes == [] and server.minted == [] and server.listing == [
        {"id": "core", "name": "Core", "repo_url": "github.com/acme/alpha"}]
    assert adopt.manifests(several["alpha"]) == [] and adopt.manifests(several["beta"]) == []
    assert _tree(several["parent"], several["home"]) == before
    after_config = _tree(Path(str(config.home()))) if Path(str(config.home())).exists() else {}
    assert after_config == config_before
    assert several["counts"] == {"supervisor": 0, "harness": 0}


def test_all_human_plan_names_each_row(several, capsys):
    assert cli_mod.main(["--server", URL, "adopt", "--all", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert "dry run, nothing written" in text
    assert "use core" in text and "create project beta" in text and "skipped" in text


def test_all_apply_adopts_each_with_its_own_manifest_and_machine_steps_once(several, capsys):
    server, alpha, beta, gamma = (several[k] for k in ("server", "alpha", "beta", "gamma"))
    gamma_before = _tree(gamma)

    code = _all("--apply", "--yes")

    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert out["adopted"] == 2 and out["of"] == 2 and out["failed"] == []
    [ma] = adopt.manifests(alpha)
    [mb] = adopt.manifests(beta)
    assert ma.parent.parent == alpha / adopt.ROOT and mb.parent.parent == beta / adopt.ROOT
    assert json.loads(ma.read_text())["project"] == "core"
    assert json.loads(mb.read_text())["project"] == "beta"
    assert [w for w in server.writes if w[0] == "create-project"] == [
        ("create-project", {"name": "beta"})]
    assert sorted(k["project_id"] for k in server.minted) == ["beta", "core"]
    assert _tree(gamma) == gamma_before
    assert several["counts"] == {"supervisor": 1, "harness": 1}
    assert {str(alpha), str(beta)} <= _claude_entries(several["claude"])


def test_undo_in_one_repo_reverses_only_that_repo(several, capsys, monkeypatch):
    alpha, beta, claude = several["alpha"], several["beta"], several["claude"]
    assert _all("--apply", "--yes") == 0, capsys.readouterr()
    capsys.readouterr()
    [mb] = adopt.manifests(beta)
    beta_manifest = mb.read_bytes()

    monkeypatch.chdir(alpha)
    assert cli_mod.main(["--json", "--server", URL, "adopt", "--undo", "--apply"]) == 0
    capsys.readouterr()

    assert adopt.current(alpha) is None
    assert adopt.current(beta) == mb and mb.read_bytes() == beta_manifest
    entries = _claude_entries(claude)
    assert str(beta) in entries and str(alpha) not in entries


def test_one_failing_checkout_is_named_and_the_other_is_still_adopted(several, capsys,
                                                                      monkeypatch):
    server = several["server"]
    real = server.call

    def call(method, path, body=None):
        if method == "POST" and path == "/api/projects":
            raise Refused(403, "you may not create projects", "")
        return real(method, path, body)
    monkeypatch.setattr(server, "call", call)

    code = _all("--apply", "--yes")

    out = json.loads(capsys.readouterr().out)
    assert code != 0
    assert out["adopted"] == 1 and out["of"] == 2
    assert out["failed"] == [str(several["beta"])]
    rows = {Path(r["path"]).name: r for r in out["rows"]}
    assert rows["alpha"]["adopted"] is True
    assert rows["beta"]["adopted"] is False and "may not create" in rows["beta"]["error"]
    assert adopt.current(several["alpha"]) is not None


def test_all_human_summary_says_n_of_m_and_names_the_failure(several, capsys, monkeypatch):
    server = several["server"]
    real = server.call
    monkeypatch.setattr(server, "call", lambda m, p, b=None: (
        (_ for _ in ()).throw(Refused(403, "no creating", "")) if (m, p) == (
            "POST", "/api/projects") else real(m, p, b)))
    assert cli_mod.main(["--server", URL, "adopt", "--all", "--apply", "--yes",
                         "--no-report"]) != 0
    text = capsys.readouterr().out
    assert "1 of 2 adopted" in text and str(several["beta"]) in text


def test_all_refuses_undo_and_project(several, capsys):
    assert _all("--undo") == cli_mod.EXIT_REFUSED
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--all"]) == \
        cli_mod.EXIT_REFUSED


def test_a_single_adopt_names_adopt_all_when_an_unadopted_sibling_exists(world, capsys):
    _checkout(world["repo"].parent / "sibling")
    assert _adopt("--apply") == 0
    out = json.loads(capsys.readouterr().out)
    assert "gban adopt --all" in out["next"] and out["next"].strip().startswith("1 more")


def test_a_single_adopt_says_nothing_of_adopt_all_without_a_sibling(world, capsys):
    assert _adopt("--apply") == 0
    text = capsys.readouterr().out
    assert "adopt --all" not in text
    assert "next" not in json.loads(text)


# ---- GRPH-2689: gban adopt --project P in an unmatched repository ----------------------------------------

@pytest.fixture()
def unmatched(world, monkeypatch):
    """Project `core` owns github.com/acme/web; this checkout is github.com/acme/api."""
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    _git(world["repo"], "remote", "add", "origin", "git@github.com:Acme/API.git")
    world["server"].listing = [{"id": "core", "name": "Core", "repo_url": "github.com/acme/web",
                                "repos": ["github.com/acme/web"]}]
    return world


def _adopt_core(*extra: str) -> int:
    return cli_mod.main(["--json", "--server", URL, "--project", "core", "adopt",
                         "--no-report", *extra])


def test_the_plan_says_add_to_project_and_writes_nothing(unmatched, capsys):
    assert _adopt_core() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["project"] == {"action": "add_repo", "id": "core", "how": "named",
                                      "repo_url": "github.com/acme/api"}
    assert out["plan"]["steps"][:3] == ["manifest", "project", "gitignore"]
    assert unmatched["server"].writes == []


def test_the_human_plan_names_add_to_project(unmatched, capsys):
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report", "--verbose"]) == 0
    assert "add to project core" in capsys.readouterr().out


def test_apply_appends_the_repository_creates_no_project_and_undo_removes_it(unmatched, capsys):
    """THE ACCEPTANCE. Sabotage: skip `setup_mod.add_repo` in `_adopt_apply` and the listing
    never gains github.com/acme/api — this fails; skip the `unlink` step in `adopt.undo` and
    the repository stays listed after `--undo`."""
    repo, server = unmatched["repo"], unmatched["server"]
    assert _adopt_core("--apply") == 0, capsys.readouterr()
    out = json.loads(capsys.readouterr().out)
    assert out["project"] == "core" and out["project_created"] is False
    assert out["repo_added"] == "github.com/acme/api"
    assert not [w for w in server.writes if w[0] == "create-project"]
    assert ("patch-project", "core", {"repos": ["github.com/acme/web", "github.com/acme/api"]}) \
        in server.writes
    m = json.loads(adopt.manifests(repo)[0].read_text())
    assert m["repo_added"]["repo_url"] == "github.com/acme/api"

    assert cli_mod.main(["--json", "adopt", "--undo", "--apply"]) == 0
    undone = json.loads(capsys.readouterr().out)
    assert undone["repo_removed"] == {"project": "core", "repo_url": "github.com/acme/api"}
    assert server.listing[0]["repos"] == ["github.com/acme/web"]


def test_adding_is_idempotent_when_the_project_already_lists_it(unmatched, capsys):
    server = unmatched["server"]
    server.listing[0]["repos"] = ["github.com/acme/web", "github.com/acme/api"]
    assert _adopt_core() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["project"]["action"] == "use"


def test_a_remote_another_project_lists_is_not_added_to_the_named_one(unmatched, capsys):
    server = unmatched["server"]
    server.listing.append({"id": "api", "name": "API", "repo_url": "github.com/acme/api",
                           "repos": ["github.com/acme/api"]})
    assert _adopt_core() == 0
    assert json.loads(capsys.readouterr().out)["plan"]["project"]["action"] == "use"


def test_an_unmatched_adopt_with_no_project_named_offers_to_join_one(unmatched, capsys, monkeypatch):
    unmatched["server"].listing[0]["name"] = "Something Else"
    unmatched["server"].listing[0]["id"] = "core"
    monkeypatch.chdir(unmatched["repo"])
    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--verbose"]) == 0
    text = capsys.readouterr().out
    assert "project: create repo" in text
    assert "could join instead, named with --project: core" in text


# ---- `--project` by tag, and a value naming nothing (GRPH-3047) ---------------------------------

@pytest.mark.parametrize("typed", ["CORE", "core", "Core"])
def test_a_named_tag_plans_onto_the_project_it_names_by_id_and_tag(world, capsys, typed):
    world["server"].listing = [{"id": "core", "name": "Core", "tag": "CORE", "repo_url": None}]

    code = cli_mod.main(["--server", URL, "--project", typed, "adopt", "--no-report", "--verbose"])

    assert code == 0
    out = capsys.readouterr().out
    assert "onto core (CORE) at" in out
    assert "project: core (CORE) — named" in out
    assert world["server"].writes == []


def test_a_named_value_matching_no_project_is_refused_before_any_plan(world, capsys):
    """It used to print a normal dry run "onto nonsense-xyz"."""
    world["server"].listing = [{"id": "core", "name": "Core", "tag": "CORE", "repo_url": None}]

    code = cli_mod.main(["--json", "--server", URL, "--project", "nonsense-xyz", "adopt",
                         "--no-report"])

    assert code == cli_mod.EXIT_REFUSED
    got = capsys.readouterr()
    assert got.out == "", "a plan was printed for a project that does not exist"
    assert "'nonsense-xyz'" in got.err and "core (CORE)" in got.err
    assert world["server"].writes == []
    assert adopt.current(world["repo"]) is None


# ---- GRPH-3094: the default plan is short and says which project -----------------------------


def test_the_default_plan_is_at_most_25_lines_names_the_project_and_verbose_lists_files(
        fresh, capsys):
    # A repository with no problems: a pack the server serves, and no home entry of another
    # repo's to take over.
    fresh["grok"].unlink()
    fresh["server"].pack = {"git_sha": "abc", "files": []}
    assert cli_mod.main(["--server", URL, "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    lines = text.splitlines()
    assert len(lines) <= 25 and "Needs attention:" not in text
    assert "a new project" in lines[0] and "will be created" in lines[0]
    for group in ("Repository:", "Home config:", "Services:", "Next:"):
        assert any(l.lstrip().startswith(group) for l in lines), group
    assert "/SKILL.md" not in text
    # Next is the run order: look first if wanted, then apply. Nothing follows the apply.
    after = [l.strip() for l in lines[lines.index("Next:") + 1:]]
    assert [l.split("  # ")[1] for l in after] == [
        "step 1 of 2; optional: list every file it will change",
        "step 2 of 2; make these changes"]
    assert "--verbose" in after[0] and "--apply" in after[1]

    # The printed --verbose command, run as printed, lists every file.
    assert cli_mod.main(_printed(text, "--verbose")) == 0
    verbose = capsys.readouterr().out
    assert ".gitignore" in verbose and "/SKILL.md" in verbose


# ---- GRPH-3100: the 25-line limit covers the whole plan; problems are never cut to fit --------

PLAN_LINES = 25


def _plan_text(capsys, *extra: str) -> str:
    """The plan as a person reads it: `gban adopt` with no --json, through `cli.main`."""
    capsys.readouterr()
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report",
                         *extra]) == 0
    return capsys.readouterr().out


def test_a_large_repository_does_not_make_the_default_plan_longer(world, capsys):
    """Each list that grows with the repository is a count in the default plan: the files the
    adopt writes, the pack paths left as they are, the repo's own config, what stays outside."""
    repo, server = world["repo"], world["server"]
    server.pack = {"git_sha": "abc", "files": []}
    small = _plan_text(capsys).splitlines()

    n = 40
    own = {f".cursor/rules/own{i:02}.mdc": f"---\nalwaysApply: true\n---\nmine {i}\n"
           for i in range(n)}
    _commit(repo, own)
    server.pack = {"git_sha": "abc", "files": [
        {"kind": "loop", "path": rel, "body": "pack rule\n"} for rel in own]}
    server.recommendation["kept_outside"] = [
        {"path": f"docs/guide{i:02}.md", "lines": "1-4", "label": f"guidance {i}",
         "bucket": "guidance"} for i in range(n)]

    text = _plan_text(capsys)
    lines = text.splitlines()
    assert _adopt() == 0
    plan = json.loads(capsys.readouterr().out)["plan"]
    # The repository really is large: each of these lists alone is longer than the limit.
    assert len(plan["repo_files"]) > PLAN_LINES and len(plan["kept"]) == n
    assert len(plan["detected"]) >= n and len(plan["outside"]) >= n
    assert len(lines) <= PLAN_LINES, text
    assert len(lines) == len(small), "a larger repository made the default plan longer"
    # Counted, not listed.
    new = sum(1 for f in plan["repo_files"] if f["state"] == "new")
    assert any(l.strip().startswith(
        f"Repository: {len(plan['repo_files'])} files ({new} new, "
        f"{len(plan['repo_files']) - new} edited)") and f"{n} of yours left as they are" in l
        for l in lines), text
    assert f"  Stays outside Graphban: {len(plan['outside'])} items" in lines
    assert "own00.mdc" not in text and "docs/guide00.md" not in text
    # --verbose is where each one is listed, and it is not held to the limit.
    verbose = _plan_text(capsys, "--verbose")
    assert len(verbose.splitlines()) > PLAN_LINES
    assert ".cursor/rules/own00.mdc  kept: yours" in verbose and "docs/guide00.md" in verbose


def test_problems_are_never_cut_to_fit_so_a_plan_with_many_runs_over(world, capsys):
    repo = world["repo"]
    world["server"].pack = {"git_sha": "abc", "files": []}
    (repo / ".cursor" / "rules").mkdir(parents=True)
    drafts = [f".cursor/rules/draft{i:02}.mdc" for i in range(30)]
    for rel in drafts:
        (repo / rel).write_text("---\nglobs: *.ts\n---\n", encoding="utf-8")

    text = _plan_text(capsys)

    lines = text.splitlines()
    assert len(lines) > PLAN_LINES
    attention = text[text.index("Needs attention:"):text.index("Details:")]
    for rel in drafts:
        assert f"{rel} is in the working tree only" in attention, rel
    assert attention.count("commit it before --apply") == len(drafts)
    # The problem that was there before the thirty is still printed too.
    assert "replaces the entry" in attention
    # Only the problems run over: the details and the commands stay the short summary.
    rest = lines[lines.index("Details:"):]
    assert len(rest) <= 12, rest


def test_a_server_url_with_shell_characters_prints_as_one_quoted_command(world, capsys):
    """Building the plan used to stop on LayoutError: the `&` inside the quoted URL was read
    as shell syntax."""
    url = "http://h/?a=1&b=2;c=3"
    capsys.readouterr()
    assert cli_mod.main(["--server", url, "--project", "core", "adopt", "--no-report"]) == 0
    lines = capsys.readouterr().out.splitlines()
    apply = f"  gban adopt --server '{url}' --project core --no-report --apply  # "
    assert [l for l in lines if l.startswith(apply)], lines[-3:]


def test_an_adopt_that_fails_after_the_project_is_created_names_the_step_and_the_commands(
        fresh, capsys, monkeypatch):
    monkeypatch.setattr(cli_mod.rules_mod, "import_body", lambda repo: (
        _ for _ in ()).throw(cli_mod.rules_mod.Unreadable("git show failed")))

    assert cli_mod.main(["--server", URL, "adopt", "--no-report", "--apply"]) == 1

    err = capsys.readouterr().err
    assert err.splitlines()[0].startswith("gban adopt stopped at step `rules import`")
    assert "Already done: " in err and "project" in err
    assert "gban adopt --undo" in err
    # "Adopt again" is this run's own command, so it reaches the same server the same way.
    again = cli_mod._parser().parse_args(_printed(err, "--apply"))
    assert again.server == URL and again.no_report and again.project is None


# ---- GRPH-3094: a printed command does what the plan said -------------------------------------

def _printed(text: str, flag: str) -> list[str]:
    """The arguments of the one printed `gban adopt` line carrying `flag`, split as a shell
    splits the line it is copied from (the words after `#` are a comment)."""
    found = [shlex.split(l, comments=True) for l in text.splitlines()
             if l.strip().startswith("gban adopt")]
    found = [words for words in found if flag in words]
    assert len(found) == 1, text
    return found[0][1:]


def test_the_printed_apply_for_a_named_project_joins_that_project(unmatched, capsys):
    """THE BOUNCE. `gban --project core adopt` planned "added to core" and printed `gban adopt
    --apply`, which makes a NEW project. Sabotage: drop `--project` from `_adopt_command` and
    the printed command creates project `repo` — this fails."""
    server = unmatched["server"]
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert "project core will be used, and this repository added to it" in text.splitlines()[0]

    apply = _printed(text, "--apply")
    parsed = cli_mod._parser().parse_args(apply)
    assert parsed.command == "adopt" and parsed.apply and not parsed.verbose
    assert (parsed.project, parsed.server, parsed.no_report) == ("core", URL, True)

    # --verbose, as printed, is the same plan in full: the same project, nothing written.
    assert cli_mod.main(_printed(text, "--verbose")) == 0
    assert "add to project core" in capsys.readouterr().out
    assert server.writes == []

    # And --apply, as printed, does what the plan said.
    assert cli_mod.main(apply) == 0, capsys.readouterr()
    assert not [w for w in server.writes if w[0] == "create-project"]
    assert ("patch-project", "core", {"repos": ["github.com/acme/web", "github.com/acme/api"]}) \
        in server.writes
    assert json.loads(adopt.manifests(unmatched["repo"])[0].read_text())["project"] == "core"


def test_the_printed_apply_keeps_the_scope_so_home_config_stays_untouched(world, capsys):
    """`--scope project` plans no home-config entry; the printed `--apply` used to leave the
    scope off, so the default (user) scope edited home config. Sabotage: drop `--scope` from
    `_adopt_command` and `~/.claude.json` changes — this fails."""
    home = _tree(world["home"])
    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report",
                         "--scope", "project"]) == 0
    text = capsys.readouterr().out
    assert "Home config: 0 entries" in text

    apply = _printed(text, "--apply")
    parsed = cli_mod._parser().parse_args(apply)
    assert parsed.scope == "project" and parsed.project == "core" and parsed.apply
    assert cli_mod._parser().parse_args(_printed(text, "--verbose")).scope == "project"

    assert cli_mod.main(apply) == 0, capsys.readouterr()
    assert adopt.current(world["repo"]) is not None
    assert _tree(world["home"]) == home


def test_a_printed_command_carries_each_option_that_decides_the_plan_and_only_those():
    typed = ["adopt", "--server", "http://box.test/a b", "--project", "core", "--scope",
             "project", "--no-install", "--no-permissions", "--no-report", "--json", "--yes",
             "--verbose"]
    args = cli_mod._parser().parse_args(typed)

    cmd = cli_mod._adopt_command(args, "--apply")

    again = cli_mod._parser().parse_args(shlex.split(cmd)[1:])
    for dest in ("server", "project", "scope", "no_install", "no_permissions", "no_report"):
        assert getattr(again, dest) == getattr(args, dest), dest
    # One run's own: the JSON form, the yes to every question, the long plan.
    assert again.apply and not (again.as_json or again.yes or again.verbose)
    # Nothing typed, nothing carried: the default scope is not spelled out.
    bare = cli_mod._parser().parse_args(["adopt", "--scope", "user"])
    assert cli_mod._adopt_command(bare, "--apply") == "gban adopt --apply"


def test_a_project_from_the_environment_is_not_written_into_the_command(world, capsys,
                                                                        monkeypatch):
    """`$GRAPHBAN_PROJECT` is still set when the printed command runs, so it resolves there."""
    monkeypatch.setenv(config.PROJECT_ENV, "core")
    assert cli_mod.main(["--server", URL, "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    assert "project core will be used" in text.splitlines()[0]
    assert "--project" not in _printed(text, "--apply")


def test_another_project_to_join_is_said_before_the_details_with_its_own_plan(unmatched, capsys):
    """Joining another project is a different plan, not a step to run after the apply."""
    unmatched["server"].listing[0]["name"] = "Something Else"
    assert cli_mod.main(["--server", URL, "adopt", "--no-report"]) == 0
    text = capsys.readouterr().out
    lines = text.splitlines()
    assert "a new project repo will be created" in lines[0]
    said = next(i for i, l in enumerate(lines) if "could join an existing project instead: core"
                in l)
    assert lines.index("Needs attention:") < said < lines.index("Details:")
    other = shlex.split(lines[said + 1], comments=True)
    assert other == ["gban", "adopt", "--server", URL, "--project", "core", "--no-report"]
    # Next stays the two steps of THIS plan.
    assert len(lines[lines.index("Next:") + 1:]) == 2 and "--project" not in _printed(
        text, "--apply")

    # The other plan, as printed, is onto core — and its own --apply names core too.
    assert cli_mod.main(other[1:]) == 0
    joined = capsys.readouterr().out
    assert "project core will be used, and this repository added to it" in joined
    assert "core" == cli_mod._parser().parse_args(_printed(joined, "--apply")).project
    assert unmatched["server"].writes == []


def test_a_stopped_adopt_onto_a_named_project_says_adopt_again_onto_it(unmatched, capsys,
                                                                       monkeypatch):
    monkeypatch.setattr(cli_mod.rules_mod, "import_body", lambda repo: (
        _ for _ in ()).throw(cli_mod.rules_mod.Unreadable("git show failed")))

    assert cli_mod.main(["--server", URL, "--project", "core", "adopt", "--no-report",
                         "--scope", "project", "--apply"]) == 1

    again = cli_mod._parser().parse_args(_printed(capsys.readouterr().err, "--apply"))
    assert (again.project, again.scope, again.server) == ("core", "project", URL)
