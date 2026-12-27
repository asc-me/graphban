"""decompose_prd keeps every fixture directory a piece names outright (GRPH-2183).

Seen on a dry-run decompose of GRPH-P111 v1.1, 2026-12-04: each piece of D1, D2 and D3
names its own fixture directory the same way ("Fixture: `cli/tests/fixtures/go/`.", and
again in its acceptance clause). D3 kept all six; D1 (7 pieces) and D2 (9 pieces) kept
none, so no piece there could open its PR.

The cause was the read-cue reach: D1's preamble says "the non-empty-read check" and D2's
says "Files are read, never built", and the nearest-verb rule let that one "read" govern
every fixture mention below it in the section.
"""
from app.services import prds as prd_svc
from tests.decompose_call import decompose

_SCAN, _SCAN_TEST = "cli/src/gban/scan.py", "cli/tests/test_scan.py"
_STACK, _STACK_TEST = "cli/src/gban/stackmap.py", "cli/tests/test_stackmap.py"
_MAP, _MAP_TEST = "cli/src/gban/codemap.py", "cli/tests/test_codemap.py"

_D1_DIRS = ["yarn", "go", "rust", "jvm", "ruby", "php", "dotnet"]
_D2_DIRS = ["go-workspace", "jvm", "php", "dotnet", "k8s", "terraform", "procfile",
            "uv-workspace", "env-variants"]
_D3_DIRS = ["go", "rust", "jvm", "ruby", "php", "dotnet"]


def _fixture(d: str) -> str:
    return f"cli/tests/fixtures/{d}/"


def _scan_piece(d: str) -> str:
    return f"""### {d} scanners

Extend `{_SCAN}` and `{_SCAN_TEST}`. Fixture: `{_fixture(d)}`. Dependency audit is \
`osv-scanner` over its lockfile. Dead code is not covered.

Acceptance:
- `gban scan --dry-run` on the `{_fixture(d)}` fixture plans osv-scanner, semgrep and \
lizard for its component, and names every category with no tool as not covered.
- With semgrep absent, static security for that component records `tool_missing`, not clean.

"""


def _stack_piece(d: str) -> str:
    return f"""### {d} stack map

Extend `{_STACK}` and `{_STACK_TEST}`. Fixture: `{_fixture(d)}`. Each manifest is a \
component. Files are read, never built.

Acceptance:
- `gban stack map --dry-run` on the `{_fixture(d)}` fixture produces the expected \
components and infra nodes, each citing the file it came from.

"""


def _map_piece(d: str) -> str:
    return f"""### {d} code map

Extend `{_MAP}` and `{_MAP_TEST}`. Fixture: `{_fixture(d)}`. Imports resolve in-repo \
through the module path its manifest declares.

Acceptance:
- `gban code map` on the `{_fixture(d)}` fixture produces the expected in-repo import \
edges and tags each file with its language.
- An import of a package outside the repo produces no edge and no error.

"""


_D1 = "D1. Scanners per ecosystem"
_D2 = "D2. Stack map manifests and infra"
_D3 = "D3. Code map imports per language"

_BODY = f"""# Coverage

## Problem

`gban scan` has no scanner outside Python and pnpm.

## {_D1}

Every piece below extends `{_SCAN}` and `{_SCAN_TEST}` and adds its own fixture. These \
decisions bind every piece:

- Dependency audit is `osv-scanner` only, for every ecosystem, in v1.
- Complexity is `lizard`, with the non-empty-read check from GRPH-2165.
- Every scanner follows the existing contract: missing tool is `tool_missing`.

{"".join(_scan_piece(d) for d in _D1_DIRS)}## {_D2}

Every piece below extends `{_STACK}` and `{_STACK_TEST}` and adds its own fixture. Files \
are read, never built or rendered.

{"".join(_stack_piece(d) for d in _D2_DIRS)}## {_D3}

Every piece below extends `{_MAP}` and `{_MAP_TEST}` and adds its own fixture. Parsing \
is regex first; a language moves to tree-sitter only when its fixture shows regex missing \
or misreading in-repo imports. There is no partial tolerance: a piece is done only when its \
fixture produces every expected in-repo edge and no unexpected one. A fixture regex cannot \
satisfy moves that language to tree-sitter within the same piece; the piece never ships \
with edges missing.

{"".join(_map_piece(d) for d in _D3_DIRS)}## Acceptance

- No category reads clean for an ecosystem whose scanner did not run.
"""


def _dry_run(client, auth, monkeypatch) -> dict[str, dict]:
    from app.db import SessionLocal
    from app.services import code_graph

    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Coverage", "body": _BODY},
                      headers=auth).json()
    db = SessionLocal()
    try:
        pid = db.get(prd_svc.Prd, prd["id"]).project_id
        code_graph.describe_code(db, project_id=pid, nodes=[
            {"path": p, "kind": "file", "summary": p}
            for p in (_SCAN, _SCAN_TEST, _STACK, _STACK_TEST, _MAP, _MAP_TEST)])
    finally:
        db.close()
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}


def _pieces(proposal: dict) -> list[dict]:
    return [s for s in proposal["sub_items"] if not s.get("remainder")]


def test_every_piece_in_every_section_keeps_its_own_fixture_dir(client, auth, monkeypatch):
    """D1 and D3 name the same six fixture dirs; every piece in both carries its own.

    Sabotage: dropping `outright=outright` from `add`'s read-only check puts the
    section-wide read cue back, and D1 and D2 lose every fixture dir.
    """
    proposals = _dry_run(client, auth, monkeypatch)
    for section, module, dirs in ((_D1, _SCAN, _D1_DIRS), (_D2, _STACK, _D2_DIRS),
                                  (_D3, _MAP, _D3_DIRS)):
        proposal = proposals[section]
        for d in dirs:
            assert _fixture(d) in proposal["touchpoints"], (section, d)
        pieces = _pieces(proposal)
        assert len(pieces) == len(dirs), section
        for piece, d in zip(pieces, dirs):
            assert _fixture(d) in piece["touchpoints"], (section, piece["title"])
            assert module in piece["touchpoints"], (section, piece["title"])
            others = {_fixture(o) for o in dirs if o != d}
            assert not others & set(piece["touchpoints"]), (section, piece["title"])


def test_a_section_with_nine_pieces_keeps_all_nine_dirs(client, auth, monkeypatch):
    """D2 names nine distinct fixture dirs, one per piece, past `_TP_MAX`: all nine stay."""
    proposal = _dry_run(client, auth, monkeypatch)[_D2]
    assert len(_D2_DIRS) == 9 > prd_svc._TP_MAX
    assert [t for t in proposal["touchpoints"] if t.startswith("cli/tests/fixtures/")] \
        == [_fixture(d) for d in _D2_DIRS]


def test_an_outright_path_is_a_read_only_in_its_own_paragraph():
    """The paragraph scope narrows the reach; it does not stop a read being a read."""
    far = "Files are read, never built.\n\nFixture: `cli/tests/fixtures/go/`."
    assert prd_svc._is_read_only_path(far, "cli/tests/fixtures/go/")
    assert not prd_svc._is_read_only_path(far, "cli/tests/fixtures/go/", outright=True)
    near = "The parser reads `cli/tests/fixtures/go/` and nothing else."
    assert prd_svc._is_read_only_path(near, "cli/tests/fixtures/go/", outright=True)
