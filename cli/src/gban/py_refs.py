"""What a Python file calls and reads in the repo's other files (GRPH-3141).

`gban code map` sent only `imports` and `owns`, so nothing said which service an MCP tool's
handler calls, or which of the many files importing `config.py` reads one setting. This reads
both off the syntax tree:

- `calls`: from each top-level function to each name it calls in another tracked file,
  `file::function -> file::name` (`file::Class.method` for a method called on a class). Code
  nested in the function counts as its own; its decorators and defaults do not. A name another
  module only re-exports is followed to the file that defines it.
- `references`: from the file to each public class field it reads on an imported object,
  `file -> file::Class.field`. The object is the class itself, a module-level instance
  (`settings = Settings()`), or what an annotated function returns (`get_settings()`).

A local variable, parameter or loop name that hides an import is not the import. An object
whose class cannot be read off the source (a parameter, a local) makes no edge.
"""
from __future__ import annotations

import ast
import posixpath
from typing import Callable, NamedTuple

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCS, ast.Lambda, ast.ClassDef)
_HOPS = 8  # re-exports followed before giving up: an import cycle must end


class Module(NamedTuple):
    base: str  # repo path without `.py`; a package's directory


class Name(NamedTuple):
    file: str
    name: str


class Facts(NamedTuple):
    """What one file says about its own top-level names. Holds no whole tree: a repo's worth
    of them is kept for the length of a run."""
    env: dict[str, Module | Name]
    defs: set[str]
    fields: dict[str, set[str]]
    methods: dict[str, set[str]]
    values: dict[str, ast.expr]  # module-level variable -> its annotation or its value
    returns: dict[str, ast.expr]  # function -> its return annotation
    outside: set[str]  # names imported from outside the repo


def _own(body: list[ast.AST]):
    """Every node of a scope, stopping at (but yielding) the scopes nested in it."""
    stack = list(reversed(body))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPES):
            stack.extend(reversed(list(ast.iter_child_nodes(node))))


class PyRefs:
    """`edges(path, text)` for any file of one revision. `read(path)` returns a tracked file's
    text, or None for one that is too large or not text; each file is read at most once."""

    def __init__(self, roots: dict[str, str], known: set[str],
                 read: Callable[[str], str | None]) -> None:
        self.roots, self.known, self.read = roots, known, read
        self._facts: dict[str, Facts | None] = {}

    def edges(self, path: str, text: str) -> list[dict]:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return []
        facts = self._facts[path] = self._gather(path, tree)
        calls: set[tuple[str, str]] = set()
        reads: set[str] = set()
        # (node, names in scope, the top-level function it is in)
        stack: list[tuple[ast.AST, dict, str]] = [(n, facts.env, "") for n in tree.body]
        top = {id(n) for n in tree.body}
        while stack:
            node, env, owner = stack.pop()
            if isinstance(node, (*_FUNCS, ast.Lambda)):
                body = node.body if isinstance(node.body, list) else [node.body]
                inner = self._scope(path, node, body, env)
                name = node.name if id(node) in top and isinstance(node, _FUNCS) else owner
                stack.extend((n, inner, name) for n in body)
                inside = {id(n) for n in body}
                stack.extend((n, env, owner) for n in ast.iter_child_nodes(node)
                             if id(n) not in inside)
                continue
            if isinstance(node, ast.Call) and owner:
                hit = self._called(node.func, env)
                if hit and hit.file != path:
                    calls.add((owner, f"{hit.file}::{hit.name}"))
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                cls = self._class_of(node.value, env)
                if cls and cls.file != path and node.attr in self._members(cls, "fields"):
                    reads.add(f"{cls.file}::{cls.name}.{node.attr}")
            stack.extend((n, env, owner) for n in ast.iter_child_nodes(node))
        return ([{"src": f"{path}::{fn}", "dst": dst, "type": "calls"} for fn, dst in sorted(calls)]
                + [{"src": path, "dst": dst, "type": "references"} for dst in sorted(reads)])

    # ── what a file defines ────────────────────────────────────────────────────
    def facts(self, path: str) -> Facts | None:
        if path not in self._facts:
            self._facts[path] = None
            text = self.read(path)
            if text is not None:
                try:
                    self._facts[path] = self._gather(path, ast.parse(text))
                except (SyntaxError, ValueError):
                    pass
        return self._facts[path]

    def _gather(self, path: str, tree: ast.Module) -> Facts:
        out = Facts({}, set(), {}, {}, {}, {}, set())
        for node in _own(tree.body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                bound = self._bind(path, node)
                out.env.update(bound)
                out.outside.update({a.asname or a.name.split(".")[0] for a in node.names} - set(bound))
            elif isinstance(node, _FUNCS):
                out.defs.add(node.name)
                if node.returns is not None:
                    out.returns[node.name] = node.returns
            elif isinstance(node, ast.ClassDef):
                out.defs.add(node.name)
                out.methods[node.name] = {m.name for m in node.body if isinstance(m, _FUNCS)}
                if not node.name.startswith("_"):  # the fields `owns` lists, and no others
                    out.fields[node.name] = {
                        t.id for m in node.body
                        for t in ([m.target] if isinstance(m, ast.AnnAssign)
                                  else m.targets if isinstance(m, ast.Assign) else [])
                        if isinstance(t, ast.Name) and not t.id.startswith("_")}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                out.values[node.target.id] = node.annotation
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        out.values[target.id] = node.value
        for name in (*out.defs, *out.values):
            out.env.setdefault(name, Name(path, name))
        return out

    def _bind(self, path: str, node: ast.Import | ast.ImportFrom) -> dict[str, Module | Name]:
        """The in-repo names an import statement brings in. External ones are left out."""
        out: dict[str, Module | Name] = {}
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                base = self._absolute(alias.name if alias.asname else head)
                if base is not None:
                    out[alias.asname or head] = Module(base)
            return out
        if node.level:
            pkg = posixpath.dirname(path)
            for _ in range(node.level - 1):
                if not pkg:
                    return out  # climbs above the repo root
                pkg = posixpath.dirname(pkg)
            base = posixpath.join(pkg, *(node.module or "").split(".")) if node.module else pkg
        else:
            base = self._absolute(node.module or "")
            if base is None:
                return out
        for alias in node.names:
            hit = self._attr(Module(base), alias.name) if alias.name != "*" else None
            if hit:
                out[alias.asname or alias.name] = hit
        return out

    def _absolute(self, dotted: str) -> str | None:
        head, *rest = dotted.split(".")
        return posixpath.join(self.roots[head], *rest) if head in self.roots else None

    def _file(self, base: str) -> str | None:
        return next((c for c in (f"{base}.py", posixpath.join(base, "__init__.py"))
                     if c in self.known), None)

    def _attr(self, mod: Module, name: str) -> Module | Name | None:
        """`mod.name`: a submodule, else a name in the module's file."""
        sub = posixpath.join(mod.base, name)
        if self._file(sub) and f"{mod.base}.py" not in self.known:
            return Module(sub)
        file = self._file(mod.base)
        return Name(file, name) if file else None

    # ── what an expression is ──────────────────────────────────────────────────
    def _scope(self, path: str, fn, body: list[ast.AST], env: dict) -> dict:
        """The names in scope inside `fn`: a local hides an import, a local import adds one."""
        args = fn.args
        hidden = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs,
                                  args.vararg, args.kwarg) if a}
        found: dict[str, Module | Name] = {}
        for node in _own(body):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                hidden |= {a.asname or a.name.split(".")[0] for a in node.names}
                found.update(self._bind(path, node))
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                hidden.add(node.id)
            elif isinstance(node, (*_FUNCS, ast.ClassDef)):
                hidden.add(node.name)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                hidden.add(node.name)
        if not hidden:
            return env
        return {**{k: v for k, v in env.items() if k not in hidden}, **found}

    def _resolve(self, node: ast.AST, env: dict) -> Module | Name | None:
        """The module or defined name a (dotted) name stands for."""
        if isinstance(node, ast.Name):
            hit = env.get(node.id)
        elif isinstance(node, ast.Attribute):
            left = self._resolve(node.value, env)
            hit = self._attr(left, node.attr) if isinstance(left, Module) else None
        else:
            return None
        for _ in range(_HOPS):
            if not isinstance(hit, Name):
                return hit
            facts = self.facts(hit.file)
            onward = facts.env.get(hit.name) if facts else None
            if onward is None and facts and hit.name in facts.outside:
                return None  # `cli.Path`: the module only imported it from outside the repo
            if onward is None or onward == hit:
                return hit  # defined there, or a file that does not say (`import *`)
            hit = onward
        return None

    def _called(self, func: ast.AST, env: dict) -> Name | None:
        hit = self._resolve(func, env)
        if isinstance(hit, Name):
            return hit
        if hit is None and isinstance(func, ast.Attribute):
            cls = self._resolve(func.value, env)
            if isinstance(cls, Name) and func.attr in self._members(cls, "methods"):
                return Name(cls.file, f"{cls.name}.{func.attr}")
        return None

    def _members(self, cls: Name, kind: str) -> set[str]:
        facts = self.facts(cls.file)
        return getattr(facts, kind).get(cls.name, set()) if facts else set()

    def _class_of(self, node: ast.AST, env: dict, hops: int = _HOPS) -> Name | None:
        """The class whose fields `node` has: a class, an instance, or a call that makes one."""
        if hops <= 0:
            return None
        made = isinstance(node, ast.Call)
        hit = self._resolve(node.func if made else node, env)
        facts = self.facts(hit.file) if isinstance(hit, Name) else None
        if facts is None:
            return None
        if hit.name in facts.methods:
            return hit
        onward = (facts.returns if made else facts.values).get(hit.name)
        if isinstance(onward, ast.Constant) and isinstance(onward.value, str):
            onward = self._quoted(onward.value)
        return self._class_of(onward, facts.env, hops - 1) if onward is not None else None

    @staticmethod
    def _quoted(text: str) -> ast.AST | None:
        """A quoted annotation: `-> "Settings"`."""
        try:
            return ast.parse(text, mode="eval").body
        except (SyntaxError, ValueError):
            return None
