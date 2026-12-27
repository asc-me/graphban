"""`gban code map` — build and refresh the code graph from the repo (GRPH-1706).

Nothing else builds the graph: it is written only when an agent calls `describe_code`, so it
drifts to a few hundred hand-written nodes out of a repo of thousands of files. This reads
what HEAD tracks and posts every non-binary file as a node, stamped `revision=HEAD`.

- Files are read from the git object store (`git cat-file --batch`), never the working
  directory, so `content_hash` describes exactly the commit `revision` names. The hash is
  `sha256:` + sha256 of the rstripped text (backend/app/hashing.py).
- A node's `summary` is sent ONLY for a file the graph does not have, or has with an empty
  summary. A hand-written summary is never resent, and `describe_code` keeps an omitted
  `summary`/`name`, so a rerun leaves it byte for byte.
- Edges: Python absolute imports mapped through the package roots and relative imports through
  the importing file's package; TS/JS relative imports, tsconfig/jsconfig `baseUrl` + `paths`
  aliases (`extends` followed one level) and package.json `imports` `#` aliases (GRPH-2172).
- Rust: `mod x;` declarations and `use crate/self/super::` paths resolve to files of the crate
  (nearest Cargo.toml's src/); any other `use` is external (GRPH-2203).
- Symbols: a Python file's functions, classes and public class fields, and a TS/JS file's
  functions, classes and exported consts, go up as `owns` edges `file -> file::name`. A full
  run counts, per language, the files that have some and the files that have none (GRPH-2923).
- Python `calls` (`file::function -> file::name`) and `references` (`file -> file::Class.field`)
  edges into other tracked files come from `py_refs` (GRPH-3141).
- An import that is neither a bare external package nor resolved is counted per file in
  `unresolved` ({path: count}), so a consumer can see where the map is partial.
- A file over MAX_BYTES (1 MB, the stack map's cap) is never read: it is recorded as a node
  marked `too_large` (summary, unless one is hand-written) with `git-blob:<sha>` as its hash,
  and none of its imports are parsed (GRPH-2177).
- Go: imports under the module path in the nearest go.mod edge to every non-test .go file of the
  package directory; other imports are external and never counted.
- `--since` reads the pin, not the map: `POST /api/agent/code/map/pin` returns the pinned
  revision and the nodes at the paths the diff touches; it posts the changed files, then moves
  every unchanged node with one `describe_code(advance_from=<pin>)` (GRPH-2177). A server
  without either falls back to `get_code_map limit:0` and a re-stamp of every node.
- Batches never carry `prune`: it would mark every node outside the batch stale. Paths in the
  graph but gone at HEAD are retired in one final `describe_code` call with `stale: [...]`.
"""
from __future__ import annotations

import ast
import hashlib
import json
import posixpath
import re
import subprocess
from pathlib import Path

from gban import ts_symbols
from gban.py_refs import PyRefs

BATCH = 80
MAX_BYTES = 1_000_000  # matches stackmap._MAX_BYTES
PIN_TOOL = "code_map_pin"  # routed by `mcp_caller` to POST /api/agent/code/map/pin
#: Routed by `mcp_caller` to POST /api/platform/stack/branch-protection (GRPH-3188).
BRANCH_PROTECTION_TOOL = "scan_branch_protection"
PIN_PATHS_MAX = 2000  # the server's cap on `paths` (code_graph.PIN_PATHS_MAX)
SKIP_PREFIXES = ("dist-release/",)
LOCKFILES = {
    "uv.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "Cargo.lock", "Gemfile.lock", "bun.lockb", "composer.lock", "go.sum",
}
BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".icns", ".bmp", ".pdf", ".zip",
    ".gz", ".tgz", ".tar", ".whl", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3",
    ".mp4", ".mov", ".wasm", ".so", ".dylib", ".pyc", ".sqlite", ".db", ".bin", ".jar",
}
_LANG = {".py": "python", ".ts": "ts", ".tsx": "ts", ".js": "js", ".jsx": "js",
         ".md": "markdown", ".json": "json", ".toml": "toml", ".yml": "yaml",
         ".yaml": "yaml", ".sh": "shell", ".css": "css", ".html": "html", ".sql": "sql"}
_LANG.update({".go": "go"})
_LANG.update({".mjs": "js", ".cjs": "js", ".mts": "ts", ".cts": "ts", ".rs": "rust"})
_LANG.update({".rb": "ruby", ".cs": "csharp", ".php": "php"})
_LANG.update({".java": "java", ".kt": "kotlin", ".kts": "kotlin"})
# The languages whose files hold functions or classes, by the name the status prints. One the
# mapper cannot read symbols from is counted too: "go 0 with, 12 without" is the report that
# every `file.go::Name` touchpoint reserves its whole file (GRPH-2923).
_SYMBOL_LANGS = {"python": "python", "ts": "typescript", "js": "javascript", "go": "go",
                 "rust": "rust", "ruby": "ruby", "csharp": "csharp", "php": "php",
                 "java": "java", "kotlin": "kotlin", "shell": "shell"}
# JVM sources: a package declaration, an import (Java `import static`, Kotlin `as` alias,
# either's `.*`), and the top-level names a Kotlin file declares (GRPH-2204).
_JVM_SUFFIXES = (".java", ".kt", ".kts")
_JVM_PACKAGE = re.compile(r"^[ \t]*package[ \t]+([\w.`]+)", re.M)
_JVM_IMPORT = re.compile(
    r"^[ \t]*import[ \t]+(?:static[ \t]+)?(`?\w+`?(?:\.`?\w+`?)*(?:\.\*)?)", re.M)
_KT_DECL = re.compile(
    r"^(?:(?:public|internal|private|data|sealed|open|abstract|enum|annotation|inline|value|"
    r"const|lateinit|tailrec|suspend|operator|infix|external|actual|expect)[ \t]+)*"
    r"(?:class|interface|object|typealias|fun(?:[ \t]+<[^>]*>)?(?:[ \t]+[\w.<>?]+\.)?|val|var)"
    r"[ \t]+`?(\w+)", re.M)
_JVM_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
# Every quoted specifier of an import/export-from, side-effect import, dynamic import() or
# require(). Bare package names are matched too: they are classified, not dropped (GRPH-2172).
_TS_IMPORT = re.compile(
    r"""(?:import|export)\s[^'"]*?from\s*['"]([^'"\n]+)['"]|import\s*['"]([^'"\n]+)['"]"""
    r"""|import\(\s*['"]([^'"\n]+)['"]\s*\)|\brequire\(\s*['"]([^'"\n]+)['"]\s*\)""")
# Files whose imports are parsed as TS/JS.
_TS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# Extensions tried, in order, when a specifier names a module without one.
_TS_RESOLVE = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# A `.js`-style specifier may name its TS source (`./x.js` -> `./x.ts`).
_JS_TO_TS = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
_TS_CONFIGS = ("tsconfig.json", "jsconfig.json")


_GO_BLOCK = re.compile(r"\bimport\s*\(([^)]*)\)")
_GO_SINGLE = re.compile(r"""^\s*import\s+(?:[\w.]+\s+)?["`]([^"`\n]+)["`]""", re.M)
_GO_SPEC = re.compile(r"""^\s*(?:[\w.]+\s+)?["`]([^"`\n]+)["`]""", re.M)
_GO_MODULE = re.compile(r"^\s*module\s+(?:\"([^\"]+)\"|(\S+))", re.M)
_GO_COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


class MapError(Exception):
    """The repo cannot be mapped (not git, no commit)."""


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args], input=stdin,
                              capture_output=True, timeout=300, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MapError(f"git could not run: {exc}") from exc
    if proc.returncode != 0:
        raise MapError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def head(repo: Path, rev: str = "HEAD") -> str:
    return _git(repo, "rev-parse", rev).decode().strip()


def tracked(repo: Path, rev: str = "HEAD") -> list[tuple[str, str]]:
    """(path, blob sha) for every regular file at HEAD. Symlinks and submodules are skipped."""
    out = _git(repo, "ls-tree", "-r", "-z", rev).decode("utf-8", "replace")
    rows = []
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        mode, kind, sha = meta.split()
        if kind == "blob" and mode in ("100644", "100755"):
            rows.append((path, sha))
    return sorted(rows)


def skipped(path: str) -> bool:
    name = posixpath.basename(path)
    return (path.startswith(SKIP_PREFIXES) or name in LOCKFILES
            or posixpath.splitext(name)[1].lower() in BINARY_SUFFIXES)


def blob_sizes(repo: Path, shas: list[str]) -> dict[str, int]:
    """Blob size by sha, through one `git cat-file --batch-check`: nothing is read."""
    if not shas:
        return {}
    unique = sorted(set(shas))
    raw = _git(repo, "cat-file", "--batch-check=%(objectname) %(objectsize)",
               stdin=("\n".join(unique) + "\n").encode()).decode()
    out: dict[str, int] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def too_large_node(path: str, sha: str, size: int, keep_summary: bool) -> dict:
    """A file over MAX_BYTES: recorded, never read, its imports not parsed (GRPH-2177)."""
    node = {"path": path, "kind": "file", "lang": _LANG.get(posixpath.splitext(path)[1].lower(), ""),
            "content_hash": f"git-blob:{sha}", "too_large": size}
    if not keep_summary:
        node["summary"] = f"too_large: {size} bytes, over the {MAX_BYTES} byte cap; imports not read"
    return node


def read_blobs(repo: Path, shas: list[str]) -> dict[str, bytes]:
    """Blob contents by sha, through one `git cat-file --batch`."""
    if not shas:
        return {}
    unique = sorted(set(shas))
    raw = _git(repo, "cat-file", "--batch", stdin=("\n".join(unique) + "\n").encode())
    blobs: dict[str, bytes] = {}
    pos = 0
    for sha in unique:
        end = raw.index(b"\n", pos)
        header = raw[pos:end].split()
        size = int(header[2])
        blobs[sha] = raw[end + 1:end + 1 + size]
        pos = end + 1 + size + 1
    return blobs


def content_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.rstrip().encode("utf-8", "replace")).hexdigest()


def decode(data: bytes) -> str | None:
    """The text, or None for a binary file."""
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _text_at(repo: Path, sha: str) -> str | None:
    """One blob's text; None when it is over the cap or not text, as a full run reads it."""
    if blob_sizes(repo, [sha]).get(sha, 0) > MAX_BYTES:
        return None
    return decode(read_blobs(repo, [sha])[sha])


def derive_summary(path: str, text: str) -> str:
    """Python docstring, first markdown heading, or first comment; '' when none."""
    suffix = posixpath.splitext(path)[1].lower()
    if suffix == ".py":
        try:
            doc = ast.get_docstring(ast.parse(text))
        except (SyntaxError, ValueError):
            doc = None
        if doc:
            return " ".join(doc.split("\n\n")[0].split())[:400]
    if suffix == ".md":
        for line in text.splitlines():
            if line.startswith("#"):
                return line.lstrip("#").strip()[:400]
        return ""
    for line in text.splitlines()[:30]:
        s = line.strip()
        for lead in ("//", "#!", "#", "/*", "*", "--"):
            if s.startswith(lead):
                body = s[len(lead):].strip(" */")
                if body:
                    return body[:400]
                break
    return ""


def package_roots(paths: list[str]) -> dict[str, str]:
    """Top-level python package name -> its directory, from tracked __init__.py files."""
    inits = {posixpath.dirname(p) for p in paths if p.endswith("/__init__.py")}
    roots = {}
    for d in sorted(inits):
        if posixpath.dirname(d) not in inits:
            roots.setdefault(posixpath.basename(d), d)
    return roots


def jvm_index(texts: dict[str, str]) -> dict[str, str]:
    """Fully qualified name -> file, from each tracked Java/Kotlin file's package declaration.
    Java names a file's one public type after the file; Kotlin also declares top-level names."""
    index: dict[str, str] = {}
    for path in sorted(texts):
        if not path.endswith(_JVM_SUFFIXES):
            continue
        text = _JVM_COMMENTS.sub("", texts[path])
        m = _JVM_PACKAGE.search(text)
        pkg = m.group(1).replace("`", "") if m else ""
        names = {posixpath.splitext(posixpath.basename(path))[0]}
        if not path.endswith(".java"):
            names |= set(_KT_DECL.findall(text))
        for name in names:
            index.setdefault(f"{pkg}.{name}" if pkg else name, path)
    return index


def jvm_imports(path: str, text: str, index: dict[str, str]) -> tuple[set[str], int]:
    """(import targets, unresolved count). An import outside the repo is neither."""
    text = _JVM_COMMENTS.sub("", text)
    found: set[str] = set()
    for m in _JVM_IMPORT.finditer(text):
        spec = m.group(1).replace("`", "")
        if spec.endswith(".*"):
            # A wildcard names a package: link the files whose names this file mentions
            # after the import, not every file in the package.
            pkg, body = spec[:-2], text[m.end():]
            for fq, target in index.items():
                name = fq.rpartition(".")[2]
                if fq.rpartition(".")[0] == pkg and re.search(rf"\b{re.escape(name)}\b", body):
                    found.add(target)
            continue
        parts = spec.split(".")
        for end in range(len(parts), 0, -1):  # longest prefix: `a.b.Outer.Inner`, `a.b.C.member`
            hit = index.get(".".join(parts[:end]))
            if hit:
                found.add(hit)
                break
    found.discard(path)
    return found, 0


def _py_target(module: str, roots: dict[str, str], known: set[str]) -> str | None:
    top, _, rest = module.partition(".")
    if top not in roots:
        return None
    base = posixpath.join(roots[top], *rest.split(".")) if rest else roots[top]
    for cand in (base + ".py", base + "/__init__.py"):
        if cand in known:
            return cand
    return None


def _py_module_file(base: str, known: set[str]) -> str | None:
    for cand in (base + ".py", base + "/__init__.py"):
        if cand in known:
            return cand
    return None


def _py_relative(path: str, node: ast.ImportFrom, known: set[str]) -> tuple[set[str], bool]:
    """(targets, resolved) of `from .mod import x` relative to the importing file's package."""
    pkg = posixpath.dirname(path)
    for _ in range(node.level - 1):
        if not pkg:
            return set(), False  # climbs above the repo root
        pkg = posixpath.dirname(pkg)
    base = posixpath.join(pkg, *node.module.split(".")) if node.module else pkg
    found: set[str] = set()
    if node.module:
        mod = _py_module_file(base, known)
        if mod:
            found.add(mod)
    for alias in node.names:
        if alias.name == "*":
            continue
        sub = _py_module_file(posixpath.join(base, alias.name), known)
        if sub:
            found.add(sub)
    if not node.module and not found:
        init = _py_module_file(base, known) if base else ("__init__.py" if "__init__.py" in known else None)
        if init:
            found.add(init)  # `from . import name`: an attribute of the package's __init__
    return found, bool(found)


def python_imports(path: str, text: str, roots: dict[str, str], known: set[str]) -> tuple[set[str], int]:
    """(import targets, count of unresolved imports). An absolute import whose top-level name
    is not a package of this repo is external and never counted."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set(), 0
    found: set[str] = set()
    unresolved = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level > 0:
            targets, ok = _py_relative(path, node, known)
            found |= targets
            unresolved += not ok
            continue
        heads: list[str] = []
        mods: list[str] = []
        if isinstance(node, ast.Import):
            heads = mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            heads = [node.module]
            mods = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        for mod in mods:
            target = _py_target(mod, roots, known)
            if target:
                found.add(target)
        for mod in heads:
            if mod.partition(".")[0] in roots and not _py_target(mod, roots, known):
                unresolved += 1
    found.discard(path)
    return found, unresolved


def python_edges(path: str, text: str, roots: dict[str, str], known: set[str]) -> set[str]:
    return python_imports(path, text, roots, known)[0]


def python_symbols(text: str) -> list[str]:
    """The names a Python file defines: top-level functions and classes (private ones too,
    GRPH-2817, so a change to `file.py::_name` places on that name and not the whole file),
    and each public class's public fields as `Class.field` (GRPH-2514). A private class's
    fields stay out: decompose places a bare `repo_url` on any file holding a field of that
    name, and a helper's own field is not where that work goes.

    Sent as `owns` edges `file -> file::name`, never as nodes: the server's decompose reads
    them as the file's symbol list, so `resolve_project` places `cli/src/gban/setup.py` and
    `repo_url` places the model holding `Project.repo_url`, with nothing extra to embed.
    """
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        out.append(node.name)
        if not isinstance(node, ast.ClassDef) or node.name.startswith("_"):
            continue
        for member in node.body:
            targets = ([member.target] if isinstance(member, ast.AnnAssign)
                       else member.targets if isinstance(member, ast.Assign) else [])
            for target in targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    out.append(f"{node.name}.{target.id}")
    return list(dict.fromkeys(out))


def ts_names(path: str, text: str) -> list[str]:
    """The names a TS/JS file defines: top-level functions and classes, and exported consts
    (GRPH-2923). [] for a file the scanner cannot follow, so its symbols stay unplaced."""
    return list(dict.fromkeys(name for name, _, _ in ts_symbols.ranges(path, text) or []))


def symbol_edges(path: str, text: str) -> list[dict]:
    """`owns` edges from `path` to each name it defines; [] for a file that is neither Python
    nor TS/JS, or that does not parse."""
    suffix = posixpath.splitext(path)[1].lower()
    if suffix == ".py":
        names = python_symbols(text)
    elif suffix in ts_symbols.SUFFIXES:
        names = ts_names(path, text)
    else:
        return []
    return [{"src": path, "dst": f"{path}::{name}", "type": "owns"} for name in names]


def symbol_counts(paths, edges: list[dict]) -> dict[str, list[int]]:
    """`{language: [files with symbols, files with none]}` over mapped `paths`, read off the
    edges that are posted. A file with none (nothing declared, not parsed, too large, or a
    language with no reader) reserves whole for any `file::Name` touchpoint (GRPH-2923)."""
    owners = {e["src"] for e in edges if e["type"] == "owns"}
    out: dict[str, list[int]] = {}
    for path in paths:
        lang = _SYMBOL_LANGS.get(_LANG.get(posixpath.splitext(path)[1].lower(), ""))
        if lang:
            out.setdefault(lang, [0, 0])[path not in owners] += 1
    return dict(sorted(out.items()))


def symbol_line(counts: dict[str, list[int]]) -> str:
    """`symbols by language: typescript 380 files with, 4 without; ...`"""
    return "symbols by language: " + ("; ".join(
        f"{lang} {have} files with, {none} without" for lang, (have, none) in counts.items())
        or "no source files")


def strip_jsonc(text: str) -> str:
    """JSON with comments and trailing commas (tsconfig) -> JSON."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _load_json(text: str | None) -> dict:
    if text is None:
        return {}
    try:
        data = json.loads(strip_jsonc(text))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _first_target(value) -> str | None:
    """A package.json `imports` value: a string, or the first string under its conditions."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for v in value:
            t = _first_target(v)
            if t:
                return t
    if isinstance(value, dict):
        for key in ("types", "import", "module", "default", "require", "node", "browser"):
            if key in value:
                t = _first_target(value[key])
                if t:
                    return t
        for v in value.values():
            t = _first_target(v)
            if t:
                return t
    return None


def _match_star(pattern: str, spec: str) -> str | None:
    """The `*` capture of `spec` against a one-star pattern, '' for an exact match, else None."""
    if "*" not in pattern:
        return "" if pattern == spec else None
    pre, _, post = pattern.partition("*")
    if spec.startswith(pre) and spec.endswith(post) and len(spec) >= len(pre) + len(post):
        return spec[len(pre):len(spec) - len(post)]
    return None


class TsResolver:
    """Resolves TS/JS import specifiers to tracked paths, through the nearest tsconfig.json or
    jsconfig.json (`baseUrl`, `paths`, `extends` one level) and package.json `imports`."""

    def __init__(self, known: set[str], configs: dict[str, str]) -> None:
        self.known = known
        self.configs = configs
        self._ts: dict[str, dict | None] = {}
        self._pkg: dict[str, dict | None] = {}

    @staticmethod
    def config_paths(paths) -> list[str]:
        """The tracked files a resolver reads: every package.json and tsconfig*/jsconfig*.json
        (a `tsconfig.base.json` is only ever reached through `extends`)."""
        return sorted(p for p in paths if (b := posixpath.basename(p)) == "package.json"
                      or (b.startswith(("tsconfig", "jsconfig")) and b.endswith(".json")))

    def _nearest(self, path: str, names: tuple[str, ...], cache: dict, load) -> dict | None:
        d = posixpath.dirname(path)
        seen: list[str] = []
        found = None
        while True:
            if d in cache:
                found = cache[d]
                break
            seen.append(d)
            for name in names:
                cand = posixpath.join(d, name) if d else name
                if cand in self.configs:
                    found = load(cand)
                    break
            if found is not None or not d:
                break
            d = posixpath.dirname(d)
        for s in seen:
            cache[s] = found
        return found

    def _load_ts(self, cfg_path: str) -> dict:
        data = _load_json(self.configs.get(cfg_path))
        cfg_dir = posixpath.dirname(cfg_path)
        opts = data.get("compilerOptions") if isinstance(data.get("compilerOptions"), dict) else {}
        base_url, base_dir = opts.get("baseUrl"), cfg_dir
        paths, paths_dir = opts.get("paths"), cfg_dir
        ext = data.get("extends")
        if isinstance(ext, str) and ext.startswith("."):
            parent_path = posixpath.normpath(posixpath.join(cfg_dir, ext))
            if parent_path not in self.configs and not parent_path.endswith(".json"):
                parent_path += ".json"
            parent = _load_json(self.configs.get(parent_path))
            popts = parent.get("compilerOptions") if isinstance(parent.get("compilerOptions"), dict) else {}
            parent_dir = posixpath.dirname(parent_path)
            if base_url is None and isinstance(popts.get("baseUrl"), str):
                base_url, base_dir = popts["baseUrl"], parent_dir
            if paths is None and isinstance(popts.get("paths"), dict):
                paths, paths_dir = popts["paths"], parent_dir
        base = (posixpath.normpath(posixpath.join(base_dir, base_url))
                if isinstance(base_url, str) else None)
        if base == ".":
            base = ""
        # `paths` targets are relative to baseUrl when set, else to the config declaring them.
        root = base if base is not None else paths_dir
        return {"base": base, "root": root,
                "paths": paths if isinstance(paths, dict) else {}}

    def _load_pkg(self, pkg_path: str) -> dict:
        data = _load_json(self.configs.get(pkg_path))
        imports = data.get("imports")
        return {"dir": posixpath.dirname(pkg_path),
                "imports": imports if isinstance(imports, dict) else {}}

    def file(self, base: str) -> str | None:
        """The tracked file a module path names: as is, with an extension, or its index."""
        base = posixpath.normpath(base)
        if base.startswith("../") or base == ".." or base.startswith("/"):
            return None
        stem, ext = posixpath.splitext(base)
        cands = [base]
        cands += [stem + alt for alt in _JS_TO_TS.get(ext, ())]
        cands += [base + s for s in _TS_RESOLVE]
        cands += [posixpath.join(base, "index" + s) for s in _TS_RESOLVE]
        for cand in cands:
            if cand in self.known:
                return cand
        return None

    def resolve(self, path: str, spec: str) -> tuple[str | None, bool]:
        """(target, external). external is True only for a bare package specifier that no
        alias of this repo claims; an unresolved non-external specifier is a gap in the map."""
        spec = spec.split("?", 1)[0].split("#", 1)[0] if not spec.startswith("#") else spec
        if not spec:
            return None, False
        if spec.startswith("."):
            return self.file(posixpath.join(posixpath.dirname(path), spec)), False
        if spec.startswith("/"):
            return None, True  # absolute: a server root, not a repo path
        if spec.startswith("#"):
            pkg = self._nearest(path, ("package.json",), self._pkg, self._load_pkg)
            if not pkg:
                return None, False
            for key, value in sorted(pkg["imports"].items(), key=lambda kv: -len(kv[0])):
                star = _match_star(key, spec)
                target = _first_target(value) if star is not None else None
                if target:
                    return self.file(posixpath.join(pkg["dir"], target.replace("*", star))), False
            return None, False
        cfg = self._nearest(path, _TS_CONFIGS, self._ts, self._load_ts)
        if cfg:
            best = None
            for pattern, targets in cfg["paths"].items():
                star = _match_star(pattern, spec)
                if star is not None and (best is None or len(pattern.partition("*")[0]) > len(best[0].partition("*")[0])):
                    best = (pattern, targets, star)
            if best:
                _, targets, star = best
                for t in targets if isinstance(targets, list) else [targets]:
                    if isinstance(t, str):
                        hit = self.file(posixpath.join(cfg["root"], t.replace("*", star)))
                        if hit:
                            return hit, False
                return None, False  # an alias of this repo that names no tracked file
            if cfg["base"] is not None:
                hit = self.file(posixpath.join(cfg["base"], spec))
                if hit:
                    return hit, False
        return None, True


def ts_imports(path: str, text: str, resolver: TsResolver) -> tuple[set[str], int]:
    """(import targets, count of unresolved non-external specifiers)."""
    found: set[str] = set()
    unresolved = 0
    for m in _TS_IMPORT.finditer(text):
        spec = next(g for g in m.groups() if g)
        target, external = resolver.resolve(path, spec)
        if target:
            if target != path:
                found.add(target)
        elif not external:
            unresolved += 1
    return found, unresolved


def ts_edges(path: str, text: str, known: set[str], resolver: TsResolver | None = None) -> set[str]:
    return ts_imports(path, text, resolver or TsResolver(known, {}))[0]


def go_modules(texts: dict[str, str]) -> dict[str, str]:
    """{directory of a go.mod: its module path}."""
    mods: dict[str, str] = {}
    for path, text in texts.items():
        if posixpath.basename(path) == "go.mod":
            m = _GO_MODULE.search(_GO_COMMENTS.sub("", text))
            if m:
                mods[posixpath.dirname(path)] = m.group(1) or m.group(2)
    return mods


def go_packages(known: set[str]) -> dict[str, frozenset[str]]:
    """{package directory: its non-test .go files}. Built once per map so each import is a
    dict lookup, not a scan of every known path."""
    pkgs: dict[str, set[str]] = {}
    for k in known:
        if k.endswith(".go") and not k.endswith("_test.go"):
            pkgs.setdefault(posixpath.dirname(k), set()).add(k)
    return {d: frozenset(files) for d, files in pkgs.items()}


def go_imports(path: str, text: str, mods: dict[str, str],
               pkgs: dict[str, frozenset[str]]) -> tuple[set[str], int]:
    """(import targets, unresolved count). An import resolves through the module path of the
    nearest go.mod: it edges to every non-test .go file in the package directory (`pkgs`, from
    `go_packages`). An import outside the module path is external and never counted; one
    inside it that names no package directory here is counted unresolved."""
    root = None
    d = posixpath.dirname(path)
    while True:
        if d in mods:
            root = d
            break
        if not d:
            break
        d = posixpath.dirname(d)
    if root is None:
        return set(), 0
    body = _GO_COMMENTS.sub(" ", text)
    specs = _GO_SINGLE.findall(body)
    for block in _GO_BLOCK.findall(body):
        specs.extend(_GO_SPEC.findall(block))
    prefix = mods[root]
    found: set[str] = set()
    unresolved = 0
    for spec in specs:
        if spec != prefix and not spec.startswith(prefix + "/"):
            continue
        pkg = posixpath.normpath(posixpath.join(root, spec[len(prefix):].lstrip("/")))
        pkg = "" if pkg == "." else pkg
        files = pkgs.get(pkg)
        if files:
            found |= files
        else:
            unresolved += 1
    found.discard(path)
    return found, unresolved


# --- Rust (GRPH-2203): `mod x;` declarations and `use crate/self/super::...` paths -----------

_RS_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_RS_MOD = re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?mod[ \t]+([A-Za-z_]\w*)[ \t]*;", re.M)
_RS_USE = re.compile(r"(?:^|[;{}\n])[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?use[ \t]+([^;]+);")
_RS_ROOTS = ("lib.rs", "main.rs", "mod.rs")


def _rs_expand(tree: str) -> list[list[str]]:
    """A `use` tree (`crate::a::{b, c::d}`) -> its flat paths, as segment lists."""
    tree = "".join(tree.split())
    depth, brace = 0, -1
    for i, ch in enumerate(tree):
        if ch == "{" and depth == 0:
            brace = i
        depth += (ch == "{") - (ch == "}")
    if brace < 0:
        return [[s for s in tree.split("::") if s]]
    prefix = [s for s in tree[:brace].split("::") if s]
    inner, parts, depth, cur = tree[brace + 1:tree.rindex("}")], [], 0, ""
    for ch in inner:
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
            continue
        depth += (ch == "{") - (ch == "}")
        cur += ch
    parts.append(cur)
    out: list[list[str]] = []
    for part in parts:
        if part:
            out += [prefix + p for p in _rs_expand(part)]
    return out


def _rs_module_dir(path: str) -> str:
    d, name = posixpath.dirname(path), posixpath.basename(path)
    return d if name in _RS_ROOTS else posixpath.join(d, name[:-3])


def _rs_module_file(d: str, seg: str, known: set[str]) -> str | None:
    base = posixpath.join(d, seg)
    for cand in (base + ".rs", base + "/mod.rs"):
        if cand in known:
            return cand
    return None


def _rs_crate_src(path: str, known: set[str]) -> str | None:
    d = posixpath.dirname(path)
    while True:
        if (posixpath.join(d, "Cargo.toml") if d else "Cargo.toml") in known:
            return posixpath.join(d, "src")
        if not d:
            return None
        d = posixpath.dirname(d)


def _rs_dir_file(d: str, known: set[str]) -> str | None:
    """The file that is the module whose directory is `d` (its mod.rs, crate root or `d`.rs)."""
    for cand in (posixpath.join(d, n) for n in _RS_ROOTS):
        if cand in known:
            return cand
    return d + ".rs" if d + ".rs" in known else None


def rust_imports(path: str, text: str, known: set[str]) -> tuple[set[str], int]:
    """(import targets, count of unresolved `mod x;` declarations). A `use` of anything but
    crate/self/super (std, an external crate) is external: no edge, never counted."""
    text = _RS_COMMENT.sub("", text)
    found: set[str] = set()
    unresolved = 0
    here = _rs_module_dir(path)
    for m in _RS_MOD.finditer(text):
        # `mod x;` in a/mod.rs, lib.rs or main.rs lives beside it; in a/b.rs under a/b/.
        hit = _rs_module_file(here, m.group(1), known)
        if hit:
            found.add(hit)
        else:
            unresolved += 1
    src = _rs_crate_src(path, known)
    for m in _RS_USE.finditer(text):
        for segs in _rs_expand(m.group(1)):
            if not segs or segs[0] not in ("crate", "self", "super"):
                continue
            head, rest = segs[0], segs[1:]
            if head == "crate":
                if src is None:
                    continue
                d, last = src, _rs_dir_file(src, known)
            elif head == "self":
                d, last = here, path
            else:
                d = here
                while rest and rest[0] == "super":  # chained `super::super::`
                    d, rest = posixpath.dirname(d), rest[1:]
                d = posixpath.dirname(d) if head == "super" else d
                last = _rs_dir_file(d, known)
            for seg in rest:
                hit = _rs_module_file(d, seg, known)
                if not hit:
                    break
                last, d = hit, posixpath.join(d, seg)
            if last:
                found.add(last)
    found.discard(path)
    return found, unresolved


_RB_REQ = re.compile(r"""^[ \t]*(require_relative|require)[ \t(]+(['"])([^'"\n]+)\2""", re.M)


def ruby_imports(path: str, text: str, known: set[str]) -> tuple[set[str], int]:
    """(import targets, unresolved `require_relative` count). `require_relative` resolves from
    the file's directory; `require` resolves only against a `lib/` directory above the file
    (a gem or stdlib name matches nothing: external, no edge, never counted)."""
    found: set[str] = set()
    unresolved = 0
    for m in _RB_REQ.finditer(text):
        kind, spec = m.group(1), m.group(3)
        name = spec if spec.endswith(".rb") else spec + ".rb"
        if kind == "require_relative":
            cand = posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
            if cand in known:
                found.add(cand)
            else:
                unresolved += 1
            continue
        d = posixpath.dirname(path)
        while True:
            if posixpath.basename(d) == "lib":
                cand = posixpath.join(d, name)
                if cand in known:
                    found.add(cand)
                    break
            if not d:
                break
            d = posixpath.dirname(d)
    found.discard(path)
    return found, unresolved


# PHP: `use` of a class (plain, aliased, grouped) resolved through the PSR-4 map in every
# composer.json; `require`/`include` of a `__DIR__ . '/x.php'` path resolves from the file.
_PHP_COMMENTS = re.compile(r"/\*.*?\*/|(?<![:\w'\"])//[^\n]*|^[ \t]*#(?!\[)[^\n]*", re.S | re.M)
_PHP_USE = re.compile(r"^[ \t]*use[ \t]+(?!function\b|const\b)([\w\\]+?)[ \t]*(\\\{[^}]*\}|(?:[ \t]+as[ \t]+\w+)?)[ \t]*;",
                      re.M)
_PHP_INC = re.compile(r"""\b(?:require|include)(?:_once)?[ \t(]*__DIR__[ \t]*\.[ \t]*(['"])([^'"\n]+)\1""")


def php_psr4(texts: dict[str, str]) -> list[tuple[str, str]]:
    """(namespace prefix, repo directory) for every PSR-4 entry in every composer.json,
    longest prefix first."""
    out: list[tuple[str, str]] = []
    for path, text in texts.items():
        if posixpath.basename(path) != "composer.json":
            continue
        base = posixpath.dirname(path)
        data = _load_json(text)
        for key in ("autoload", "autoload-dev"):
            section = data.get(key)
            psr = section.get("psr-4") if isinstance(section, dict) else None
            if not isinstance(psr, dict):
                continue
            for prefix, dirs in psr.items():
                for d in dirs if isinstance(dirs, list) else [dirs]:
                    if isinstance(d, str):
                        out.append((prefix.strip("\\"), posixpath.normpath(posixpath.join(base, d))))
    return sorted(out, key=lambda e: (-len(e[0]), e[0], e[1]))


def php_imports(path: str, text: str, psr4: list[tuple[str, str]],
                known: set[str]) -> tuple[set[str], int]:
    """(import targets, unresolved count). A class under an in-repo PSR-4 prefix whose file is
    missing counts as unresolved; a vendor namespace matches no prefix: external, no edge."""
    text = _PHP_COMMENTS.sub("", text)
    names: list[str] = []
    for m in _PHP_USE.finditer(text):
        base, tail = m.group(1).strip("\\"), m.group(2)
        if tail.startswith("\\{"):
            names.extend(base + "\\" + part.strip().split()[0]
                         for part in tail[2:-1].split(",") if part.strip())
        else:
            names.append(base)
    found: set[str] = set()
    unresolved = 0
    for name in names:
        matched = False
        for prefix, d in psr4:
            if name == prefix or name.startswith(prefix + "\\"):
                matched = True
                rel = name[len(prefix):].strip("\\").replace("\\", "/")
                cand = posixpath.normpath(posixpath.join(d, rel + ".php"))
                if cand in known:
                    found.add(cand)
                    break
        else:
            if matched:
                unresolved += 1
    for m in _PHP_INC.finditer(text):
        cand = posixpath.normpath(posixpath.join(posixpath.dirname(path), m.group(2).lstrip("/")))
        if cand in known:
            found.add(cand)
        else:
            unresolved += 1
    found.discard(path)
    return found, unresolved


_CS_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_CS_NAMESPACE = re.compile(r"^[ \t]*namespace[ \t]+([\w.]+)", re.M)
_CS_USING = re.compile(
    r"^[ \t]*(?:global[ \t]+)?using[ \t]+(static[ \t]+)?(?:\w+[ \t]*=[ \t]*)?([\w.]+)[ \t]*;", re.M)
_CS_ROOT_NS = re.compile(r"<RootNamespace>\s*([^<\s]+)\s*</RootNamespace>")
_DOTNET_SUFFIXES = (".cs", ".csproj")


def dotnet_index(texts: dict[str, str]) -> dict[str, set[str]]:
    """Namespace -> the C# files declaring it. A file with no declaration takes the
    `RootNamespace` of the nearest `.csproj` above it (default: the project file's name)."""
    roots: dict[str, str] = {}
    for path, text in texts.items():
        if path.endswith(".csproj"):
            m = _CS_ROOT_NS.search(text)
            roots[posixpath.dirname(path)] = m.group(1) if m else posixpath.basename(path)[:-len(".csproj")]
    index: dict[str, set[str]] = {}
    for path in sorted(texts):
        if not path.endswith(".cs"):
            continue
        names = set(_CS_NAMESPACE.findall(_CS_COMMENTS.sub("", texts[path])))
        if not names:
            d = posixpath.dirname(path)
            while True:
                if d in roots:
                    names = {roots[d]}
                    break
                if not d:
                    break
                d = posixpath.dirname(d)
        for ns in names:
            index.setdefault(ns, set()).add(path)
    return index


def dotnet_imports(path: str, text: str, index: dict[str, set[str]]) -> tuple[set[str], int]:
    """(import targets, unresolved count). A `using` of a namespace outside the repo is neither."""
    found: set[str] = set()
    for m in _CS_USING.finditer(_CS_COMMENTS.sub("", text)):
        spec = m.group(2)
        if spec in index:
            found |= index[spec]
        elif m.group(1):  # `using static Ns.Type;` names a type: link its namespace
            found |= index.get(spec.rpartition(".")[0], set())
    found.discard(path)
    return found, 0


def file_imports(path: str, text: str, roots: dict[str, str], known: set[str],
                 resolver: TsResolver, go_mods: dict[str, str] | None = None,
                 jvm: dict[str, str] | None = None,
                 dotnet: dict[str, set[str]] | None = None,
                 go_pkgs: dict[str, frozenset[str]] | None = None,
                 psr4: list[tuple[str, str]] | None = None) -> tuple[set[str], int]:
    """(import targets, unresolved count) for one file; ((), 0) for a file not parsed."""
    suffix = posixpath.splitext(path)[1].lower()
    if suffix == ".go":
        return go_imports(path, text, go_mods or {},
                          go_packages(known) if go_pkgs is None else go_pkgs)
    if suffix == ".py":
        return python_imports(path, text, roots, known)
    if suffix == ".rs":
        return rust_imports(path, text, known)
    if suffix == ".rb":
        return ruby_imports(path, text, known)
    if suffix in _TS_SUFFIXES:
        return ts_imports(path, text, resolver)
    if suffix in _JVM_SUFFIXES:
        return jvm_imports(path, text, jvm or {})
    if suffix == ".php":
        return php_imports(path, text, psr4 or [], known)
    if suffix == ".cs":
        return dotnet_imports(path, text, dotnet or {})
    return set(), 0


def build(repo: Path, rev: str = "HEAD") -> dict:
    """Everything the command needs, read at HEAD."""
    rev = head(repo, rev)
    rows = tracked(repo, rev)
    wanted = [(p, s) for p, s in rows if not skipped(p)]
    sizes = blob_sizes(repo, [s for _, s in wanted])
    large = {p: (s, sizes[s]) for p, s in wanted if sizes.get(s, 0) > MAX_BYTES}
    small = [(p, s) for p, s in wanted if p not in large]
    blobs = read_blobs(repo, [s for _, s in small])
    texts: dict[str, str] = {}
    for path, sha in small:
        text = decode(blobs[sha])
        if text is not None:
            texts[path] = text
    known = set(texts) | set(large)
    roots = package_roots(sorted(known))
    resolver = TsResolver(known, {p: texts[p] for p in TsResolver.config_paths(known)})
    go_mods = go_modules(texts)
    go_pkgs = go_packages(known)
    jvm = jvm_index(texts)
    dotnet = dotnet_index(texts)
    psr4 = php_psr4(texts)
    py_refs = PyRefs(roots, known, texts.get)
    edges: list[dict] = []
    unresolved: dict[str, int] = {}
    for path, text in sorted(texts.items()):
        dsts, missed = file_imports(path, text, roots, known, resolver, go_mods, jvm, dotnet,
                                     go_pkgs, psr4)
        if missed:
            unresolved[path] = missed
        edges.extend({"src": path, "dst": d, "type": "imports"} for d in sorted(dsts))
        edges.extend(symbol_edges(path, text))
        if path.endswith(".py"):
            edges.extend(py_refs.edges(path, text))
    return {"revision": rev, "tracked": len(rows), "paths": [p for p, _ in rows],
            "texts": texts, "large": large, "edges": edges, "unresolved": unresolved}


def hand_summary(old: dict | None) -> bool:
    """Whether a stored node has a summary to keep. The `too_large` marker is the mapper's own,
    so a file that shrinks under the cap gets a real one (GRPH-2177)."""
    text = ((old or {}).get("summary") or "").strip()
    return bool(text) and not text.startswith("too_large:")


def node_for(path: str, text: str, keep_summary: bool) -> dict:
    node = {"path": path, "kind": "file", "lang": _LANG.get(posixpath.splitext(path)[1].lower(), ""),
            "content_hash": content_hash(text)}
    if not keep_summary:
        node["summary"] = derive_summary(path, text)
    return node


def existing_map(call) -> dict[str, dict]:
    """path -> existing node, via `get_code_map limit:0`."""
    result = call("get_code_map", {"limit": 0})
    return {n["path"]: n for n in result.get("nodes", [])}


def present_paths(tracked_paths: list[str]) -> set[str]:
    """Every path HEAD still has: each tracked file (skipped and binary ones included) and
    every directory above one. A graph path in neither is gone."""
    out: set[str] = set()
    for p in tracked_paths:
        out.add(p)
        d = posixpath.dirname(p)
        while d and d not in out:
            out.add(d)
            d = posixpath.dirname(d)
    return out


def plan(built: dict, existing: dict[str, dict]) -> dict:
    texts = built["texts"]
    nodes, kept, new = [], 0, 0
    for path in sorted(texts):
        old = existing.get(path)
        has_summary = hand_summary(old)
        if old:
            kept += has_summary
        else:
            new += 1
        nodes.append(node_for(path, texts[path], keep_summary=has_summary))
    large = built.get("large", {})
    for path, (sha, size) in sorted(large.items()):
        old = existing.get(path)
        has_summary = hand_summary(old)
        new += not old
        nodes.append(too_large_node(path, sha, size, keep_summary=has_summary))
    # A tracked path the mapper skips (lockfile, binary, SKIP_PREFIXES) is never described, so a
    # full run would leave it at its old revision. Restamp a fresh one at the target, keeping its
    # kind/lang/content_hash, as `plan_since` does. A gone path or retired node is never restamped.
    tracked_set = set(built["paths"])
    for path, old in sorted(existing.items()):
        if (path in texts or path in large or path not in tracked_set or "::" in path
                or not old.get("fresh", True) or not (old.get("content_hash") or "")):
            continue
        nodes.append({"path": path, "kind": old.get("kind", "file"), "lang": old.get("lang", ""),
                      "content_hash": old["content_hash"]})
    alive = present_paths(built["paths"])
    gone = sorted(p for p, n in existing.items()
                  if "::" not in p and n.get("fresh", True) and p.rstrip("/") not in alive)
    return {"nodes": nodes, "existing": len(existing), "new": new, "kept": kept, "gone": gone,
            "edges": built["edges"], "unresolved": dict(built.get("unresolved", {})),
            "symbols": symbol_counts([*texts, *large], built["edges"])}


def producer_marker() -> str:
    """`gban-codemap/<version>`: tells the server these batches are the map producer's, so a
    describe from a branch cannot move the revision of a node stamped here (GRPH-1845)."""
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            v = version("graphban-cli")
        except PackageNotFoundError:
            v = "0"
    except ImportError:  # pragma: no cover
        v = "0"
    return f"gban-codemap/{v}"


def apply(call, built: dict, planned: dict, batch: int = BATCH) -> dict:
    """Post nodes then edges in batches (no prune), then retire the gone paths."""
    rev = built["revision"]
    prod = producer_marker()
    nodes, edges = planned["nodes"], planned["edges"]
    for i in range(0, len(nodes), batch):
        call("describe_code", {"nodes": nodes[i:i + batch], "revision": rev, "producer": prod})
    for i in range(0, len(edges), batch * 4):
        call("describe_code", {"edges": edges[i:i + batch * 4], "revision": rev, "producer": prod})
    marked = 0
    if planned["gone"]:
        reply = call("describe_code", {"stale": planned["gone"], "revision": rev, "producer": prod})
        marked = reply.get("marked_stale", len(planned["gone"]))
    out = {"nodes": len(nodes), "edges": len(edges), "marked_stale": marked}
    if planned.get("advance_from"):
        # Last, so the pin moves only once every change has landed (GRPH-2177).
        reply = call("describe_code", {"advance_from": planned["advance_from"], "revision": rev,
                                       "producer": prod})
        if "advanced" in reply:
            out["advanced"] = reply["advanced"]
        else:
            # A server that cannot advance ignored the argument: re-stamp every node instead.
            posted = {n["path"] for n in nodes} | set(planned["gone"])
            restamp = restamp_nodes(existing_map(call), posted)
            for i in range(0, len(restamp), batch):
                call("describe_code", {"nodes": restamp[i:i + batch], "revision": rev,
                                       "producer": prod})
            out["nodes"] += len(restamp)
            out["restamped"] = len(restamp)
    return out


def restamp_nodes(existing: dict[str, dict], exclude: set[str]) -> list[dict]:
    """Hash-only re-stamps of every live node not in `exclude`: fresh, hashed, not a `::`
    symbol, so exactly the nodes `pinned_revision` judges (GRPH-2177)."""
    return [{"path": p, "kind": n.get("kind", "file"), "lang": n.get("lang", ""),
             "content_hash": n["content_hash"]}
            for p, n in sorted(existing.items())
            if p not in exclude and n.get("fresh", True) and (n.get("content_hash") or "")
            and "::" not in p]


def mcp_caller(client, project: str):
    """A `call(tool, args)` over POST /api/mcp (tools/call), returning structuredContent."""
    counter = [0]

    def call(tool: str, args: dict, timeout: float | None = None) -> dict:
        counter[0] += 1
        if project:
            args = {**args, "project_id": project}
        if tool == BRANCH_PROTECTION_TOOL:
            # The box reads the forge with its own credential and records (GRPH-3188).
            from gban.client import Refused
            from gban.scan_branch_protection import NotServed
            try:
                return client.call("POST", "/api/platform/stack/branch-protection", args,
                                   timeout=timeout)
            except Refused as exc:
                if getattr(exc, "status", None) in (404, 405):
                    raise NotServed(str(exc)) from exc
                raise MapError(f"{tool}: {exc}") from exc
        if tool == PIN_TOOL:
            from gban.client import Refused
            try:
                return client.call("POST", "/api/agent/code/map/pin", args, timeout=timeout)
            except Refused as exc:
                if getattr(exc, "status", None) in (404, 405):
                    return {}  # an older server: the caller falls back to get_code_map
                raise MapError(f"{tool}: {exc}") from exc
        reply = client.call("POST", "/api/mcp", {
            "jsonrpc": "2.0", "id": counter[0], "method": "tools/call",
            "params": {"name": tool, "arguments": args}}, timeout=timeout)
        if "error" in reply:
            raise MapError(f"{tool}: {reply['error'].get('message', reply['error'])}")
        result = reply.get("result", {})
        if result.get("isError"):
            raise MapError(f"{tool}: {json.dumps(result.get('structuredContent') or result)[:300]}")
        return result.get("structuredContent") or {}

    return call


# --- `gban code map --since` (GRPH-1820): the incremental path ------------------------------

class FetchError(MapError):
    """`git fetch` failed: the run is recorded as failed and posts nothing."""


def default_target(repo: Path) -> tuple[str, str]:
    """(ref, sha) of `origin/<default branch>` after a `git fetch`. Never the working tree."""
    try:
        _git(repo, "fetch", "--quiet", "origin")
    except MapError as exc:
        raise FetchError(str(exc)) from exc
    ref = ""
    try:
        ref = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").decode().strip()
    except MapError:
        for cand in ("origin/main", "origin/master"):
            try:
                _git(repo, "rev-parse", "--verify", "--quiet", cand)
                ref = cand
                break
            except MapError:
                continue
    if not ref:
        raise MapError("cannot find origin's default branch (no origin/HEAD, origin/main or origin/master)")
    return ref, _git(repo, "rev-parse", ref).decode().strip()


def pinned_revision(result: dict) -> tuple[str | None, str]:
    """(pinned sha or None, why it is None) from a `get_code_map limit:0` reply. None means:
    no single revision to diff from."""
    rev = result.get("revision")
    if rev:
        return rev, ""
    nodes = result.get("nodes", [])
    if not nodes:
        return None, "the map is empty"
    # The server's `revision` counts stale nodes, and a retired path keeps the revision it was
    # last described at, so one deletion would read as "mixed" forever. A stale node says
    # nothing about what the live map describes: judge the fresh ones.
    # Directory nodes the mapper never maps carry no content_hash and an empty revision, and a
    # symbol (`::`) is a hand-described annotation: neither says what the file map was built at.
    live = [n for n in nodes
            if n.get("fresh", True) and (n.get("content_hash") or "") and "::" not in n.get("path", "")]
    seen = {n.get("revision") or "" for n in live}
    if len(seen) == 1 and "" not in seen:
        return next(iter(seen)), ""
    known = sorted(r for r in seen if r)
    if len(known) > 1:
        return None, f"the map is mixed ({len(known)} revisions)"
    return None, "the map has no pinned revision"


def fallback_reason(repo: Path, pinned: str | None, why: str, target: str) -> str:
    """Why `--since` must fall back to a full scan, or '' when the diff can run."""
    if not pinned:
        return why
    try:
        _git(repo, "cat-file", "-e", f"{pinned}^{{commit}}")
    except MapError:
        return f"pinned revision {pinned[:12]} is missing or unreachable"
    try:
        _git(repo, "merge-base", "--is-ancestor", pinned, target)
    except MapError:
        return f"pinned revision {pinned[:12]} is not an ancestor of {target[:12]}"
    return ""


def name_status(repo: Path, pinned: str, target: str) -> list[tuple[str, str, str]]:
    """(status letter, path, old path) from `git diff --name-status -M`. old is '' unless renamed."""
    out = _git(repo, "diff", "--name-status", "-M", "-z", f"{pinned}..{target}").decode("utf-8", "replace")
    parts = out.split("\0")
    rows, i = [], 0
    while i < len(parts) and parts[i]:
        status = parts[i][0]
        if status in "RC":
            rows.append((status, parts[i + 2], parts[i + 1]))
            i += 3
        else:
            rows.append((status, parts[i + 1], ""))
            i += 2
    return rows


def plan_since(repo: Path, pinned: str, target: str, existing: dict[str, dict],
               restamp: bool = True, changes: list[tuple[str, str, str]] | None = None) -> dict:
    """The incremental plan: changed files re-described, deleted and renamed-from paths stale.

    `existing` needs only the nodes at the paths the diff touches. With `restamp` (an older
    server, `existing` the whole map) every other live node is re-stamped (hash only) so the
    map ends pinned at `target`; without it the plan carries `advance_from`, and `apply` moves
    them all in one call (GRPH-2177)."""
    rows = tracked(repo, target)
    shas = dict(rows)
    known = {p for p, _ in rows if not skipped(p)}
    roots = package_roots(sorted(known))
    changes = name_status(repo, pinned, target) if changes is None else changes
    want = [p for st, p, _ in changes if st != "D" and p in shas and not skipped(p)]
    cfgs = TsResolver.config_paths(known)
    gomods = sorted(p for p in known if posixpath.basename(p) == "go.mod")
    sizes = blob_sizes(repo, [shas[p] for p in want] + [shas[p] for p in cfgs + gomods])
    large = {p for p in want if sizes.get(shas[p], 0) > MAX_BYTES}
    blobs = read_blobs(repo, [shas[p] for p in want if p not in large]
                       + [shas[p] for p in cfgs + gomods if sizes.get(shas[p], 0) <= MAX_BYTES])
    go_mods = go_modules({p: t for p in gomods if shas[p] in blobs
                          and (t := decode(blobs[shas[p]])) is not None})
    go_pkgs = go_packages(known)
    resolver = TsResolver(known, {p: t for p in cfgs if shas[p] in blobs
                                  and (t := decode(blobs[shas[p]])) is not None})
    jvm: dict[str, str] = {}
    if any(p.endswith(_JVM_SUFFIXES) for p in want):  # the index needs every JVM file's package
        jvm_paths = [p for p in sorted(known) if p.endswith(_JVM_SUFFIXES)]
        jvm_shas = [shas[p] for p in jvm_paths]
        jvm_big = blob_sizes(repo, jvm_shas)
        jvm_blobs = read_blobs(repo, [h for h in jvm_shas if jvm_big.get(h, 0) <= MAX_BYTES])
        jvm = jvm_index({p: t for p in jvm_paths if shas[p] in jvm_blobs
                         and (t := decode(jvm_blobs[shas[p]])) is not None})
    dotnet: dict[str, set[str]] = {}
    if any(p.endswith(".cs") for p in want):  # the index needs every namespace declaration
        cs_paths = [p for p in sorted(known) if p.endswith(_DOTNET_SUFFIXES)]
        cs_shas = [shas[p] for p in cs_paths]
        cs_big = blob_sizes(repo, cs_shas)
        cs_blobs = read_blobs(repo, [h for h in cs_shas if cs_big.get(h, 0) <= MAX_BYTES])
        dotnet = dotnet_index({p: t for p in cs_paths if shas[p] in cs_blobs
                               and (t := decode(cs_blobs[shas[p]])) is not None})
    psr4: list[tuple[str, str]] = []
    if any(p.endswith(".php") for p in want):  # the PSR-4 map lives in every composer.json
        cj = [p for p in sorted(known) if posixpath.basename(p) == "composer.json"]
        cj_big = blob_sizes(repo, [shas[p] for p in cj])
        cj_blobs = read_blobs(repo, [shas[p] for p in cj if cj_big.get(shas[p], 0) <= MAX_BYTES])
        psr4 = php_psr4({p: t for p in cj if shas[p] in cj_blobs
                         and (t := decode(cj_blobs[shas[p]])) is not None})
    py_refs = PyRefs(roots, known, lambda p: _text_at(repo, shas[p]))
    unresolved: dict[str, int] = {}
    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    gone: list[str] = []
    n_skipped = 0
    counts = {"added": 0, "modified": 0, "renamed": 0, "deleted": 0}
    for st, path, old_path in changes:
        if st == "D":
            counts["deleted"] += 1
            if path in existing and "::" not in path:
                gone.append(path)
            continue
        counts["renamed" if old_path else "added" if st == "A" else "modified"] += 1
        if old_path and old_path in existing:
            gone.append(old_path)
        old = existing.get(path)
        src = existing.get(old_path) if old_path else None
        if path in large:
            node = too_large_node(path, shas[path], sizes[shas[path]], keep_summary=hand_summary(old))
            text = None
        else:
            text = decode(blobs[shas[path]]) if shas.get(path) in blobs else None
            if text is None:
                n_skipped += 1
                continue
            node = node_for(path, text, keep_summary=hand_summary(old))
        if src and not old:
            if hand_summary(src):
                node["summary"] = src["summary"]
            if src.get("name"):
                node["name"] = src["name"]
        nodes[path] = node
        if text is None:
            continue  # too large: its imports are not read
        dsts, missed = file_imports(path, text, roots, known, resolver, go_mods, jvm, dotnet,
                                     go_pkgs, psr4)
        if missed:
            unresolved[path] = missed
        edges.extend({"src": path, "dst": d, "type": "imports"} for d in sorted(dsts))
        edges.extend(symbol_edges(path, text))
        if path.endswith(".py"):
            edges.extend(py_refs.edges(path, text))
    gone_set = set(gone)
    stamps = restamp_nodes(existing, set(nodes) | gone_set) if restamp else []
    out = {"nodes": stamps + [nodes[p] for p in sorted(nodes)], "edges": edges,
           "gone": sorted(gone_set), "changed": len(nodes), "restamped": len(stamps),
           "skipped": n_skipped, "too_large": sorted(large), "counts": counts,
           "revision": target, "unresolved": unresolved}
    if not restamp:
        out["advance_from"] = pinned
    return out


def read_pin(call, paths: list[str] | None = None) -> dict | None:
    """The pin reply (revision, revisions, live_nodes, nodes at `paths`), or None from a
    server without `/api/agent/code/map/pin` (GRPH-2177)."""
    reply = call(PIN_TOOL, {"paths": list(paths)} if paths else {})
    return reply if isinstance(reply, dict) and "live_nodes" in reply else None


def pin_revision(pin: dict) -> tuple[str | None, str]:
    """`pinned_revision` for a pin reply: the server already judged the live nodes only."""
    if pin.get("revision"):
        return pin["revision"], ""
    if not pin.get("live_nodes"):
        return None, "the map is empty"
    distinct = int((pin.get("revisions") or {}).get("distinct") or 0)
    if distinct > 1:
        return None, f"the map is mixed ({distinct} revisions)"
    return None, "the map has no pinned revision"


def refresh_since(repo: Path, call, target: str, *, full: bool = False, repair: str = "",
                  dry_run: bool = False, progress: dict | None = None) -> dict:
    """Bring the map to `target` at the cost of the change, not the repo (GRPH-2177).

    Reads the pin; at `target` it returns `status: current` having read nothing else and posted
    nothing. Otherwise it diffs from the pin, reads only the nodes the diff touches, posts those
    and moves the rest with one advance. `full` (the nightly reconcile), an unusable pin, or
    `repair` (a reason the map is not trusted even though pinned at `target`) take the full
    path: build at `target`, read the whole map, post every file. `progress["total"]` is set to
    the node count before anything is posted."""
    progress = {} if progress is None else progress
    pin = read_pin(call)
    existing: dict[str, dict] | None = None
    if pin is None:
        current = call("get_code_map", {"limit": 0})
        existing = {n["path"]: n for n in current.get("nodes", [])}
        pinned, why = pinned_revision(current)
    else:
        pinned, why = pin_revision(pin)
    out: dict = {"pinned": pinned, "target": target}
    if not full and pinned == target and not repair:
        return {**out, "status": "current"}
    reason = "" if full else (repair if pinned == target else
                              fallback_reason(repo, pinned, why, target))
    if full or reason:
        existing = existing_map(call) if existing is None else existing
        built = build(repo, target)
        planned = plan(built, existing)
        out.update(status="full", reason=reason, built=built, planned=planned)
    else:
        changes = name_status(repo, pinned, target)
        restamp = existing is not None
        if existing is None:
            touched = sorted({p for _, p, _ in changes} | {o for _, _, o in changes if o})
            if len(touched) > PIN_PATHS_MAX:
                existing, restamp = existing_map(call), False
            elif touched:
                sub = read_pin(call, touched) or {}
                existing = {n["path"]: n for n in sub.get("nodes", [])}
            else:
                existing = {}
        planned = plan_since(repo, pinned, target, existing, restamp=restamp, changes=changes)
        built = {"revision": target}
        out.update(status="since", planned=planned, built=built)
    progress["total"] = len(planned["nodes"])
    if not dry_run:
        out["done"] = apply(call, built, planned)
    return out
