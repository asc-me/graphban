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
        self.minted, self.issued = [], set()
        self.pack = None  # `/api/playbooks`; None answers 404, as a server with no pack does

    def call(self, method, path, body=None):
        if path == "/api/playbooks":
            if self.pack is None:
                raise Refused(404, "no pack", "")
            return self.pack
        if path == "/api/api-keys":
            self.minted.append(body)
            fresh = f"gb_sk_new{len(self.minted)}"
            self.issued.add(fresh)
            return {"id": f"key_{len(self.minted)}", "plaintext": fresh}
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
                     "headers": {"X-API-Key": "gb_sk_other"}}}}}}, indent=2) + "\n",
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
    real_step = setup_mod.harness_step
    monkeypatch.setattr(setup_mod, "harness_step", lambda url, install=True: real_step(
        url, install, local=True, which=lambda b: "/bin/" + b if b == "claude" else None,
        installer=lambda: (UNIT, []), healthy=lambda port, token: harness_mod.RUNNING,
        prober=lambda name: {"state": "available"}))
    return {"repo": repo, "home": home, "claude": claude, "grok": grok, "server": server}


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
