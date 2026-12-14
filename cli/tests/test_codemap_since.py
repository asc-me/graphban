"""`gban code map --since` — incremental refresh (GRPH-1820)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gban import codemap, config
from gban.cli import main
from test_codemap import FakeGraph, _git, _repo


class PinnedGraph(FakeGraph):
    """FakeGraph that answers like the server: get_code_map reports the pinned revision, the
    pin read (`code_map_pin`) judges the live nodes only, and `describe_code(advance_from=)`
    re-stamps every live node still at that revision (GRPH-2177)."""

    def __call__(self, tool, args):
        if tool == codemap.PIN_TOOL:
            self.calls.append((tool, args))
            live = [n for n in self.nodes.values() if n.get("fresh", True)
                    and (n.get("content_hash") or "") and "::" not in n["path"]]
            revs = {n.get("revision", "") for n in live}
            known = sorted(r for r in revs if r)
            return {"revision": known[0] if len(known) == 1 and "" not in revs else None,
                    "revisions": {"distinct": len(known)}, "live_nodes": len(live),
                    "nodes": [dict(self.nodes[p]) for p in sorted(args.get("paths", []))
                              if p in self.nodes]}
        out = super().__call__(tool, args)
        if tool == "get_code_map":
            known = {n.get("revision", "") for n in self.nodes.values()}
            known.discard("")
            unknown = any(not n.get("revision") for n in self.nodes.values())
            out["revision"] = next(iter(known)) if len(known) == 1 and not unknown else None
            out["revisions"] = {"distinct": len(known), "unknown_nodes": int(unknown)}
        elif tool == "describe_code" and args.get("advance_from"):
            moved = 0
            for n in self.nodes.values():
                if (n.get("fresh", True) and (n.get("content_hash") or "")
                        and "::" not in n["path"] and n.get("revision") == args["advance_from"]):
                    n["revision"] = args["revision"]
                    moved += 1
            out["advanced"] = moved
        return out


def _posted(graph) -> list[str]:
    """Every path a describe_code call posted a node for."""
    return [n["path"] for t, a in graph.calls if t == "describe_code" for n in a.get("nodes", [])]


BIG = "".join(f"line {i} of a longer file\n" for i in range(40))


def _origin(tmp_path: Path):
    """work repo with an origin remote, pushed at rev A."""
    work = _repo(tmp_path / "work")
    (work / "big.py").write_text('"""Big."""\n' + BIG)
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "big")
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "origin", "main")
    return work


def _full(work: Path, graph: FakeGraph) -> str:
    rev = codemap.head(work)
    built = codemap.build(work)
    codemap.apply(graph, built, codemap.plan(built, codemap.existing_map(graph)))
    return rev


def _since(work, graph, extra=()):
    env = {config.URL_ENV: "http://example.invalid", "GBFLEET_API_KEY": "k"}
    import os
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    orig = codemap.mcp_caller
    codemap.mcp_caller = lambda client, project: graph
    try:
        return main(["--project", "p", "code", "map", "--since", *extra, "--repo", str(work)])
    finally:
        codemap.mcp_caller = orig
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _advance(work: Path) -> str:
    (work / "web/src/new.ts").write_text("// new file\nexport const n = 1\n")
    (work / "pkg/src/mypkg/b.py").write_text("x = 2\n")
    _git(work, "mv", "big.py", "pkg/src/mypkg/big2.py")
    (work / "pkg/src/mypkg/big2.py").write_text('"""Big."""\n' + BIG + "extra = 1\n")
    _git(work, "rm", "-q", "web/src/b.ts")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "B")
    _git(work, "push", "origin", "main")
    return codemap.head(work)


def test_incremental_add_modify_rename_delete(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    graph.nodes["big.py"]["summary"] = "hand written big"
    graph.nodes["big.py"]["name"] = "Big"
    graph.nodes["pkg/src/mypkg/c.py"]["summary"] = "hand c"
    rev_b = _advance(work)
    before = {p: dict(n) for p, n in graph.nodes.items()}
    graph.calls.clear()
    assert _since(work, graph) == 0
    n = graph.nodes
    assert n["web/src/new.ts"]["summary"] == "new file"
    assert n["pkg/src/mypkg/b.py"]["content_hash"] == codemap.content_hash("x = 2\n")
    assert n["pkg/src/mypkg/big2.py"]["summary"] == "hand written big"
    assert n["pkg/src/mypkg/big2.py"]["name"] == "Big"
    assert n["big.py"]["fresh"] is False
    assert n["web/src/b.ts"]["fresh"] is False  # sabotage the delete path and this fails
    assert n["pkg/src/mypkg/c.py"]["summary"] == "hand c"
    assert n["pkg/src/mypkg/c.py"]["content_hash"] == before["pkg/src/mypkg/c.py"]["content_hash"]
    fresh = [p for p, v in n.items() if v["fresh"]]
    assert all(n[p]["revision"] == rev_b for p in fresh)
    # reads went through the object store: no full tracked-file listing of the working tree
    assert not any("prune" in a for _, a in graph.calls)
    # second run at the same target posts nothing
    graph.calls.clear()
    assert _since(work, graph) == 0
    assert "current at " + rev_b in capsys.readouterr().out
    assert [t for t, _ in graph.calls] == [codemap.PIN_TOOL]


def test_dry_run_posts_nothing(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    rev_b = _advance(work)
    graph.calls.clear()
    assert _since(work, graph, ["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert rev_b in out and "1 added" in out and "1 renamed" in out and "1 deleted" in out
    # The pin, then the nodes at the touched paths: never the whole map, and nothing posted.
    assert [t for t, _ in graph.calls] == [codemap.PIN_TOOL, codemap.PIN_TOOL]


def test_dirty_working_tree_never_leaks(tmp_path):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    _advance(work)
    (work / "local_only.py").write_text("y = 1\n")
    _git(work, "add", "-A")
    assert _since(work, graph) == 0
    assert "local_only.py" not in graph.nodes


def test_unreachable_pin_falls_back_to_full_scan(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    for n in graph.nodes.values():
        n["revision"] = "0" * 40
    _advance(work)
    assert _since(work, graph) == 0
    assert "missing or unreachable" in capsys.readouterr().out
    assert graph.nodes["web/src/b.ts"]["fresh"] is False


def test_non_ancestor_pin_falls_back(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _git(work, "checkout", "-q", "-b", "side")
    (work / "side.txt").write_text("s\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "side")
    side = codemap.head(work)
    _git(work, "checkout", "-q", "main")
    for p in ("README.md",):
        graph.nodes[p] = {"path": p, "summary": "x", "fresh": True, "revision": side,
                          "content_hash": "sha256:x"}
    _advance(work)
    assert _since(work, graph) == 0
    assert "not an ancestor" in capsys.readouterr().out


def test_mixed_map_falls_back(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    rev_a = _full(work, graph)
    graph.nodes["README.md"]["revision"] = "f" * 40
    _advance(work)
    assert _since(work, graph) == 0
    assert "mixed" in capsys.readouterr().out
    assert rev_a != codemap.head(work)


def test_failed_fetch_posts_nothing(tmp_path, capsys):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    _git(work, "remote", "set-url", "origin", str(tmp_path / "nope.git"))
    graph.calls.clear()
    assert _since(work, graph) != 0
    assert "failed" in capsys.readouterr().err
    assert graph.calls == []


# --- GRPH-2177: the hourly refresh costs the size of the change ------------------------------

def _hourly(work, graph):
    from gban import codemap_service as svc
    return svc.refresh(work, graph, "since")


def test_noop_hourly_run_reads_only_the_pin_and_posts_nothing(tmp_path):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    graph.calls.clear()
    rec = _hourly(work, graph)
    assert rec["outcome"] == "ok" and rec["note"] == "current"
    # Sabotage: read `get_code_map limit:0` first again and this fails.
    assert [t for t, _ in graph.calls] == [codemap.PIN_TOOL]


def test_one_changed_file_posts_that_file_and_advances_the_rest_in_one_call(tmp_path):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    graph.nodes["pkg/src/mypkg/a.py::helper"] = {
        "path": "pkg/src/mypkg/a.py::helper", "summary": "hand", "fresh": True,
        "revision": "", "content_hash": "sha256:sym"}
    graph.nodes["pkg/src/mypkg"] = {"path": "pkg/src/mypkg", "summary": "dir", "fresh": True,
                                    "revision": ""}
    (work / "pkg/src/mypkg/b.py").write_text("from mypkg import c\nx = 3\n")
    _git(work, "commit", "-qam", "one file")
    _git(work, "push", "origin", "main")
    rev = codemap.head(work)
    graph.calls.clear()
    rec = _hourly(work, graph)
    assert rec["outcome"] == "ok" and rec["nodes"] == 1
    assert "get_code_map" not in [t for t, _ in graph.calls]
    # Sabotage: plan_since(restamp=True) posts every node and this fails.
    assert _posted(graph) == ["pkg/src/mypkg/b.py"]
    describes = [a for t, a in graph.calls if t == "describe_code"]
    assert len(describes) <= 3  # the node batch, its edges, the advance
    assert describes[-1]["advance_from"] and describes[-1]["revision"] == rev
    assert ("pkg/src/mypkg/b.py", "pkg/src/mypkg/c.py", "imports") in graph.edges
    live = [n for p, n in graph.nodes.items()
            if n["fresh"] and n.get("content_hash") and "::" not in p]
    assert live and all(n["revision"] == rev for n in live)
    # A symbol and a directory node are never re-stamped.
    assert graph.nodes["pkg/src/mypkg/a.py::helper"]["revision"] == ""
    assert graph.nodes["pkg/src/mypkg"]["revision"] == ""
    # ...and the next hourly run is a no-op.
    graph.calls.clear()
    assert _hourly(work, graph)["note"] == "current"
    assert [t for t, _ in graph.calls] == [codemap.PIN_TOOL]


class OldServerGraph(PinnedGraph):
    """A server with neither the pin read nor `advance_from`."""

    def __call__(self, tool, args):
        if tool == codemap.PIN_TOOL:
            self.calls.append((tool, args))
            return {}
        args = {k: v for k, v in args.items() if k != "advance_from"}
        return super().__call__(tool, args)


def test_an_older_server_still_ends_pinned_at_the_target(tmp_path):
    work = _origin(tmp_path)
    graph = OldServerGraph()
    _full(work, graph)
    rev_b = _advance(work)
    assert _hourly(work, graph)["outcome"] == "ok"
    fresh = [n for n in graph.nodes.values() if n["fresh"]]
    assert all(n["revision"] == rev_b for n in fresh)
    assert graph.nodes["web/src/b.ts"]["fresh"] is False


def _big_py() -> str:
    filler = "# " + "x" * 98 + "\n"
    return "from mypkg import c\n" + filler * (codemap.MAX_BYTES // len(filler) + 10)


def test_a_file_over_1mb_is_a_too_large_node_and_is_never_read(tmp_path, monkeypatch):
    work = _origin(tmp_path)
    (work / "pkg/src/mypkg/huge.py").write_text(_big_py())
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "huge")
    sha = codemap._git(work, "rev-parse", "HEAD:pkg/src/mypkg/huge.py").decode().strip()
    read: list[str] = []
    real = codemap.read_blobs
    monkeypatch.setattr(codemap, "read_blobs", lambda repo, shas: read.extend(shas) or real(repo, shas))
    graph = PinnedGraph()
    _full(work, graph)
    node = graph.nodes["pkg/src/mypkg/huge.py"]
    assert node["summary"].startswith("too_large:")
    assert node["content_hash"] == f"git-blob:{sha}"
    assert sha not in read  # sabotage: drop the size check and this fails
    assert not any(src == "pkg/src/mypkg/huge.py" for src, _, _ in graph.edges)


def test_since_records_a_changed_file_over_1mb_as_too_large(tmp_path):
    work = _origin(tmp_path)
    graph = PinnedGraph()
    _full(work, graph)
    (work / "pkg/src/mypkg/huge.py").write_text(_big_py())
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "huge")
    _git(work, "push", "origin", "main")
    rec = _hourly(work, graph)
    assert rec["outcome"] == "ok" and rec["too_large"] == 1
    assert graph.nodes["pkg/src/mypkg/huge.py"]["summary"].startswith("too_large:")
    assert not any(src == "pkg/src/mypkg/huge.py" for src, _, _ in graph.edges)
