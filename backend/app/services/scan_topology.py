"""Scan board cells from the posted app topology (GRPH-1124 / PRD-P58 §Cells).

The overlay lists boxes from the latest `AppTopology` record only — not
`COMPONENT_PATHS`, not `own_deployables`, and not code-graph nodes.
"""
# area: knowledge
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.services import code_graph as code_svc

# Lockfiles and Python manifests named in the map become security cells at that path.
_SECURITY_BASENAMES = frozenset({
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "poetry.lock",
    "Pipfile.lock",
    "uv.lock",
})
_PYTHON_MANIFESTS = frozenset({
    "requirements.txt",
    "pyproject.toml",
    "Pipfile",
})

#: The path a repo-root component's cells are keyed to (GRPH-2178). A scan recorded at
#: "." covers the whole repo; `""` is not a path record_scan accepts.
ROOT_PATH = "."

#: Compliance categories read the whole repository or its remote, never one component
#: (GRPH-3159, P152 S1): one cell at ROOT_PATH carries them, read from rows at "." only.
REPO_CELL_ID = "repo"
REPO_CELL_CATEGORIES = frozenset({"secrets", "inventory", "config", "branch_protection"})


def is_root(prefix: str) -> bool:
    """Is this cell prefix the repository root?"""
    return (prefix or "").strip().rstrip("/") in ("", ROOT_PATH)


@dataclass(frozen=True)
class ScanCell:
    """One box on the scan board."""

    id: str
    path: str
    #: Categories this box carries (subset of scans.CATEGORIES).
    categories: frozenset[str]
    #: When True, prefix matching must not treat every path as inside this cell.
    exact_path: bool


def _cell_path_from_dir(directory: str) -> tuple[str, bool]:
    """`(path, is_file_cell)` from a topology component `dir`."""
    d = (directory or "").strip().replace("\\", "/")
    while d.startswith("./"):
        d = d[2:]
    d = d.strip("/")
    if d == ".":
        d = ""
    if not d:
        return ROOT_PATH, False
    base = d.rsplit("/", 1)[-1]
    if base in _SECURITY_BASENAMES or base in _PYTHON_MANIFESTS:
        return d, True
    return d + "/", False


def _is_source_dir(directory: str, *, is_file_cell: bool) -> bool:
    if is_file_cell:
        return False
    # Every directory component is a source tree for stub/deadcode/refactor/tests/work.
    return True


def _under(prefix: str, path: str) -> bool:
    if is_root(prefix):
        return True
    pref = prefix.rstrip("/")
    p = (path or "").strip().removeprefix("./")
    return p == pref or p.startswith(pref + "/")


def mapping_for_scans(db: Session, project_id: str, *, nodes: list | None = None,
                      done: list | None = None) -> dict[str, Any]:
    """Same honesty as GET /api/platform/stack `mapping`, for the health overlay."""
    from app.services import stack as stack_svc

    record, unreadable = stack_svc._load_app_record(db, project_id)
    return stack_svc.mapping_for(db, project_id, record, unreadable, nodes=nodes, done=done)


def scan_cells(db: Session, project_id: str, *, nodes: list | None = None,
               done: list | None = None) -> tuple[dict[str, Any], list[ScanCell]]:
    """`(mapping, cells)`. Empty cells only when unmapped or the record cannot be read.

    `nodes` is the project's already-read `code_graph.node_facts` and `done` its recently
    finished items; the nodes are read once here without it (GRPH-3196)."""
    if nodes is None:
        nodes = code_svc.node_facts(db, project_id)
    mapping = mapping_for_scans(db, project_id, nodes=nodes, done=done)
    if mapping.get("state") == "unmapped":
        return mapping, []

    from app.services import stack as stack_svc

    record, unreadable = stack_svc._load_app_record(db, project_id)
    if unreadable:
        return mapping, []
    if record is None:
        return mapping, []

    components = list(record.components or [])
    cells: list[ScanCell] = []
    seen_paths: set[str] = set()

    for comp in components:
        if not isinstance(comp, dict):
            continue
        raw_id = str(comp.get("id") or "").strip()
        directory = comp.get("dir")
        if directory is None:
            continue
        # A repo-root directory component is keyed to ROOT_PATH, never dropped (GRPH-2178).
        path, is_file = _cell_path_from_dir(str(directory))
        if is_file:
            if path in seen_paths:
                continue
            seen_paths.add(path)
            cid = raw_id or path
            cells.append(ScanCell(
                id=f"sec:{cid}",
                path=path,
                categories=frozenset({"security"}),
                exact_path=True,
            ))
            continue
        if not _is_source_dir(str(directory), is_file_cell=False):
            continue
        if path in seen_paths:
            continue
        seen_paths.add(path)
        cid = raw_id or ("root" if is_root(path) else path.rstrip("/"))
        cells.append(ScanCell(
            id=cid,
            path=path,
            categories=frozenset({"refactor", "stub", "deadcode", "tests", "work", "security"}),
            exact_path=False,
        ))

    # Security-only rows: lockfile paths may also appear without a matching dir cell.
    for comp in components:
        if not isinstance(comp, dict):
            continue
        prov = comp.get("provenance") if isinstance(comp.get("provenance"), dict) else {}
        file_ = str(prov.get("file") or "").strip().replace("\\", "/")
        if not file_:
            continue
        base = file_.rsplit("/", 1)[-1]
        if base not in _SECURITY_BASENAMES and base not in _PYTHON_MANIFESTS:
            continue
        if file_ in seen_paths:
            continue
        seen_paths.add(file_)
        raw_id = str(comp.get("id") or "").strip() or file_
        cells.append(ScanCell(
            id=f"sec:{raw_id}",
            path=file_,
            categories=frozenset({"security"}),
            exact_path=True,
        ))

    if not nodes:
        cells.append(ScanCell(
            id="_coverage:not_computable",
            path="__coverage__",
            categories=frozenset({"coverage"}),
            exact_path=True,
        ))
    else:
        for comp in components:
            if not isinstance(comp, dict):
                continue
            directory = comp.get("dir")
            if directory is None:
                continue
            path, is_file = _cell_path_from_dir(str(directory))
            if is_file:
                continue
            raw_id = str(comp.get("id") or "").strip()
            if not any(_under(path, n.path) for n in nodes):
                continue
            cov_id = f"cov:{raw_id}" if raw_id else f"cov:{path.rstrip('/')}"
            if any(c.id == cov_id for c in cells):
                continue
            cells.append(ScanCell(
                id=cov_id,
                path=path,
                categories=frozenset({"coverage"}),
                exact_path=False,
            ))

    cells.append(ScanCell(
        id=REPO_CELL_ID,
        path=ROOT_PATH,
        categories=REPO_CELL_CATEGORIES,
        exact_path=True,
    ))
    return mapping, cells
