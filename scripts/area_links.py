#!/usr/bin/env python3
"""Links between server areas (GRPH-3601 / PRD GRPH-P171).

Standard library only; reads the source and never imports it. Every module under
`<root>/services` names its area in a line `# area: <name>` directly after its docstring.
A link is one module using another (an import anywhere in the file, including inside a
function or under `TYPE_CHECKING`), counted once per pair. A link between two areas must be
listed in `scripts/area_links.txt`, which has three sorted lists, each entry one line
`<entry> | <reason>`:

    [shared]   modules that say `# area: shared` (any area may use them)
    [links]    `a -> b`: module a uses module b in another area
    [private]  `a -> b._name`: a uses a `_name` taken from b in another area

Module names are dotted and relative to `services` (`a`, `sub.b`).

    area_links.py check [--root DIR] [--list FILE]   exit 1 on a failure
    area_links.py prune [--root DIR] [--list FILE]   drop entries nothing uses any more
    area_links.py report [--root DIR]                count of links from each area to each

An entry nothing uses is a warning, not a failure (so a ticket that removes a link is not
failed by a list outside its touchpoints). Not detected: runtime dependencies that are not
imports (a name built from a string, a dynamic getattr).
"""
from __future__ import annotations

import ast
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "backend" / "app"
LIST = Path(__file__).resolve().with_name("area_links.txt")

AREAS = ("core", "accounts", "fleet", "cloud", "rules", "knowledge", "shared")
SECTIONS = ("shared", "links", "private")
_AREA_RE = re.compile(r"^#\s*area:\s*(\S+)\s*$")
_HOW = ("move the code to the area that owns it, use the other area's public function, "
        "or add the link to scripts/area_links.txt with a reason")


class Module:
    def __init__(self, path: Path, root: Path):
        rel = path.relative_to(root / "services").with_suffix("")
        self.path = path
        self.shown = str(path.relative_to(root.parent)) if root.parent in path.parents else str(path)
        parts = list(rel.parts)
        self.is_pkg = parts[-1] == "__init__"
        if self.is_pkg:
            parts.pop()
        self.name = ".".join(parts)          # relative to services; "" is the package
        self.dotted = ".".join([root.name, "services", *parts])
        self.area: str | None = None
        self.area_line = 1
        self.tree: ast.Module | None = None
        self.error = ""
        # target module name -> first line; (target, name) -> first line
        self.links: dict[str, int] = {}
        self.private: dict[tuple[str, str], int] = {}
        self.dynamic: list[int] = []


def _read(mod: Module) -> None:
    try:
        text = mod.path.read_text()
        mod.tree = ast.parse(text, str(mod.path))
    except (OSError, SyntaxError, ValueError) as exc:
        mod.error = f"cannot read or parse: {exc}"
        return
    lines = text.splitlines()
    body = mod.tree.body
    nxt = 1
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        nxt = body[0].end_lineno + 1
    mod.area_line = nxt
    if nxt <= len(lines):
        m = _AREA_RE.match(lines[nxt - 1])
        if m:
            mod.area = m.group(1)


def _is_dynamic(call: ast.Call) -> bool:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id in ("__import__", "import_module")
    if isinstance(f, ast.Attribute):
        return f.attr == "import_module" or (isinstance(f.value, ast.Name) and f.value.id == "importlib")
    return False


def _resolve_from(mod: Module, node: ast.ImportFrom) -> str | None:
    if node.level == 0:
        return node.module or ""
    pkg = mod.dotted.split(".")
    if not mod.is_pkg:
        pkg = pkg[:-1]
    if node.level - 1 > len(pkg):
        return None
    pkg = pkg[: len(pkg) - (node.level - 1)]
    return ".".join(pkg + ([node.module] if node.module else []))


def _attr_dotted(node: ast.AST) -> str | None:
    """`app.services.b` from a nested Attribute chain, or None if it is not a dotted name."""
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name) and parts:
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _collect(mod: Module, known: dict[str, Module]) -> None:
    assert mod.tree is not None
    alias: dict[str, str] = {}   # local name -> dotted module

    def link(dotted: str, line: int) -> str | None:
        # the longest known module that is a prefix of `dotted`
        parts = dotted.split(".")
        while parts:
            m = known.get(".".join(parts))
            if m is not None:
                if m is not mod:
                    mod.links.setdefault(m.name, line)
                return m.name
            parts.pop()
        return None

    for node in ast.walk(mod.tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                tgt = link(a.name, node.lineno)
                if tgt is not None and a.asname:
                    alias[a.asname] = known[a.name].dotted if a.name in known else a.name
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_from(mod, node)
            if base is None:
                continue
            for a in node.names:
                sub = f"{base}.{a.name}"
                if sub in known:
                    link(sub, node.lineno)
                    alias[a.asname or a.name] = sub
                else:
                    tgt = link(base, node.lineno)
                    if tgt is not None and a.name.startswith("_") and not a.name.startswith("__"):
                        mod.private.setdefault((tgt, a.name), node.lineno)
        elif isinstance(node, ast.Call) and _is_dynamic(node):
            mod.dynamic.append(node.lineno)
    for node in ast.walk(mod.tree):
        if not (isinstance(node, ast.Attribute) and node.attr.startswith("_")
                and not node.attr.startswith("__")):
            continue
        tgt = None
        if isinstance(node.value, ast.Name) and node.value.id in alias \
                and alias[node.value.id] in known:
            tgt = known[alias[node.value.id]]
        else:
            dotted = _attr_dotted(node.value)
            if dotted is not None and dotted in known:
                tgt = known[dotted]
        if tgt is not None and tgt is not mod:
            mod.private.setdefault((tgt.name, node.attr), node.lineno)


def load_tree(root: Path) -> dict[str, Module]:
    svc = root / "services"
    mods = [Module(p, root) for p in sorted(svc.rglob("*.py"))]
    known = {m.dotted: m for m in mods}
    for m in mods:
        _read(m)
    for m in mods:
        if m.tree is not None:
            _collect(m, known)
    return {m.name: m for m in mods}


def parse_list(path: Path) -> tuple[dict[str, dict[str, tuple[int, str]]], list[str]]:
    """-> ({section: {entry: (line, reason)}}, problems)."""
    out: dict[str, dict[str, tuple[int, str]]] = {s: {} for s in SECTIONS}
    problems: list[str] = []
    if not path.exists():
        return out, problems
    here = None
    shown = str(path.relative_to(REPO)) if REPO in path.parents else str(path)
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            here = line[1:-1]
            if here not in SECTIONS:
                problems.append(f"{shown}:{n}: unknown section {line}")
                here = None
            continue
        if here is None:
            problems.append(f"{shown}:{n}: entry outside a section: {line}")
            continue
        entry, _, reason = line.partition("|")
        entry, reason = entry.strip(), reason.strip()
        if not reason:
            problems.append(f"{shown}:{n}: entry '{entry}' has no reason; write `{entry} | why`")
        out[here][entry] = (n, reason)
    return out, problems


def analyse(root: Path, listfile: Path):
    mods = load_tree(root)
    listed, problems = parse_list(listfile)
    warnings: list[str] = []
    used: dict[str, set[str]] = {s: set() for s in SECTIONS}
    for m in mods.values():
        if m.error:
            problems.append(f"{m.shown}:1: {m.error}")
            continue
        if m.area is None:
            problems.append(f"{m.shown}:{m.area_line}: no area; add `# area: <name>` directly "
                            f"after the docstring (one of {', '.join(AREAS)})")
        elif m.area not in AREAS:
            problems.append(f"{m.shown}:{m.area_line}: area '{m.area}' is not one of {', '.join(AREAS)}")
        elif m.area == "shared" and m.name not in listed["shared"]:
            problems.append(f"{m.shown}:{m.area_line}: '{m.name}' says shared but is not in the "
                            f"[shared] list of {listfile.name}; add it with a reason, or put it in "
                            f"the closest area")
        if m.area == "shared":
            used["shared"].add(m.name)
        for line in m.dynamic:
            problems.append(f"{m.shown}:{line}: a service module loads a module by name; "
                            f"import it normally so the link can be seen")
    for m in mods.values():
        if m.error or m.area not in AREAS:
            continue
        for tgt, line in sorted(m.links.items(), key=lambda kv: kv[1]):
            t = mods[tgt]
            if t.area not in AREAS or t.area == m.area:
                continue
            if m.area == "shared":
                problems.append(f"{m.shown}:{line}: shared module '{m.name}' uses '{tgt}' in area "
                                f"'{t.area}'; a shared module may not use another area. {_HOW}")
                continue
            if t.area == "shared":
                continue
            key = f"{m.name} -> {tgt}"
            used["links"].add(key)
            if key not in listed["links"]:
                problems.append(f"{m.shown}:{line}: new link {m.area} -> {t.area}: {key}. {_HOW}")
        for (tgt, name), line in sorted(m.private.items(), key=lambda kv: kv[1]):
            t = mods[tgt]
            if t.area not in AREAS or t.area == m.area:
                continue
            if m.area == "shared":
                continue  # already reported as a link above
            key = f"{m.name} -> {tgt}.{name}"
            used["private"].add(key)
            if key not in listed["private"]:
                problems.append(f"{m.shown}:{line}: new private use {m.area} -> {t.area}: {key}. "
                                f"Use {tgt}'s public function instead, or add it with a reason")
    unused = {s: sorted(set(listed[s]) - used[s]) for s in SECTIONS}
    for s in SECTIONS:
        for e in unused[s]:
            warnings.append(f"{listfile.name}:{listed[s][e][0]}: unused [{s}] entry '{e}'")
    return mods, listed, problems, warnings, unused


def _opts(argv: list[str]) -> tuple[Path, Path] | None:
    root, lst = ROOT, LIST
    it = iter(argv)
    for a in it:
        if a == "--root":
            root = Path(next(it, ""))
        elif a == "--list":
            lst = Path(next(it, ""))
        else:
            return None
    return root, lst


def main(argv: list[str]) -> int:
    opts = _opts(argv[1:]) if argv else None
    if not argv or argv[0] not in ("check", "prune", "report") or opts is None:
        print("usage: area_links.py check|prune|report [--root DIR] [--list FILE]", file=sys.stderr)
        return 2
    root, lst = opts
    mods, listed, problems, warnings, unused = analyse(root, lst)
    if argv[0] == "report":
        count: Counter = Counter()
        for m in mods.values():
            for tgt in m.links:
                t = mods[tgt]
                if m.area and t.area and m.area != t.area:
                    count[(m.area, t.area)] += 1
        for (a, b), n in sorted(count.items()):
            print(f"{a} -> {b}: {n}")
        print(f"{sum(count.values())} links between areas")
        return 0
    if argv[0] == "prune":
        drop = {(s, e) for s in SECTIONS for e in unused[s]}
        if lst.exists() and drop:
            sec, kept = None, []
            for raw in lst.read_text().splitlines():
                line = raw.strip()
                if line.startswith("[") and line.endswith("]"):
                    sec = line[1:-1]
                elif line and not line.startswith("#") and sec and \
                        (sec, line.partition("|")[0].strip()) in drop:
                    continue
                kept.append(raw)
            lst.write_text("\n".join(kept) + "\n")
        print(f"pruned {len(drop)} unused entries")
        return 0
    for w in warnings:
        print("warning:", w)
    for p in problems:
        print("FAIL:", p, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
