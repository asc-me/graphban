"""GRPH-2923: TS/JS files own their top-level names, and the map says which languages have none."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from test_codemap import FakeGraph, _commit, _git, _run
from test_codemap_since import PinnedGraph, _origin

from gban import codemap, config, ts_symbols
from gban import codemap_service as svc
from gban.cli import main

A_TSX = """import { useState } from "react"

export function Foo() {
  const [n] = useState(0)
  return <p className="x">Don't {n > 1 ? <b>{`${n} {`}</b> : "}"} stop</p>
}

function Bar() {
  return <Foo />
}

export const useBaz = () => {
  return 1
}
"""


def _owned(built: dict, path: str) -> set[str]:
    return {e["dst"] for e in built["edges"] if e["type"] == "owns" and e["src"] == path}


def _names(text: str, path: str = "a.tsx") -> list[tuple[str, int, int]] | None:
    return ts_symbols.ranges(path, text)


def test_a_tsx_file_owns_its_functions_and_exported_consts(tmp_path):
    repo = _commit(tmp_path, {"a.tsx": A_TSX})
    assert _owned(codemap.build(repo), "a.tsx") == {"a.tsx::Foo", "a.tsx::Bar", "a.tsx::useBaz"}
    graph = FakeGraph()
    _run(repo, graph)
    assert ("a.tsx", "a.tsx::Bar", "owns") in graph.edges
    assert not any("::" in p for p in graph.nodes)


def test_the_incremental_plan_posts_them_too(tmp_path):
    repo = _commit(tmp_path, {"a.tsx": "export const x = 1\n"})
    old = codemap.head(repo)
    (repo / "a.tsx").write_text(A_TSX, encoding="utf-8")
    _git(repo, "commit", "-am", "two")
    planned = codemap.plan_since(repo, old, codemap.head(repo), {}, restamp=False)
    assert _owned(planned, "a.tsx") == {"a.tsx::Foo", "a.tsx::Bar", "a.tsx::useBaz"}


@pytest.mark.parametrize("broken", [
    A_TSX.replace("export const useBaz = () => {", "export const useBaz = () => {{"),
    A_TSX.replace("</p>", "</q>"),
    A_TSX.replace('from "react"', 'from "react'),
])
def test_a_tsx_file_that_does_not_parse_owns_nothing_and_raises_nothing(tmp_path, broken):
    built = codemap.build(_commit(tmp_path, {"a.tsx": broken, "b.tsx": A_TSX}))
    assert _owned(built, "a.tsx") == set()
    assert len(_owned(built, "b.tsx")) == 3
    assert codemap.symbol_counts(built["texts"], built["edges"]) == {"typescript": [1, 1]}


@pytest.mark.parametrize(("text", "want"), [
    ("export default async function Foo<T extends { a: 1 }>(x: T): Promise<{ b: 2 }> {\n}\n",
     [("Foo", 1, 2)]),
    ("export abstract class A<T = {}> extends B<{ c: 1 }> implements C {\n  m() {}\n}\n",
     [("A", 1, 3)]),
    # Overloads, with and without `;`. Each signature is the function's own line.
    ("function f(a: 1): void\nfunction f(a: 2): void;\nfunction f(a) {\n}\n",
     [("f", 2, 2), ("f", 3, 4)]),
    # A signature with no body must not take the next declaration's.
    ("declare function f(): void\ninterface I {\n  a: 1\n}\n", []),
    ("export const A: Record<string, {\n  a: 1\n}> = {\n}\nlet z = 1\n", [("A", 1, 4)]),
    # No semicolon: the const ends where the newline ends it.
    ("export const a = b\n  .c()\n  || d\nfoo()\n", [("a", 1, 3)]),
    ("export const a = x as Map<b, c>\nimport y from 'y'\n", [("a", 1, 1)]),
    # Not named: two names, a pattern, an unexported const, let, a type, an enum.
    ("export const a = 1, b = 2\nexport const { c } = d\nconst e = 1\nexport let f = 1\n"
     "export type T = { g: 1 }\nexport const enum H { i }\n", []),
    ("export const r = /[/'\"`{]/g.test(s) ? a / b / c : 1\nexport class K {}\n",
     [("r", 1, 1), ("K", 2, 2)]),
    ("const s = `a${ { b: `}` }.b }`\nfunction g() {}\n", [("g", 2, 2)]),
    ("#!/usr/bin/env node\nfunction g() {}\n", [("g", 2, 2)]),
    ("export const id = <T,>(x: T) => x\nexport function h() {}\n", [("id", 1, 1), ("h", 2, 2)]),
    ("", []),
])
def test_what_is_named_and_where_it_ends(text, want):
    assert _names(text) == want


def test_a_type_assertion_in_a_ts_file_is_not_an_element():
    text = "export const a = <Foo>b\nfunction g() {}\n"
    assert _names(text, "a.ts") == [("a", 1, 1), ("g", 2, 2)]
    assert _names(text, "a.tsx") is None


def test_the_fleet_ships_the_same_scanner():
    """Neither package can import the other. A copy that drifts would measure one name and
    place another."""
    ours = Path(ts_symbols.__file__).read_text(encoding="utf-8")
    fleet = Path(__file__).resolve().parents[2] / "fleet/src/gbfleet/ts_symbols.py"
    assert fleet.read_text(encoding="utf-8") == ours


def test_the_status_counts_typescript_files_with_and_without_symbols(tmp_path):
    work = _origin(tmp_path)
    for name, body in {"a.tsx": A_TSX, "b.ts": "export const b = 1\n", "c.ts": "import './b'\n",
                       "d.go": "package d\nfunc D() {}\n"}.items():
        (work / name).write_text(body, encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "web")
    _git(work, "push", "origin", "main")
    _git(work, "fetch", "origin")
    sid, graph = svc.service_id(work.resolve()), PinnedGraph()
    full = svc.record_run(sid, work, graph, (3, 0), datetime(2026, 1, 1, 10, 0))
    assert full["mode"] == "full"
    ts_with, ts_without = full["symbols"]["typescript"]
    owners = {src for src, _dst, kind in graph.edges if kind == "owns"}
    ts_files = {p for p in graph.nodes if p.endswith((".ts", ".tsx"))}
    assert (ts_with, ts_without) == (len(ts_files & owners), len(ts_files - owners))
    assert ts_with >= 2 and ts_without >= 1
    # A language nothing reads symbols from is named, not left out.
    assert full["symbols"]["go"] == [0, 1]
    want = f"typescript {ts_with} files with, {ts_without} without"
    line = next(ln for ln in svc.status_lines(work, "systemd") if ln.startswith("symbols by"))
    assert want in line and "go 0 files with, 1 without" in line
    assert full["sha"][:12] in line
    # An hourly run has no total of its own; the last full count stays, at its own sha.
    svc.record_run(sid, work, graph, (3, 0), datetime(2026, 1, 1, 11, 0))
    assert line in svc.status_lines(work, "systemd")


def test_a_log_with_no_count_says_not_counted(tmp_path):
    work = _origin(tmp_path)
    svc.append_log(svc.service_id(work.resolve()), {
        "outcome": "ok", "mode": "full", "sha": codemap.head(work), "at": "x", "ts": 0})
    assert any("not counted yet" in ln for ln in svc.status_lines(work, "systemd"))


def test_the_command_prints_the_count(tmp_path, monkeypatch, capsys):
    repo = _commit(tmp_path, {"a.tsx": A_TSX, "c.ts": "import './b'\n"})
    monkeypatch.setattr(codemap, "mcp_caller", lambda client, project: FakeGraph())
    monkeypatch.setenv(config.URL_ENV, "http://example.invalid")
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    assert main(["--project", "p", "code", "map", "--dry-run", "--repo", str(repo)]) == 0
    assert "typescript 1 files with, 1 without" in capsys.readouterr().out


@pytest.fixture(autouse=True)
def _home(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("GRAPHBAN_HOME", str(home / ".graphban"))
