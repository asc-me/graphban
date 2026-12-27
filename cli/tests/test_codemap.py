"""`gban code map` — build and refresh the code graph (GRPH-1706)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from gban import codemap, config
from gban.cli import main

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True, env={**os.environ, **_ENV})


def _repo(tmp_path: Path) -> Path:
    files = {
        "pkg/src/mypkg/__init__.py": '"""The package."""\n',
        "pkg/src/mypkg/a.py": '"""Module a."""\nfrom mypkg import b\nimport mypkg.c\n',
        "pkg/src/mypkg/b.py": "x = 1\n",
        "pkg/src/mypkg/c.py": "# the c module\n",
        "web/src/a.ts": "import { b } from './b'\nexport const a = b\n",
        "web/src/b.ts": "// the b helper\nexport const b = 1\n",
        "README.md": "# Hello\n",
        "uv.lock": "lock\n",
        "dist-release/x.py": "x = 1\n",
    }
    blobs = {"logo.png": b"\x89PNG\0\0"}
    for name, body in files.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(body.encode("utf-8"))  # bytes: no CRLF or cp1252 on Windows
    for name, data in blobs.items():
        (tmp_path / name).write_bytes(data)
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


class FakeGraph:
    """An in-memory stand-in for the server's get_code_map / describe_code."""

    def __init__(self) -> None:
        self.nodes: dict[str, dict] = {}
        self.edges: set[tuple] = set()
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, tool: str, args: dict) -> dict:
        self.calls.append((tool, args))
        if tool == "get_code_map":
            return {"nodes": list(self.nodes.values())}
        for n in args.get("nodes", []):
            old = self.nodes.get(n["path"], {"path": n["path"], "summary": ""})
            self.nodes[n["path"]] = {**old, **n, "fresh": True,
                                     "revision": args.get("revision", "")}
        for e in args.get("edges", []):
            self.edges.add((e["src"], e["dst"], e["type"]))
        for p in args.get("stale", []):
            if p in self.nodes:
                self.nodes[p]["fresh"] = False
        return {"marked_stale": len(args.get("stale", []))}


def _run(repo: Path, graph: FakeGraph) -> dict:
    built = codemap.build(repo)
    planned = codemap.plan(built, codemap.existing_map(graph))
    codemap.apply(graph, built, planned)
    return planned


def test_fills_graph_at_head_and_skips_binaries(tmp_path):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    _run(repo, graph)
    rev = codemap.head(repo)
    assert set(graph.nodes) == {
        "pkg/src/mypkg/__init__.py", "pkg/src/mypkg/a.py", "pkg/src/mypkg/b.py",
        "pkg/src/mypkg/c.py", "web/src/a.ts", "web/src/b.ts", "README.md"}
    assert all(n["revision"] == rev for n in graph.nodes.values())
    assert graph.nodes["README.md"]["summary"] == "Hello"
    assert graph.nodes["pkg/src/mypkg/a.py"]["summary"] == "Module a."
    assert graph.nodes["web/src/b.ts"]["summary"] == "the b helper"
    assert graph.nodes["README.md"]["content_hash"] == codemap.content_hash("# Hello\n")
    assert not any("prune" in args for _, args in graph.calls)


def test_every_batch_carries_the_producer_marker(tmp_path):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    _run(repo, graph)
    describes = [a for n, a in graph.calls if n == "describe_code"]
    assert describes
    assert all(a.get("producer", "").startswith("gban-codemap/") for a in describes)


def test_python_and_ts_edges(tmp_path):
    graph = FakeGraph()
    _run(_repo(tmp_path), graph)
    assert ("pkg/src/mypkg/a.py", "pkg/src/mypkg/b.py", "imports") in graph.edges
    assert ("pkg/src/mypkg/a.py", "pkg/src/mypkg/c.py", "imports") in graph.edges
    assert ("web/src/a.ts", "web/src/b.ts", "imports") in graph.edges


def test_python_symbols_are_sent_as_owns_edges(tmp_path):
    """GRPH-2514: the graph is file nodes only, so a file's public functions, classes and
    class fields go up as `owns` edges `file -> file::name` for decompose to place names by."""
    repo = _repo(tmp_path)
    (repo / "pkg/src/mypkg/setup.py").write_text(
        '"""Setup."""\n'
        "def resolve_project(client, here: Path, asked: str = \"\", stored: str = \"\""
        ") -> tuple[str, str]:\n    return asked, stored\n\n"
        "def _private():\n    pass\n\n"
        "class _Row:\n    repo_url: str = ''\n\n"
        "class Project:\n    __tablename__ = 'projects'\n"
        "    repo_url: str = ''\n    name = 'x'\n    _hidden = 1\n"
        "    def method(self):\n        pass\n",
        encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "setup")
    graph = FakeGraph()
    _run(repo, graph)
    owns = {dst for src, dst, kind in graph.edges
            if kind == "owns" and src == "pkg/src/mypkg/setup.py"}
    base = "pkg/src/mypkg/setup.py::"
    # GRPH-2817: a private function or class is owned; no private field, and no field of a
    # private class (`_Row.repo_url` would place `repo_url` on this file in decompose).
    assert owns == {base + "resolve_project", base + "_private", base + "_Row",
                    base + "Project", base + "Project.repo_url", base + "Project.name"}, owns
    # Never a node: nothing new to embed.
    assert not any("::" in p for p in graph.nodes)
    # GRPH-2923: a TS file's exported consts are owned the same way.
    assert {(src, dst) for src, dst, kind in graph.edges
            if kind == "owns" and src.endswith(".ts")} == {
        ("web/src/a.ts", "web/src/a.ts::a"), ("web/src/b.ts", "web/src/b.ts::b")}


def test_rerun_keeps_existing_summary_byte_for_byte(tmp_path):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    graph.nodes["README.md"] = {"path": "README.md", "summary": "  hand written — keep  ",
                                "fresh": True}
    planned = _run(repo, graph)
    assert graph.nodes["README.md"]["summary"] == "  hand written — keep  "
    assert planned["kept"] == 1
    again = _run(repo, graph)
    assert again["kept"] == 5 and again["new"] == 0
    assert graph.nodes["README.md"]["summary"] == "  hand written — keep  "


def test_deleted_file_reads_stale_after_run(tmp_path):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    _run(repo, graph)
    _git(repo, "rm", "-q", "web/src/b.ts")
    _git(repo, "commit", "-m", "drop b")
    planned = _run(repo, graph)
    assert planned["gone"] == ["web/src/b.ts"]
    assert graph.nodes["web/src/b.ts"]["fresh"] is False
    assert graph.nodes["web/src/a.ts"]["fresh"] is True


def test_dry_run_writes_nothing_and_prints_counts(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    monkeypatch.setattr(codemap, "mcp_caller", lambda client, project: graph)
    monkeypatch.setenv(config.URL_ENV, "http://example.invalid")
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    code = main(["--project", "p", "code", "map", "--dry-run", "--repo", str(repo)])
    out = capsys.readouterr().out
    assert code == 0
    assert codemap.head(repo) in out
    assert "10 tracked" in out and "7 to describe" in out and "0 existing" in out
    assert "7 new" in out and "0 gone" in out and "6 edges" in out
    assert [t for t, _ in graph.calls] == ["get_code_map"]


def test_directory_and_skipped_nodes_are_not_gone(tmp_path):
    repo = _repo(tmp_path)
    graph = FakeGraph()
    for path, kind in (("pkg/src/mypkg", "module"), ("pkg/src/", "module"),
                       ("uv.lock", "config"), ("logo.png", "file"),
                       ("dist-release/x.py", "file"), ("pkg/old", "module")):
        graph.nodes[path] = {"path": path, "kind": kind, "summary": "hand", "fresh": True}
    planned = _run(repo, graph)
    assert planned["gone"] == ["pkg/old"]
    for path in ("pkg/src/mypkg", "pkg/src/", "uv.lock", "logo.png", "dist-release/x.py"):
        assert graph.nodes[path]["fresh"] is True, path
    assert graph.nodes["pkg/old"]["fresh"] is False


def _n(path, rev, h="sha256:x", fresh=True):
    return {"path": path, "revision": rev, "content_hash": h, "fresh": fresh}


def test_pinned_revision_ignores_directory_and_retired_nodes():
    nodes = [_n("a.py", "R"), _n("b.py", "R"), _n("backend/app", "", h="", fresh=True),
             _n("old.py", "OLD", fresh=False)]
    assert codemap.pinned_revision({"nodes": nodes}) == ("R", "")


def test_pinned_revision_still_none_for_disagreeing_content_nodes():
    pinned, why = codemap.pinned_revision({"nodes": [_n("a.py", "R"), _n("b.py", "S")]})
    assert pinned is None and "mixed" in why


def test_full_plan_restamps_skipped_lockfile_at_target():
    built = {"revision": "T", "paths": ["a.py", "uv.lock", "gone-soon.lock"],
             "texts": {"a.py": "x = 1\n"}, "edges": []}
    existing = {
        "uv.lock": {**_n("uv.lock", "OLD", h="sha256:lock"), "kind": "config", "lang": "toml"},
        "retired.lock": _n("retired.lock", "OLD", fresh=False),
        "deleted.lock": _n("deleted.lock", "OLD"),
        "gone-soon.lock": _n("gone-soon.lock", "OLD", fresh=False),
    }
    planned = codemap.plan(built, existing)
    by = {n["path"]: n for n in planned["nodes"]}
    assert by["uv.lock"] == {"path": "uv.lock", "kind": "config", "lang": "toml",
                             "content_hash": "sha256:lock"}
    assert set(by) == {"a.py", "uv.lock"}
    assert planned["gone"] == ["deleted.lock"]


# --- GRPH-2172: aliases, relative Python imports, .mjs/.cjs, unresolved counts --------------

def _commit(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, body in files.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(body.encode("utf-8"))
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


def _edges(built: dict) -> set[tuple[str, str]]:
    return {(e["src"], e["dst"]) for e in built["edges"]}


def test_tsconfig_paths_alias_resolves_through_extends(tmp_path):
    repo = _commit(tmp_path, {
        "web/tsconfig.base.json": '{\n  // shared\n  "compilerOptions": {"baseUrl": ".",\n'
                                  '    "paths": {"@/*": ["./src/*"], "~lib": ["./src/lib/index.ts"],}}\n}\n',
        "web/tsconfig.json": '{"extends": "./tsconfig.base", "compilerOptions": {"strict": true}}\n',
        "web/src/lib/x.ts": "export const x = 1\n",
        "web/src/lib/index.ts": "export * from './x'\n",
        "web/src/app.tsx": "import { x } from '@/lib/x'\nimport * as l from '~lib'\n"
                           "import React from 'react'\nexport default x\n",
    })
    built = codemap.build(repo)
    edges = _edges(built)
    assert ("web/src/app.tsx", "web/src/lib/x.ts") in edges
    assert ("web/src/app.tsx", "web/src/lib/index.ts") in edges
    assert ("web/src/lib/index.ts", "web/src/lib/x.ts") in edges
    assert built["unresolved"] == {}  # `react` is a bare external package


def test_jsconfig_base_url_and_package_imports_hash_alias(tmp_path):
    repo = _commit(tmp_path, {
        "app/jsconfig.json": '{"compilerOptions": {"baseUrl": "src"}}\n',
        "app/package.json": '{"name": "app", "imports": {"#util/*": {"import": "./src/util/*.js"},'
                            ' "#db": "./src/db.js"}}\n',
        "app/src/util/fmt.js": "export const f = 1\n",
        "app/src/db.js": "export const db = 1\n",
        "app/src/widgets/w.js": "export const w = 1\n",
        "app/src/main.js": "import { f } from '#util/fmt'\nimport { db } from '#db'\n"
                           "import { w } from 'widgets/w'\nimport lodash from 'lodash'\n",
    })
    built = codemap.build(repo)
    edges = _edges(built)
    assert {("app/src/main.js", "app/src/util/fmt.js"), ("app/src/main.js", "app/src/db.js"),
            ("app/src/main.js", "app/src/widgets/w.js")} <= edges
    assert built["unresolved"] == {}


def test_mjs_and_cjs_are_parsed_like_js(tmp_path):
    repo = _commit(tmp_path, {
        "tools/a.mjs": "import { b } from './b.mjs'\nexport const a = b\n",
        "tools/b.mjs": "export const b = 1\n",
        "tools/c.cjs": "const a = require('./a.mjs')\nconst d = require('./d')\n",
        "tools/d.cjs": "module.exports = 1\n",
        "tools/e.ts": "import { a } from './a.js'\n",
        "tools/a.ts": "export const a = 1\n",
    })
    built = codemap.build(repo)
    edges = _edges(built)
    assert ("tools/a.mjs", "tools/b.mjs") in edges
    assert ("tools/c.cjs", "tools/a.mjs") in edges
    assert ("tools/c.cjs", "tools/d.cjs") in edges
    assert ("tools/e.ts", "tools/a.ts") in edges  # TS ESM `.js` specifier names its source


def test_python_relative_imports_resolve_in_the_importing_package(tmp_path):
    repo = _commit(tmp_path, {
        "src/pkg/__init__.py": "VALUE = 1\n",
        "src/pkg/sib.py": "x = 1\n",
        "src/pkg/sub/__init__.py": "",
        "src/pkg/sub/mod.py": "from . import leaf\nfrom .. import sib\nfrom ..sib import x\n"
                              "from .. import VALUE\nfrom ...nowhere import y\n",
        "src/pkg/sub/leaf.py": "from .mod import *\n",
        "src/pkg/other/__init__.py": "from ..sub import mod\n",
    })
    built = codemap.build(repo)
    edges = _edges(built)
    assert ("src/pkg/sub/mod.py", "src/pkg/sub/leaf.py") in edges
    assert ("src/pkg/sub/mod.py", "src/pkg/sib.py") in edges
    assert ("src/pkg/sub/mod.py", "src/pkg/__init__.py") in edges
    assert ("src/pkg/sub/leaf.py", "src/pkg/sub/mod.py") in edges
    assert ("src/pkg/other/__init__.py", "src/pkg/sub/mod.py") in edges
    assert ("src/pkg/other/__init__.py", "src/pkg/sub/__init__.py") in edges
    assert built["unresolved"] == {"src/pkg/sub/mod.py": 1}  # `...nowhere`


def test_unresolved_imports_are_counted_per_file(tmp_path):
    repo = _commit(tmp_path, {
        "web/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}\n',
        "web/src/a.ts": "import { gone } from './gone'\nimport { m } from '@/missing'\n"
                        "import x from '#nope'\nimport r from 'react'\nimport { b } from './b'\n",
        "web/src/b.ts": "export const b = 1\n",
        "pkg/mypkg/__init__.py": "",
        "pkg/mypkg/a.py": "import os\nimport mypkg.absent\nfrom mypkg import a\n",
    })
    built = codemap.build(repo)
    assert built["unresolved"] == {"web/src/a.ts": 3, "pkg/mypkg/a.py": 1}
    assert ("web/src/a.ts", "web/src/b.ts") in _edges(built)
    planned = codemap.plan(built, {})
    assert planned["unresolved"] == built["unresolved"]


def test_alias_heavy_web_tree_gains_its_alias_edges(tmp_path):
    """A small tree shaped like web/: most imports go through `@/`, and every one is an edge."""
    files = {"web/tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./src/*"]}}}\n',
             "web/src/lib/api.ts": "export const api = 1\n",
             "web/src/lib/queries.ts": "import { api } from '@/lib/api'\nexport const q = api\n"}
    for i in range(20):
        files[f"web/src/components/C{i}.tsx"] = (
            "import { api } from '@/lib/api'\nimport { q } from '@/lib/queries'\n"
            f"import {{ x }} from './C{(i + 1) % 20}'\nexport const x = 1\n")
    built = codemap.build(_commit(tmp_path, files))
    alias = {(s, d) for s, d in _edges(built) if d.startswith("web/src/lib/") and "::" not in d}
    assert len(alias) == 41  # 20 * 2 + queries -> api; all were dropped before GRPH-2172
    assert len([e for e in built["edges"] if e["type"] == "imports"]) == 61
    assert built["unresolved"] == {}


def test_since_plan_resolves_aliases_and_counts_unresolved(tmp_path):
    repo = _commit(tmp_path, {
        "web/tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}\n',
        "web/src/lib/x.ts": "export const x = 1\n",
    })
    pinned = codemap.head(repo)
    (repo / "web/src/app.ts").write_bytes(b"import { x } from '@/lib/x'\nimport y from '@/nope'\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "app")
    planned = codemap.plan_since(repo, pinned, codemap.head(repo), {})
    assert {"src": "web/src/app.ts", "dst": "web/src/lib/x.ts", "type": "imports"} in planned["edges"]
    assert planned["unresolved"] == {"web/src/app.ts": 1}


def _go_repo(tmp_path: Path) -> Path:
    import shutil
    src = Path(__file__).parent / "fixtures" / "go"
    dst = tmp_path / "go"
    shutil.copytree(src, dst)
    _git(dst, "init", "-b", "main")
    _git(dst, "config", "core.autocrlf", "false")
    _git(dst, "add", "-A")
    _git(dst, "commit", "-m", "init")
    return dst


def test_go_edges_through_go_mod_and_language_tag(tmp_path):
    graph = FakeGraph()
    repo = _go_repo(tmp_path)
    _run(repo, graph)
    expected = {
        ("cmd/app/main.go", "internal/util/util.go", "imports"),
        ("cmd/app/main.go", "internal/util/name.go", "imports"),
        ("cmd/app/main.go", "pkg/greet/greet.go", "imports"),
        ("pkg/greet/greet.go", "internal/util/util.go", "imports"),
        ("pkg/greet/greet.go", "internal/util/name.go", "imports"),
    }
    assert graph.edges == expected
    for p in ("cmd/app/main.go", "internal/util/util.go", "pkg/greet/greet.go"):
        assert graph.nodes[p]["lang"] == "go"
    # the in-module import of a package that does not exist is counted; stdlib/uuid are not
    assert codemap.build(repo)["unresolved"] == {"cmd/app/main.go": 1}


def test_go_since_plan_resolves_changed_files_through_go_mod(tmp_path):
    # `gban code map --since` reads only the changed files plus go.mod; edges must still reach
    # the unchanged package files it never read.
    repo = _go_repo(tmp_path)
    pinned = codemap.head(repo)
    (repo / "pkg/greet/extra.go").write_bytes(
        b'package greet\n\nimport (\n\t"example.com/demo/internal/util"\n'
        b'\t"example.com/demo/pkg/gone"\n\t"golang.org/x/text"\n)\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "extra")
    planned = codemap.plan_since(repo, pinned, codemap.head(repo), {})
    assert {(e["src"], e["dst"]) for e in planned["edges"]} == {
        ("pkg/greet/extra.go", "internal/util/util.go"),
        ("pkg/greet/extra.go", "internal/util/name.go"),
    }
    assert planned["unresolved"] == {"pkg/greet/extra.go": 1}  # pkg/gone; x/text is external
    assert planned["nodes"][0]["path"] == "pkg/greet/extra.go"
    assert planned["nodes"][0]["lang"] == "go"


def test_go_package_index_is_built_once_per_map(tmp_path, monkeypatch):
    # Resolving each import by scanning every known path is quadratic in repo size (bounced
    # GRPH-2202): the {dir: files} index is built once per build/plan_since, never per import.
    files = {"go.mod": "module example.com/big\n"}
    for i in range(40):
        imports = "".join(f'\t"example.com/big/p{j}"\n' for j in range(40) if j != i)
        files[f"p{i}/a.go"] = f"package p{i}\n\nimport (\n{imports})\n"
        files[f"p{i}/b.go"] = f"package p{i}\n"
    repo = _commit(tmp_path, files)
    calls = []
    real = codemap.go_packages
    monkeypatch.setattr(codemap, "go_packages", lambda known: calls.append(1) or real(known))
    built = codemap.build(repo)
    assert len(calls) == 1
    assert len(built["edges"]) == 40 * 39 * 2 and built["unresolved"] == {}
    calls.clear()
    planned = codemap.plan_since(repo, codemap.head(repo), codemap.head(repo), {},
                                 changes=[("M", f"p{i}/a.go", None) for i in range(40)])
    assert len(calls) == 1
    assert len(planned["edges"]) == 40 * 39 * 2


# --- GRPH-2203: Rust `mod` declarations and `use crate/self/super` paths --------------------

_RUST_FIXTURE = Path(__file__).parent / "fixtures" / "rust"


def _rust_repo(tmp_path: Path) -> Path:
    files = {str(p.relative_to(_RUST_FIXTURE)): p.read_text()
             for p in _RUST_FIXTURE.rglob("*") if p.is_file()}
    return _commit(tmp_path, files)


def test_rust_fixture_produces_exactly_the_in_repo_edges(tmp_path):
    built = codemap.build(_rust_repo(tmp_path))
    assert _edges(built) == {
        ("src/main.rs", "src/config.rs"), ("src/main.rs", "src/net/mod.rs"),
        ("src/main.rs", "src/util/mod.rs"),
        ("src/config.rs", "src/util/strings.rs"), ("src/config.rs", "src/util/math.rs"),
        ("src/net/mod.rs", "src/net/client.rs"), ("src/net/mod.rs", "src/config.rs"),
        ("src/net/client.rs", "src/net/client/helpers.rs"), ("src/net/client.rs", "src/net/mod.rs"),
        ("src/util/mod.rs", "src/util/strings.rs"), ("src/util/mod.rs", "src/util/math.rs"),
    }
    assert built["unresolved"] == {}  # serde, std, tokio: external, no edge and no error


def test_rust_files_are_tagged_with_their_language(tmp_path):
    built = codemap.build(_rust_repo(tmp_path))
    assert codemap.node_for("src/main.rs", built["texts"]["src/main.rs"], False)["lang"] == "rust"


def test_rust_missing_mod_file_is_counted_unresolved(tmp_path):
    repo = _commit(tmp_path, {"Cargo.toml": "[package]\n", "src/lib.rs": "mod ghost;\nuse rand::Rng;\n"})
    built = codemap.build(repo)
    assert built["edges"] == [] and built["unresolved"] == {"src/lib.rs": 1}


# --- GRPH-2205: Ruby `require_relative` and lib-rooted `require` ----------------------------

_RUBY_FIXTURE = Path(__file__).parent / "fixtures" / "ruby"


def _ruby_repo(tmp_path: Path) -> Path:
    files = {str(p.relative_to(_RUBY_FIXTURE)): p.read_text()
             for p in _RUBY_FIXTURE.rglob("*") if p.is_file()}
    return _commit(tmp_path, files)


def test_ruby_fixture_produces_exactly_the_in_repo_edges(tmp_path):
    built = codemap.build(_ruby_repo(tmp_path))
    assert _edges(built) == {
        ("lib/app.rb", "lib/app/config.rb"), ("lib/app.rb", "lib/app/models/user.rb"),
        ("lib/app.rb", "lib/app/version.rb"),
        ("lib/app/config.rb", "lib/app/version.rb"),
        ("lib/app/models/user.rb", "lib/app/config.rb"),
        ("lib/app/models/user.rb", "lib/app/models/base.rb"),
    }
    assert built["unresolved"] == {}  # json, set, yaml, rails: external, no edge and no error


def test_ruby_files_are_tagged_with_their_language(tmp_path):
    built = codemap.build(_ruby_repo(tmp_path))
    assert codemap.node_for("lib/app.rb", built["texts"]["lib/app.rb"], False)["lang"] == "ruby"


def test_ruby_missing_require_relative_is_counted_unresolved(tmp_path):
    repo = _commit(tmp_path, {"a.rb": "require_relative 'ghost'\nrequire 'rake'\n"})
    built = codemap.build(repo)
    assert built["edges"] == [] and built["unresolved"] == {"a.rb": 1}


def _jvm_repo(tmp_path: Path) -> Path:
    src = Path(__file__).parent / "fixtures" / "jvm"
    for f in src.rglob("*"):
        if f.is_file():
            dst = tmp_path / f.relative_to(src)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(f.read_bytes())
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


def test_jvm_fixture_has_every_in_repo_edge_and_no_other(tmp_path):
    graph = FakeGraph()
    _run(_jvm_repo(tmp_path), graph)
    j, k = "app/src/main/java/com/acme/", "app/src/main/kotlin/com/acme/"
    assert {(s, d) for s, d, t in graph.edges if t == "imports"} == {
        (j + "app/Main.java", j + "util/Strings.java"),   # static import and nested type
        (j + "app/Main.java", k + "core/Service.kt"),     # `com.acme.core.*`, used by name
        (k + "core/Service.kt", j + "util/Clock.java"),   # `as` alias
        (k + "core/Service.kt", j + "util/Strings.java"), # `com.acme.util.*`, used by name
        (k + "core/Extra.kt", k + "core/Util.kt"),        # top-level function and class
        (k + "core/Extra.kt", j + "app/Main.java"),       # package comes from the declaration
    }


def test_jvm_files_carry_their_language(tmp_path):
    graph = FakeGraph()
    _run(_jvm_repo(tmp_path), graph)
    langs = {p: n["lang"] for p, n in graph.nodes.items()}
    assert langs["app/src/main/java/com/acme/app/Main.java"] == "java"
    assert langs["app/src/main/kotlin/com/acme/core/Service.kt"] == "kotlin"


def test_jvm_external_import_makes_no_edge_and_no_error(tmp_path):
    built = codemap.build(_jvm_repo(tmp_path))
    main = "app/src/main/java/com/acme/app/Main.java"
    assert not any("org/other" in e["dst"] or "java/util" in e["dst"] for e in built["edges"])
    assert main not in built["unresolved"]


# --- GRPH-2207: C# `using` resolves to files declaring the namespace -------------------------

_DOTNET_FIXTURE = Path(__file__).parent / "fixtures" / "dotnet"


def _dotnet_repo(tmp_path: Path) -> Path:
    files = {str(p.relative_to(_DOTNET_FIXTURE)): p.read_text()
             for p in _DOTNET_FIXTURE.rglob("*") if p.is_file()}
    return _commit(tmp_path, files)


def test_dotnet_fixture_produces_exactly_the_in_repo_edges(tmp_path):
    built = codemap.build(_dotnet_repo(tmp_path))
    assert _edges(built) == {
        ("App/Program.cs", "Lib/Models/User.cs"), ("App/Program.cs", "Lib/Models/Order.cs"),
        ("App/Program.cs", "Lib/Util/Strings.cs"),
        ("Lib/Models/User.cs", "Lib/Util/Strings.cs"),
    }
    assert built["unresolved"] == {}  # System, Newtonsoft.Json: external, no edge and no error


def test_dotnet_files_are_tagged_with_their_language(tmp_path):
    built = codemap.build(_dotnet_repo(tmp_path))
    assert codemap.node_for("App/Program.cs", built["texts"]["App/Program.cs"], False)["lang"] == "csharp"


def test_dotnet_undeclared_namespace_takes_csproj_name(tmp_path):
    repo = _commit(tmp_path, {
        "Lib/Acme.Lib.csproj": "<Project/>", "Lib/Root.cs": "class Root {}\n",
        "App/Main.cs": "using Acme.Lib;\nclass M {}\n"})
    assert _edges(codemap.build(repo)) == {("App/Main.cs", "Lib/Root.cs")}


# --- GRPH-2206: PHP `use` resolved through the PSR-4 map in composer.json -------------------

_PHP_FIXTURE = Path(__file__).parent / "fixtures" / "php"


def _php_repo(tmp_path: Path) -> Path:
    files = {str(p.relative_to(_PHP_FIXTURE)): p.read_text()
             for p in _PHP_FIXTURE.rglob("*") if p.is_file()}
    return _commit(tmp_path, files)


def test_php_fixture_produces_exactly_the_in_repo_edges(tmp_path):
    built = codemap.build(_php_repo(tmp_path))
    assert _edges(built) == {
        ("src/Models/User.php", "src/Support/Str.php"),
        ("src/Models/User.php", "src/Contracts/Jsonable.php"),
        ("src/Models/User.php", "src/Contracts/Arrayable.php"),
        ("src/Models/Base.php", "src/Support/Str.php"),
        ("src/index.php", "src/Support/Str.php"),
        ("src/index.php", "src/Models/User.php"),
    }
    assert built["unresolved"] == {}  # Monolog, Illuminate: external, no edge and no error


def test_php_files_are_tagged_with_their_language(tmp_path):
    built = codemap.build(_php_repo(tmp_path))
    path = "src/Models/User.php"
    assert codemap.node_for(path, built["texts"][path], False)["lang"] == "php"


def test_php_missing_in_repo_class_is_counted_unresolved(tmp_path):
    repo = _commit(tmp_path, {
        "composer.json": '{"autoload": {"psr-4": {"A\\\\": "lib/"}}}',
        "x.php": "<?php\nuse A\\Ghost;\nuse Vendor\\Thing;\n"})
    built = codemap.build(repo)
    assert built["edges"] == [] and built["unresolved"] == {"x.php": 1}


# ── GRPH-3141: what a function calls, and which files read a setting ──────────

_APP = {
    "backend/app/__init__.py": "",
    "backend/app/config.py": (
        "class Settings:\n"
        "    upstream_feedback_url: str = ''\n"
        "    other: int = 1\n"
        "    _hidden: int = 2\n"
        "def get_settings() -> Settings:\n"
        "    return Settings()\n"
        "settings = get_settings()\n"),
    "backend/app/services/__init__.py": "",
    "backend/app/services/upstream.py": (
        "from pathlib import Path\n"
        "from app.config import settings\n"
        "def submit_upstream():\n"
        "    return settings.upstream_feedback_url\n"
        "class Report:\n"
        "    @classmethod\n"
        "    def make(cls):\n"
        "        return cls()\n"),
    "backend/app/mcp_server.py": (
        "from .services import upstream as upstream_svc\n"
        "def _local():\n"
        "    return 1\n"
        "def tool_report_graphban_issue(call):\n"
        "    _local()\n"
        "    return upstream_svc.submit_upstream()\n"),
}


def _typed(built: dict, kind: str) -> set[tuple[str, str]]:
    return {(e["src"], e["dst"]) for e in built["edges"] if e["type"] == kind}


def _app_with(tmp_path: Path, body: str) -> dict:
    return codemap.build(_commit(tmp_path, {**_APP, "backend/app/x.py": body}))


def _from_x(built: dict, kind: str) -> set[tuple[str, str]]:
    return {(s.removeprefix("backend/app/x.py"), d.removeprefix("backend/app/"))
            for s, d in _typed(built, kind) if s.startswith("backend/app/x.py")}


def test_a_handler_calls_the_service_function_through_its_import_alias(tmp_path):
    built = codemap.build(_commit(tmp_path, _APP))
    # The whole set: `_local()` is in the handler's own file, and makes no edge.
    assert _typed(built, "calls") == {
        ("backend/app/mcp_server.py::tool_report_graphban_issue",
         "backend/app/services/upstream.py::submit_upstream")}


def test_a_file_references_the_settings_field_it_reads(tmp_path):
    built = codemap.build(_commit(tmp_path, _APP))
    assert _typed(built, "references") == {
        ("backend/app/services/upstream.py",
         "backend/app/config.py::Settings.upstream_feedback_url")}


def test_calls_follow_every_import_form_to_the_defining_file(tmp_path):
    built = _app_with(tmp_path, (
        "import app.services.upstream\n"
        "import app.services.upstream as up\n"
        "from app.services.upstream import submit_upstream as send, Report\n"
        "from app.mcp_server import upstream_svc\n"
        "def dotted():\n    app.services.upstream.submit_upstream()\n"
        "def aliased():\n    up.submit_upstream()\n"
        "def named():\n    def inner():\n        send()\n    return inner\n"
        "def method():\n    Report.make()\n"
        "async def reexported():\n    upstream_svc.submit_upstream()\n"
        "def inside():\n    from .services import upstream\n    upstream.submit_upstream()\n"))
    sent = "services/upstream.py::submit_upstream"
    assert _from_x(built, "calls") == {
        ("::dotted", sent), ("::aliased", sent), ("::named", sent), ("::reexported", sent),
        ("::inside", sent), ("::method", "services/upstream.py::Report.make")}


def test_a_name_that_is_not_the_import_makes_no_edge(tmp_path):
    built = _app_with(tmp_path, (
        "import json\n"
        "from app.config import settings\n"
        "from app.services import upstream\n"
        "from app.services.upstream import submit_upstream\n"
        "def param(upstream, settings):\n    upstream.submit_upstream()\n    settings.other\n"
        "def local():\n    submit_upstream = print\n    submit_upstream()\n"
        "def outside():\n    json.dumps(1)\n    upstream.Path('x')\n"
        "def writes():\n    settings.other = 2\n    settings._hidden\n    settings.absent\n"))
    assert _from_x(built, "calls") == set()
    assert _from_x(built, "references") == set()


def test_references_read_the_class_an_instance_and_a_typed_call(tmp_path):
    for i, body in enumerate((
            "from app.config import Settings\nx = Settings.other\n",
            "from app import config\nclass K:\n    def m(self):\n        return config.settings.other\n",
            "from app.config import get_settings\nx = get_settings().other\n")):
        root = tmp_path / str(i)
        root.mkdir()
        assert _from_x(_app_with(root, body), "references") == {("", "config.py::Settings.other")}, body


def test_an_import_cycle_ends(tmp_path):
    built = codemap.build(_commit(tmp_path, {
        "p/__init__.py": "", "p/a.py": "from p.b import f\n", "p/b.py": "from p.a import f\n",
        "p/c.py": "from p.a import f\ndef g():\n    f()\n"}))
    assert _typed(built, "calls") == set()


def test_since_plan_sends_calls_and_references_for_a_changed_file(tmp_path):
    repo = _commit(tmp_path, _APP)
    pinned = codemap.head(repo)
    (repo / "backend/app/x.py").write_bytes(
        b"from app.config import settings\nfrom app.services import upstream\n"
        b"def go():\n    return upstream.submit_upstream(settings.other)\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "x")
    planned = codemap.plan_since(repo, pinned, codemap.head(repo), {})
    # config.py and upstream.py did not change, and are read to say what the names are.
    assert _typed(planned, "calls") == {
        ("backend/app/x.py::go", "backend/app/services/upstream.py::submit_upstream")}
    assert _typed(planned, "references") == {
        ("backend/app/x.py", "backend/app/config.py::Settings.other")}
