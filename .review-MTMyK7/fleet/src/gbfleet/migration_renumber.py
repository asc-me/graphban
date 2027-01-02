"""Renumber new Alembic migrations onto the base head at merge time (GRPH-2608).

Builders write migrations in parallel. When a PR is about to merge and one of its new
migrations no longer chains off the base's single head — or its revision id or numbered
filename collides with the base — this rewrites those new migrations on the branch,
commits, and pushes. The caller waits for ``suite_green`` on that new head, the same
way a rebase-before-merge waits.

``heads_of`` is the same rule as ``propose.heads_of``. It is copied, not imported:
this module must not import ``propose`` (``propose`` imports it). A test pins the two
together so they cannot drift.

A migration file both the branch and the base added at the same path, with different
bodies, is the branch's own new migration and is renumbered like any other (GRPH-3528).
It is told from an edit by the merge-base, which does not have the path. A branch that
carries an older copy of a migration the base took from it (a squash merge) reads the
same way when the body changed since: the renumbered copy then fails the Postgres job,
and the item goes back as for any red run.

A migration that imports another migration's revision, or a branch that edits an
existing migration, is not rewritten. The reason starts with ``REFUSE_PREFIX`` so the
merger can hand it back to the builder unchanged. Anything else this cannot rewrite
mechanically returns ``action="none"`` and the caller's single-head check stands.

A renumber that moves the chain head also rewrites the range AGENTS.md states and runs the
two scripts that copy AGENTS.md into other files (GRPH-3511), or the new head fails the
docs test. A repository without that line, or without both scripts, is left alone. If the
rewritten line would conflict with a base that states the old number, the base is merged
into the branch first, under the renumber commit.
"""
from __future__ import annotations

import ast
import fnmatch
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_VERSIONS = "backend/alembic/versions"
# Same expressions as propose._REV / propose._DOWN. A numbered revision in this repo
# is the filename prefix (`revision: str = "0278"`), and a bare test fixture is
# `revision = "0002"`. Both have to match or a duplicate id collapses to one head.
_REV = re.compile(r"""^revision(?:\s*:\s*[^=]+)?\s*=\s*['"]([^'"]+)['"]""", re.M)
_DOWN = re.compile(r"""^down_revision(?:\s*:\s*[^=]+)?\s*=\s*(.+)$""", re.M)
_REVISES = re.compile(r"^(Revises:\s*)(\S+)", re.M)
_NUMBERED = re.compile(r"^(\d+)_(.+)\.py$")

REFUSE_PREFIX = "migration could not be renumbered"

_AGENTS = "AGENTS.md"
# The expression `tests/test_docs_sync.py` reads the stated head with.
_RANGE = re.compile(r"(currently 0001[–-])(\d+)")
_SCRIPTS = ("scripts/gen_subagents.py", "scripts/gen_playbooks.py")
#: Where those two scripts write.
_GENERATED = (".agents/", ".claude/", ".codex/", ".cursor/", "backend/scripts/gban_playbooks.json")


@dataclass(frozen=True)
class Attempt:
    """What ``renumber_for_merge`` did.

    ``none`` — nothing to rewrite, or not mechanically rewritable in a named way.
    The caller falls through to the single-head check. ``refused`` — a named case
    the builder has to fix; the caller bounces. ``pushed`` — a new head is on the
    branch; the caller waits for CI. ``held`` — the rewrite was not pushed; retry,
    do not bounce.
    """

    action: str
    reason: str = ""
    migration: str = ""
    sha: str = ""


@dataclass(frozen=True)
class Rewrite:
    old_path: str
    new_path: str
    source: str
    old_rev: str
    new_rev: str
    down: str


@dataclass(frozen=True)
class Plan:
    """A mechanical rewrite, or a named refusal. ``None`` from ``plan`` is neither."""

    rewrites: tuple[Rewrite, ...] = ()
    refused: str = ""
    migration: str = ""


def heads_of(files: dict[str, str]) -> list[str]:
    """Alembic heads of {path: source}: revisions no other revision names as its parent.

    The same rule as ``propose.heads_of``. Two files that declare the same revision id
    collapse to one head here — Alembic would still reject the tree — so a caller must
    not treat a single head as proof the ids are unique.
    """
    revs: set[str] = set()
    parents: set[str] = set()
    for src in files.values():
        match = _REV.search(src)
        if not match:
            continue
        revs.add(match.group(1))
        down = _DOWN.search(src)
        if down:
            parents.update(re.findall(r"""['"]([^'"]+)['"]""", down.group(1)))
    return sorted(revs - parents)


def imports_other_revision(source: str) -> bool:
    """True when ``source`` imports another migration module.

    ``from alembic import op`` and ``depends_on = None`` are ordinary. An import whose
    module has a ``versions`` segment, ``importlib.import_module`` of a string that
    contains ``versions``, or any relative import, is a migration reaching into another
    revision. Those cannot be renamed by editing one assignment.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _imports_by_regex(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(_versions_module(alias.name) for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                return True
            if _versions_module(node.module or ""):
                return True
        elif isinstance(node, ast.Call) and _import_module_versions(node):
            return True
    return False


def new_on_branch(base_files: dict[str, str], head_files: dict[str, str],
                  fork_files: dict[str, str] | None = None) -> list[str]:
    """The migrations ``head_files`` adds: paths the base does not have.

    With ``fork_files`` (the tree at the merge-base), a path both sides added with different
    bodies is also the branch's own new migration (GRPH-3528). The same bytes on both sides
    are one migration. The same body with other revision lines is the base's migration at
    another place in the chain: an edit, like a path the merge-base already has.
    """
    return [p for p in head_files
            if p not in base_files
            or (fork_files is not None and p not in fork_files
                and _body(head_files[p]) != _body(base_files[p]))]


def plan(base_files: dict[str, str], head_files: dict[str, str],
         fork_files: dict[str, str] | None = None) -> Plan | None:
    """How to chain ``head_files``' new migrations onto ``base_files``' single head.

    ``None`` when there is nothing to do, the base does not have exactly one head, or
    the rewrite cannot be done mechanically without one of the two named refusals.
    A ``Plan`` with ``refused`` set names the migration and starts with ``REFUSE_PREFIX``.
    A ``Plan`` with rewrites, applied onto ``base_files``, has exactly one head.
    ``fork_files`` is the merge-base's tree; see ``new_on_branch``.
    """
    base_heads = heads_of(base_files)
    if len(base_heads) != 1:
        return None
    base_head = base_heads[0]
    added = new_on_branch(base_files, head_files, fork_files)
    edited = [p for p in head_files
              if p in base_files and head_files[p] != base_files[p] and p not in added]
    if not added and not edited:
        return None
    if not _rewrite_needed(base_files, head_files, added, base_head):
        return None
    if edited:
        path = sorted(edited)[0]
        return Plan(refused=f"{REFUSE_PREFIX}: {path} two branches edit the same existing migration",
                    migration=path)
    built = _build(base_files, head_files, added, base_head)
    if built is None or isinstance(built, Plan):
        return built
    # The base's files all stay: an old path the base also has is the base's own migration.
    merged = dict(base_files)
    for rewrite in built:
        merged[rewrite.new_path] = rewrite.source
    if len(heads_of(merged)) != 1:
        return None
    return Plan(rewrites=tuple(built))


def standing(base_files: dict[str, str], head_files: dict[str, str],
             fork_files: dict[str, str] | None = None) -> tuple[str, Plan | None]:
    """Where a branch's new migrations stand against the base (GRPH-3528).

    ``("none", None)``: it adds no migration. ``("fits", None)``: they chain off the base's
    single head. ``("clashes", plan)``: ``renumber_for_merge`` would rewrite or refuse.
    ``("unknown", None)``: anything else; the single-head check at merge stands.
    ``fork_files`` is the merge-base's tree; see ``new_on_branch``.
    """
    added = {p: head_files[p] for p in new_on_branch(base_files, head_files, fork_files)}
    if not added:
        return "none", None
    planned = plan(base_files, head_files, fork_files)
    if planned is not None:
        return "clashes", planned
    if any(p in base_files for p in added):
        # The base's file at that path is another migration, and no rewrite was planned.
        return "unknown", None
    if len(heads_of(base_files)) == 1 and len(heads_of({**base_files, **added})) == 1:
        return "fits", None
    return "unknown", None


def fork_versions(repo: Path | str, base_rev: str, head_sha: str,
                  base_files: dict[str, str], head_files: dict[str, str]) -> dict[str, str] | None:
    """The migrations at the merge-base of ``base_rev`` and ``head_sha``, for ``new_on_branch``.

    None when git cannot say, and when no path has different contents on the two sides:
    the merge-base decides nothing then, and its tree is not read.
    """
    if not any(p in base_files and src != base_files[p] for p, src in head_files.items()):
        return None
    if not base_rev or not head_sha or not _is_repo(repo):
        return None
    fork = _run(repo, "merge-base", base_rev, head_sha)
    if fork is None or fork.returncode != 0 or not (fork.stdout or "").strip():
        return None
    return versions_at(repo, fork.stdout.strip())


def renumber_for_merge(repo: Path, base_rev: str, head_sha: str, branch: str) -> Attempt:
    """Rewrite ``branch`` so its new migrations chain off ``base_rev``, and push that commit.

    The commit is made in a throwaway worktree at ``head_sha``, so the caller's checkout
    stays put. A missing object, a base that is not a single head, or a migration this
    cannot rewrite mechanically is ``action="none"`` — the caller's head check still
    runs. A push that does not land is ``held`` and does not start with ``REFUSE_PREFIX``.
    """
    repo = Path(repo)
    if not branch or not head_sha or not base_rev or not _is_repo(repo):
        return Attempt("none")
    try:
        base_files = versions_at(repo, base_rev)
        head_files = versions_at(repo, head_sha)
        if base_files is None or head_files is None:
            return Attempt("none")
        if _deleted_migration(repo, base_rev, head_sha):
            return Attempt("none")
        fork_files = fork_versions(repo, base_rev, head_sha, base_files, head_files)
        planned = plan(base_files, head_files, fork_files)
    except (OSError, subprocess.SubprocessError):
        return Attempt("none")
    if planned is None:
        return Attempt("none")
    if planned.refused:
        return Attempt("refused", reason=planned.refused, migration=planned.migration)
    sha, err, restated = _commit(repo, head_sha, planned.rewrites)
    if sha and restated and _conflicts(repo, base_rev, sha):
        # The base states the old head and the branch now states the new one: put the
        # base under the rewrite. A base that does not merge is left for the merger's
        # conflict path, with the plain renumber pushed.
        merged, merge_err, _ = _commit(repo, head_sha, planned.rewrites, merge=base_rev)
        if merged:
            sha = merged
        elif merge_err != _NO_MERGE:
            sha, err = "", merge_err
    if not sha:
        return Attempt("held", reason=f"migration renumber was not pushed: {err}")
    pushed, err = _push(repo, sha, branch)
    if not pushed:
        return Attempt("held", reason=f"migration renumber was not pushed: {err}")
    _follow(repo, branch, head_sha, sha)
    return Attempt("pushed", sha=sha)


def renumber_only(repo: Path | str, old: str, new: str, paths, base: str) -> bool:
    """True when the move from ``old`` to ``new`` is only a mechanical migration renumber.

    The sign-off exemption beside ``paths_unchanged`` (GRPH-1032). Empty paths, no
    migration touchpoint, or an unreadable tree is False — the same answer as
    ``paths_unchanged``, because "we did not look" is not "nothing changed".

    Migration bodies are compared with the revision assignment, the down_revision
    assignment, and a ``Revises:`` line removed, paired by filename slug. A real
    ``upgrade()`` / ``downgrade()`` edit fails. Non-migration touchpoints must be
    byte-identical, or be exactly the range restatement. The files that restatement
    writes are checked even when ``new`` left them identical to ``old``: a stale
    generated copy is not in the diff, and it is not what the scripts produce.
    That check runs when the touchpoints name only the migration, so an extra line
    of AGENTS.md is still not a renumber. A repository with no range line, or
    without both scripts, has nothing to restate. A file on ``new`` whose slug was
    not on ``old`` must be the same path and bytes on ``base`` — a later rebase
    inherits the base's migrations, and that is not a new review. The stored
    down_revision is not required to equal the current base head: a base that
    moved again is the next rewrite, not a human edit.
    """
    clean = [p.strip() for p in (paths or []) if isinstance(p, str) and p.strip()]
    if not clean or not (old or "").strip() or not (new or "").strip():
        return False
    migration = [p for p in clean if _migration_touchpoint(p)]
    other = [p for p in clean if p not in migration]
    if not migration:
        return False
    try:
        old_files = versions_at(repo, old)
        new_files = versions_at(repo, new)
    except (OSError, subprocess.SubprocessError):
        return False
    if old_files is None or new_files is None:
        return False
    old_by = _by_slug(old_files)
    new_by = _by_slug(new_files)
    if set(old_by) - set(new_by):
        return False
    for slug, rows in old_by.items():
        news = new_by.get(slug) or []
        if len(rows) != 1 or len(news) != 1:
            return False
        if _body(rows[0][1]) != _body(news[0][1]):
            return False
    base_files: dict[str, str] | None = None
    for path, src in new_files.items():
        if _slug(path) in old_by:
            continue
        if base_files is None:
            try:
                base_files = versions_at(repo, base) if base else None
            except (OSError, subprocess.SubprocessError):
                return False
        if base_files is None or base_files.get(path) != src:
            return False
    listed: list[str] = []
    if other:
        from .worktree import paths_unchanged
        if not paths_unchanged(repo, old, new, other):
            changed = _diff_names(repo, old, new, other)
            if changed is None or not changed or any(not _doc_path(p) for p in changed):
                return False
            listed = changed
    return _only_restated(repo, old, new, base, listed, new_files)


def _is_repo(repo: Path | str) -> bool:
    """A checkout or worktree. A missing path is not a repo git should be asked about."""
    path = Path(repo)
    return path.is_dir() and (path / ".git").exists()


def versions_at(repo: Path | str, rev: str) -> dict[str, str] | None:
    """``{path: source}`` of ``rev``'s version files, or None when git cannot say.

    An empty versions directory is ``{}``, not None: nothing to read is an answer,
    and an unresolvable revision is not.
    """
    if not rev or not _is_repo(repo):
        return None
    names = _run(repo, "ls-tree", "-r", "--name-only", rev, "--", _VERSIONS + "/")
    if names is None or names.returncode != 0:
        return None
    files: dict[str, str] = {}
    for name in names.stdout.split():
        if not name.endswith(".py"):
            continue
        blob = _run(repo, "show", f"{rev}:{name}")
        if blob is None or blob.returncode != 0:
            return None
        files[name] = blob.stdout
    return files


def rewrite_source(src: str, new_rev: str, new_down: str) -> str | None:
    """Replace the one revision id and the one down_revision value. None if not exactly one of each."""
    revs = list(_REV.finditer(src))
    downs = list(_DOWN.finditer(src))
    if len(revs) != 1 or len(downs) != 1:
        return None
    rev = revs[0]
    src = src[:rev.start(1)] + new_rev + src[rev.end(1):]
    downs = list(_DOWN.finditer(src))
    if len(downs) != 1:
        return None
    down = downs[0]
    src = src[:down.start(1)] + f'"{new_down}"' + src[down.end(1):]
    return _REVISES.sub(lambda match: match.group(1) + new_down, src, count=1)


# ---- parsing and the rewrite plan -------------------------------------------------------------


def _versions_module(name: str) -> bool:
    return "versions" in [part for part in name.split(".") if part]


def _import_module_versions(node: ast.Call) -> bool:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name != "import_module" or not node.args:
        return False
    arg = node.args[0]
    return isinstance(arg, ast.Constant) and isinstance(arg.value, str) and "versions" in arg.value


def _imports_by_regex(source: str) -> bool:
    """SyntaxError fallback: a ``from`` / ``import`` line that names ``versions``, or a relative import."""
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("from .", "import .")):
            return True
        if stripped.startswith(("from ", "import ")) and "versions" in stripped:
            return True
    return False


def _rev_of(src: str) -> str | None:
    match = _REV.search(src)
    return match.group(1) if match else None


def _parents_of(src: str) -> list[str] | None:
    """Quoted down_revision parents, ``[]`` when it is None, or None when the line is missing
    or names more than one parent (a merge revision this does not re-chain)."""
    match = _DOWN.search(src)
    if not match:
        return None
    quoted = re.findall(r"""['"]([^'"]+)['"]""", match.group(1))
    if len(quoted) > 1:
        return None
    return quoted


def _numbered(path: str) -> tuple[str, str] | None:
    match = _NUMBERED.match(Path(path).name)
    if not match:
        return None
    return match.group(1), match.group(2)


def _slug(path: str) -> str:
    name = Path(path).name
    match = re.match(r"^\d+_(.+)$", name)
    return match.group(1) if match else name


def _num(path: str) -> int:
    numbered = _numbered(path)
    return int(numbered[0]) if numbered else 10**9


def _body(src: str) -> str:
    src = _REV.sub("", src)
    src = _DOWN.sub("", src)
    return re.sub(r"^Revises:.*\n?", "", src, flags=re.M)


def _by_slug(files: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {}
    for path, src in files.items():
        out.setdefault(_slug(path), []).append((path, src))
    return out


def _migration_touchpoint(path: str) -> bool:
    cleaned = path.strip().rstrip("/")
    if cleaned == _VERSIONS or cleaned.startswith(_VERSIONS + "/"):
        return True
    return fnmatch.fnmatch(_VERSIONS + "/0001_x.py", cleaned)


def _rewrite_needed(base_files: dict[str, str], head_files: dict[str, str],
                    added: list[str], base_head: str) -> bool:
    """Stale root, a revision or filename collision, or a merged tree with two heads.

    ``heads_of`` collapses two files that share a revision id into one head, so the
    collision is its own trigger. A chain that already sits on the base head, with no
    collision and one merged head, is a clean PR and is not rewritten.
    """
    base_revs = {_rev_of(src) for src in base_files.values()}
    base_revs.discard(None)
    base_numbers = {int(n[0]) for p in base_files if (n := _numbered(p))}
    for path in added:
        if path in base_files:
            return True
        rev = _rev_of(head_files[path])
        if rev and rev in base_revs:
            return True
        numbered = _numbered(path)
        if numbered and int(numbered[0]) in base_numbers:
            return True
    if len(heads_of({**base_files, **head_files})) > 1:
        return True
    for path in added:
        parents = _parents_of(head_files[path])
        if parents is None:
            continue
        if not parents or parents[0] != base_head:
            # A parent that is another added file is this branch's own chain, not a stale root.
            if parents and _unique_added(added, head_files, parents[0]) is not None:
                continue
            return True
    return False


def _unique_added(added: list[str], head_files: dict[str, str], rev: str) -> str | None:
    matches = [p for p in added if _rev_of(head_files[p]) == rev]
    return matches[0] if len(matches) == 1 else None


def _build(base_files: dict[str, str], head_files: dict[str, str],
           added: list[str], base_head: str) -> list[Rewrite] | Plan | None:
    parent: dict[str, str | None] = {}
    for path in added:
        src = head_files[path]
        # Checked before the parse refusals: an import is a named bounce even when the
        # rest of the file would also be awkward to rewrite. A file that does not import
        # and cannot be parsed falls through to None, and the single-head check stands.
        if imports_other_revision(src):
            return Plan(
                refused=f"{REFUSE_PREFIX}: {path} imports another migration's revision",
                migration=path)
        if _rev_of(src) is None:
            return None
        parents = _parents_of(src)
        if parents is None:
            return None
        if not parents:
            parent[path] = None
            continue
        parent[path] = _unique_added(added, head_files, parents[0])
    if _cyclic(parent):
        return None
    order = _order(parent)
    if order is None:
        return None
    return _assign(base_files, head_files, order, parent, base_head)


def _cyclic(parent: dict[str, str | None]) -> bool:
    for start in parent:
        seen: set[str] = set()
        cur: str | None = start
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            cur = parent.get(cur)
    return False


def _order(parent: dict[str, str | None]) -> list[str] | None:
    """Roots in (number, path) order, each followed by its own chain. None on a cycle."""
    order: list[str] = []
    seen: set[str] = set()

    def walk(node: str) -> bool:
        kids = sorted((c for c, par in parent.items() if par == node), key=lambda c: (_num(c), c))
        for kid in kids:
            if kid in seen:
                return False
            seen.add(kid)
            order.append(kid)
            if not walk(kid):
                return False
        return True

    roots = sorted((p for p, par in parent.items() if par is None), key=lambda p: (_num(p), p))
    for root in roots:
        if root in seen:
            continue
        seen.add(root)
        order.append(root)
        if not walk(root):
            return None
    if len(order) != len(parent):
        return None
    return order


def _assign(base_files: dict[str, str], head_files: dict[str, str], order: list[str],
            parent: dict[str, str | None], base_head: str) -> list[Rewrite] | None:
    used_revs = {rev for src in base_files.values() if (rev := _rev_of(src))}
    used_numbers = {int(n[0]) for p in base_files if (n := _numbered(p))}
    used_paths = set(base_files)
    widths = [len(n[0]) for p in base_files if (n := _numbered(p))]
    width = max(widths + [4])
    cursor = (max(used_numbers) + 1) if used_numbers else 1
    assigned: dict[str, str] = {}
    rewrites: list[Rewrite] = []
    seen_root = False
    prev = ""
    for path in order:
        src = head_files[path]
        old_rev = _rev_of(src) or ""
        par = parent[path]
        if par is not None and par in assigned:
            down = assigned[par]
        elif par is None and not seen_root:
            down = base_head
            seen_root = True
        elif par is None and prev:
            down = prev
        else:
            return None
        numbered = _numbered(path)
        collides = (old_rev in used_revs or path in used_paths
                    or (numbered is not None and int(numbered[0]) in used_numbers))
        if collides:
            if numbered is None:
                # A hash revision has no filename number to give the next free slot.
                return None
            allocated = _alloc(cursor, width, numbered[1], used_revs, used_numbers, used_paths)
            if allocated is None:
                return None
            new_rev, new_path, cursor = allocated
        else:
            new_rev, new_path = old_rev, path
        rewritten = rewrite_source(src, new_rev, down)
        if rewritten is None:
            return None
        used_revs.add(new_rev)
        used_paths.add(new_path)
        got = _numbered(new_path)
        if got:
            used_numbers.add(int(got[0]))
        assigned[path] = new_rev
        prev = new_rev
        rewrites.append(Rewrite(old_path=path, new_path=new_path, source=rewritten,
                                old_rev=old_rev, new_rev=new_rev, down=down))
    if not any(rw.new_path != rw.old_path or rw.source != head_files[rw.old_path] for rw in rewrites):
        return None
    return rewrites


def _alloc(cursor: int, width: int, slug: str, used_revs: set[str], used_numbers: set[int],
           used_paths: set[str]) -> tuple[str, str, int] | None:
    number = cursor
    for _ in range(10000):
        token = f"{number:0{width}d}"
        path = f"{_VERSIONS}/{token}_{slug}.py"
        number += 1
        if token in used_revs or int(token) in used_numbers or path in used_paths:
            continue
        return token, path, number
    return None


# ---- git: read, commit in a throwaway worktree, push ------------------------------------------


def _run(repo: Path | str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return None


def _deleted_migration(repo: Path, base_rev: str, head_sha: str) -> bool:
    """True when the branch deletes a migration that existed at the merge-base.

    A file present on the base and absent on the branch is the branch being behind,
    not a deletion, and is not this. A real deletion is not one of the two named
    refusals: the caller leaves it to the single-head check.
    """
    base = _run(repo, "merge-base", base_rev, head_sha)
    if base is None or base.returncode != 0 or not (base.stdout or "").strip():
        return False
    diff = _run(repo, "diff", "--diff-filter=D", "--name-only",
                base.stdout.strip(), head_sha, "--", _VERSIONS + "/")
    if diff is None or diff.returncode != 0:
        return False
    return any(line.strip().endswith(".py") for line in diff.stdout.splitlines())


# ---- the range AGENTS.md states, and the files generated from it (GRPH-3511) -------------------

_NO_MERGE = "the base does not merge into the PR head"


def _head_number(paths) -> str:
    """The highest filename number, as the docs test reads it. "" when none is numbered."""
    numbers = [n[0] for p in paths if (n := _numbered(p))]
    return max(numbers, key=int) if numbers else ""


def _restate(text: str, head: str) -> str:
    return _RANGE.sub(lambda match: match.group(1) + head, text, count=1)


def _restate_docs(wt: Path, head: str) -> tuple[bool, str]:
    """State ``head`` in ``wt``'s AGENTS.md and regenerate from it. ``(changed, error)``."""
    agents = wt / _AGENTS
    if not head or not agents.is_file() or not all((wt / s).is_file() for s in _SCRIPTS):
        return False, ""
    text = agents.read_bytes().decode("utf-8", errors="surrogateescape")
    stated = _restate(text, head)
    if stated == text:
        return False, ""
    agents.write_bytes(stated.encode("utf-8", errors="surrogateescape"))
    for script in _SCRIPTS:
        try:
            done = subprocess.run([sys.executable, "-I", "-B", script], cwd=str(wt),
                                  capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            return True, f"{script} did not run: {exc}"[:200]
        if done.returncode != 0:
            return True, f"{script} failed: {_last(done, f'exit {done.returncode}')}"
    return True, ""


def _doc_path(path: str) -> bool:
    return path == _AGENTS or path.startswith(_GENERATED)


def _nul_names(blob: str) -> list[str]:
    return [name for name in blob.split("\0") if name]


def _diff_names(repo: Path | str, old: str, new: str, paths: list[str]) -> list[str] | None:
    diff = _run(repo, "diff", "--name-only", "--no-renames", "-z", old, new, "--", *paths)
    if diff is None or diff.returncode != 0:
        return None
    return _nul_names(diff.stdout)


def _replay_base(wt: Path, old: str, new: str, base: str) -> bool:
    """Reproduce the merge under the rewrite, using only the base already in new."""
    before = _run(wt, "merge-base", old, base)
    after = _run(wt, "merge-base", new, base)
    if not before or before.returncode or not after or after.returncode:
        return False
    if before.stdout == after.stdout:
        return True
    merged = _run(wt, "merge-tree", "--write-tree", "--no-messages", old, after.stdout.strip())
    if not merged or merged.returncode:
        return False
    loaded = _run(wt, "read-tree", "--reset", "-u", merged.stdout.strip())
    return loaded is not None and loaded.returncode == 0


def _only_restated(repo: Path | str, old: str, new: str, base: str, listed: list[str],
                   new_files: dict[str, str]) -> bool:
    """True when the docs match the restated tree, or there is nothing to restate.

    Replay any base merge on the reviewed tree before running its generators. Compare
    the staged docs with ``new`` so Git applies the same line-ending conversion as the
    push. A stale copy identical to ``old`` is absent from the old-to-new diff (GRPH-3511).
    A repository with no range line, or without both scripts, has nothing to restate.
    """
    head = _head_number(new_files)
    if not head:
        return not listed
    parent = Path(tempfile.mkdtemp(prefix="gb-renumber-"))
    wt = parent / "wt"
    try:
        added = _run(repo, "worktree", "add", "--detach", "-q", str(wt), old)
        if added is None or added.returncode != 0:
            return False
        if base and not _replay_base(wt, old, new, base):
            return False
        restated, err = _restate_docs(wt, head)
        if err or not restated:
            return not err and not listed
        staged = _run(wt, "add", "-A")
        if staged is None or staged.returncode != 0:
            return False
        diff = _run(wt, "diff", "--cached", "--quiet", new, "--", _AGENTS, *_GENERATED)
        return diff is not None and diff.returncode == 0
    except OSError:
        return False
    finally:
        _run(repo, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(parent, ignore_errors=True)


def _conflicts(repo: Path, base_rev: str, sha: str) -> bool:
    done = _run(repo, "merge-tree", "--write-tree", base_rev, sha)
    return done is not None and done.returncode == 1


def _commit(repo: Path, head_sha: str, rewrites: tuple[Rewrite, ...],
            merge: str = "") -> tuple[str, str, bool]:
    """``(sha, error, restated)``. ``merge`` is a revision merged in before the rewrite."""
    parent = Path(tempfile.mkdtemp(prefix="gb-renumber-"))
    wt = parent / "wt"
    from .worktree import _identity_env
    env = _identity_env(repo)
    env["GIT_EDITOR"] = "true"
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        added = _run_env(repo, env, "worktree", "add", "--detach", "-q", str(wt), head_sha)
        if added is None or added.returncode != 0:
            return "", _last(added, "could not check out the PR head"), False
        if merge:
            joined = _run_env(wt, env, "-c", "commit.gpgsign=false", "-c", "rerere.enabled=false",
                              "merge", "--no-ff", "--no-edit", "-q", merge)
            if joined is None or joined.returncode != 0:
                return "", _NO_MERGE, False
        for rewrite in rewrites:
            old = wt / rewrite.old_path
            new = wt / rewrite.new_path
            if old.exists() and old.resolve() != new.resolve():
                old.unlink()
            new.parent.mkdir(parents=True, exist_ok=True)
            new.write_text(rewrite.source)
        names = (wt / _VERSIONS).glob("*.py")
        restated, err = _restate_docs(wt, _head_number(p.name for p in names))
        if err:
            return "", err, restated
        # A fresh worktree: everything changed in it is the rewrite or what the scripts wrote.
        staged = _run_env(wt, env, "add", "-A")
        if staged is None or staged.returncode != 0:
            return "", _last(staged, "could not stage the renumbered migrations"), restated
        lines = [f"{rw.old_path} -> {rw.new_path} down_revision {rw.down}" for rw in rewrites]
        message = "Renumber migrations onto the base head (gbfleet)\n\n" + "\n".join(lines)
        committed = _run_env(wt, env, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
        if committed is None or committed.returncode != 0:
            return "", _last(committed, "could not commit the renumber"), restated
        tip = _run(wt, "rev-parse", "HEAD")
        if tip is None or tip.returncode != 0 or not (tip.stdout or "").strip():
            return "", "the renumbered worktree has no commit", restated
        return tip.stdout.strip(), "", restated
    finally:
        _run(repo, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(parent, ignore_errors=True)


def _push(repo: Path, sha: str, branch: str) -> tuple[bool, str]:
    remotes = _run(repo, "remote")
    names = (remotes.stdout or "").split() if remotes and remotes.returncode == 0 else []
    remote = "origin" if "origin" in names else (names[0] if names else "")
    if not remote:
        return False, "the repo has no remote to push the renumber to"
    pushed = _run(repo, "push", remote, f"{sha}:refs/heads/{branch}")
    if pushed is None or pushed.returncode != 0:
        return False, _last(pushed, "git push failed")
    return True, ""


def _follow(repo: Path, branch: str, old: str, new: str) -> None:
    """Move the local ``branch`` with the push, so rework after a bounce resumes on it (GRPH-3571).

    Only a branch still at ``old`` and checked out nowhere: one with commits of its own,
    or under a worktree, is left.
    """
    from .worktree import _checkout_of
    if _checkout_of(repo, branch) is None:
        # The old value makes git refuse when the branch is anywhere else.
        _run(repo, "update-ref", f"refs/heads/{branch}", new, old)


def _run_env(repo: Path | str, env: dict, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, env=env)
    except (OSError, subprocess.SubprocessError):
        return None


def _last(proc: subprocess.CompletedProcess | None, fallback: str) -> str:
    if proc is None:
        return fallback
    for blob in (proc.stderr, proc.stdout):
        lines = [ln.strip() for ln in (blob or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1][:200]
    return fallback
