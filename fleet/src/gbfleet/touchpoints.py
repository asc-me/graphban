"""What a worker actually changed, measured off the worktree it changed it in.

PRD-22 S5 / P30 D10. One worker, one worktree, one branch means the diff boundary is
already exact: everything on that branch since it was cut is this worker's doing and
nothing else is.

**This module measures and reports. It does not patch the item.** The supervisor's
allowlist is still two reads (PRD-22 §4 / P30 G5). Write-back is done by whoever has
standing — `gbagent` during the run, `until` (planner) after a reap — via
`gbfleet.record.measured`. The server unions, so the client sends this reap's measured
paths only. Empty is reported as `touched: []` on the child record and is not a write:
wiping declared paths would read as "no collision".

Walk step 17 still has both operands: the child record's `touched` is the measurement,
the item's stored prediction stays (unioned with later measurements). The comparison
that overwrite would have collapsed is why the server unions rather than replaces.
"""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import replace
from pathlib import Path

from . import ts_symbols
from .worktree import Worktree, branch_rev, default_ref, is_ancestor, is_seat_relative, remote_for

# New-side hunk: `@@ -old +start[,count] @@`. A count of 0 is a deletion.
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _git_merge_base(repo, a: str, b: str) -> str:
    proc = subprocess.run(["git", "merge-base", a, b],
                          cwd=str(repo), capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def own_base(tree: Worktree) -> str:
    """The commit this branch's own work is counted from (GRPH-1376, GRPH-2888).

    `tree.base` is where the branch was cut, or, on a resumed branch, the trunk commit the
    resume meant to merge. Where that merge would conflict it is left to the child, so until
    the child commits it `tree.base` is not in the branch at all, and a diff from it lists
    everything the trunk changed as though this branch had reverted it. So the start is the
    newest commit of `tree.base` the branch really holds.

    Once the branch has merged the trunk, a diff from there also holds every file the trunk
    changed in between, none of it this worker's. The merge-base with the trunk ref is the
    newest commit the branch shares with trunk, and it is used unless the start already
    contains it, i.e. unless the branch took no trunk commit since. That covers a base that
    is the branch's own earlier head (a salvage resume), which no trunk commit descends from.
    With no remote, no trunk ref or no merge-base, the start stands.
    """
    start = _git_merge_base(tree.repo, tree.base, branch_rev(tree.repo, tree.branch)) or tree.base
    ref = default_ref(tree.repo, remote_for(tree.repo))
    shared = _git_merge_base(tree.repo, ref, branch_rev(tree.repo, tree.branch)) if ref else ""
    if not shared or is_ancestor(tree.repo, shared, start):
        return start
    return shared


def measure(tree: Worktree) -> list[str]:
    """Files this worker changed, from the commit its own work starts at (`own_base`).

    Read from the BRANCH rather than the working directory, so it still answers after
    the worktree has been reaped — which is when the answer is wanted, and after salvage
    has committed whatever was left uncommitted.

    Seat files are excluded. They are the supervisor's own doing, they are credentials,
    and reporting them as work a worker touched would be wrong twice over.
    """
    if not tree.base:
        # No fixed point, so no honest measurement. Returning [] here would read as "this
        # worker changed nothing", which is a claim rather than an absence of one.
        raise ValueError(
            f"{tree.branch} has no recorded base commit, so its diff cannot be measured "
            "against anything"
        )

    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{own_base(tree)}..{branch_rev(tree.repo, tree.branch)}"],
        cwd=str(tree.repo),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"could not diff {tree.branch}: {proc.stderr.strip()}")

    changed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return sorted(f for f in changed if not is_seat_relative(f))


def pushed_diff(tree: Worktree, branch: str = "") -> dict | None:
    """The three-dot diff of one pushed branch, or None when git cannot be read.

    None is not an empty diff. The caller omits the field and the reservation stays
    whole: a failed read must never free a file (GRPH-2611). An empty `files` list
    is a diff that was read and changed nothing of this branch's own.

    The left side is the trunk merge-base (`own_base`), the same point
    `gbfleet check-touchpoints` measures from. `cut...head` would count commits the
    branch picked up by merging main. Seat files are excluded. A deletion is stored
    as `[start, start - 1]` so the server treats that line as unplaced and keeps
    the file.
    """
    try:
        return _pushed_diff(tree, branch)
    except Exception:  # noqa: BLE001 — unreadable stays reserved
        return None


def _pushed_diff(tree: Worktree, branch: str) -> dict | None:
    branch = branch or tree.branch
    if not tree.base or not branch:
        return None
    stand = tree if branch == tree.branch else replace(tree, branch=branch)
    left = own_base(stand)
    if not left:
        return None
    spec = f"{left}...{branch_rev(tree.repo, branch)}"
    names = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--name-status", spec],
        cwd=str(tree.repo), capture_output=True, text=True,
    )
    if names.returncode != 0:
        return None
    patch = subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "-U0", spec],
        cwd=str(tree.repo), capture_output=True, text=True,
    )
    if patch.returncode != 0:
        return None
    files = _status_paths(names.stdout)
    return {"files": files, "hunks": _hunks(patch.stdout, set(files))}


def _status_paths(text: str) -> list[str]:
    """Every path a name-status line names, rename and copy included.

    A rename touches both sides. Listing only the new name would free the old
    path, and a file is freed only when the diff does not touch it at all.
    """
    out: list[str] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        for raw in parts[1:]:
            path = raw.strip()
            if len(path) >= 2 and path[0] == path[-1] == '"':
                path = path[1:-1]
            if path and not is_seat_relative(path) and path not in out:
                out.append(path)
    return sorted(out)


def _hunks(patch: str, files: set[str]) -> dict[str, list[list[int]]]:
    current = ""
    out: dict[str, list[list[int]]] = {}
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            continue
        if line.startswith("+++ "):
            current = ""
            continue
        match = _HUNK.match(line)
        if not match or current not in files:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count <= 0:
            out.setdefault(current, []).append([start, start - 1])
        else:
            out.setdefault(current, []).append([start, start + count - 1])
    return out


def including_stream(adapter: str, git_paths: list[str], stdout: str) -> list[str]:
    """Union git-diff with a vendor stream parser, if the adapter has one.

    Git-diff is ground truth (shell writes, not just tool calls). The stream is extra
    capture — Cursor writeToolCall (GRPH-215) — and empty extra is not a write.
    """
    from .adapters import ADAPTERS

    impl = ADAPTERS.get(adapter)
    extra = impl.stream_touched(stdout) if impl is not None else []
    if not extra:
        return list(git_paths)
    return sorted(set(git_paths) | set(extra))


def _new_side_lines(diff: str) -> list[int]:
    """Line numbers on the new side of a unified diff. A deletion touches its start line."""
    lines: list[int] = []
    for raw in diff.splitlines():
        match = _HUNK.match(raw)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        if count <= 0:
            # 0 when the file's first lines went: outside every symbol, so the whole file.
            # Dropping it let an import removed beside an edit in `foo` read as `foo` alone.
            lines.append(start)
            continue
        lines.extend(range(start, start + count))
    return lines


def _symbol_ranges(path: str, text: str) -> list[tuple[str, int, int]] | None:
    """Top-level functions and classes as `(name, start, end)`, or None on a parse error.

    A TS/JS file is read by `ts_symbols`, which also names exported consts (GRPH-2923).

    Private ones count too (GRPH-2813): skipping a leading `_` made a change in one private
    helper reserve its whole file. This records what changed; whether the code map can place
    the name is the server's question. The range is the whole def, so a method change
    belongs to its class. None means the file could not be parsed, which the caller records
    as the whole file.
    """
    if path.lower().endswith(ts_symbols.SUFFIXES):
        return ts_symbols.ranges(path, text)
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    out: list[tuple[str, int, int]] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        end = node.end_lineno or node.lineno
        out.append((node.name, node.lineno, end))
    return out


def diff_symbols(tree: Worktree) -> list[str] | None:
    """`path::name` (or the whole file) for each Python, TypeScript or JavaScript file this
    branch changed.

    None when the diff cannot be read. The caller records nothing then: a failed read
    must not look like "no symbols changed" (GRPH-2609). An empty list means the diff
    was read and no such file is in it — every other file is the file measure's job, not
    this one's.

    A changed line inside a top-level function or class, private or not, or an exported TS/JS
    const, records `path::name`, the tightest such range. A changed line outside every one of
    them, a file that does not parse, or a file with no such symbol records the whole file.
    The code map has no line numbers, so the mapping is local; a name the map cannot place is
    the whole file again when the server clusters.
    """
    if not tree.base:
        return None
    base = own_base(tree)
    rev = branch_rev(tree.repo, tree.branch)
    spec = f"{base}..{rev}"
    names = subprocess.run(
        ["git", "diff", "--name-only", spec],
        cwd=str(tree.repo), capture_output=True, text=True,
    )
    if names.returncode != 0:
        return None
    changed = [line.strip() for line in names.stdout.splitlines() if line.strip()]
    out: list[str] = []
    seen: set[str] = set()

    def add(path: str) -> None:
        if path not in seen:
            seen.add(path)
            out.append(path)

    for path in changed:
        if is_seat_relative(path) or not path.lower().endswith(
                (".py", *ts_symbols.SUFFIXES)):
            continue
        diff = subprocess.run(
            ["git", "diff", "-U0", spec, "--", path],
            cwd=str(tree.repo), capture_output=True, text=True,
        )
        if diff.returncode != 0:
            return None
        show = subprocess.run(
            ["git", "show", f"{rev}:{path}"],
            cwd=str(tree.repo), capture_output=True, text=True,
        )
        if show.returncode != 0:
            add(path)
            continue
        ranges = _symbol_ranges(path, show.stdout)
        lines = _new_side_lines(diff.stdout)
        if ranges is None or not ranges or not lines:
            add(path)
            continue
        hit: list[str] = []
        outside = False
        for line in lines:
            owners = [r for r in ranges if r[1] <= line <= r[2]]
            if not owners:
                outside = True
                break
            tight = min(owners, key=lambda r: (r[2] - r[1], r[0]))
            if tight[0] not in hit:
                hit.append(tight[0])
        if outside:
            add(path)
            continue
        for name in hit:
            add(f"{path}::{name}")
    return out


def covers(area: str, path: str) -> bool:
    """Does a declared touch-area cover a measured path?

    **Deliberately BROAD, and that direction is the whole point.** This decides whether a
    file a worker changed was already declared; a narrow test would call covered files
    undeclared and the report would cry wolf. The server's `areas_collide` takes the union
    of a prefix rule and a parent-directory rule for the mirror-image reason, and this must
    stay at least as broad as that — anything flagged here is something the server would
    also have judged a collision.

    It is a client-side approximation and says so. It raises a QUESTION for a human, never
    a verdict: the server owns what "collides" means, and a second definition that decided
    anything would be a second definition of the rule.
    """
    import fnmatch
    import posixpath

    area = (area or "").strip()
    path = (path or "").strip()
    # A measured `path::name` (a `diff_symbols` entry) is covered by that same declared
    # symbol, or by whatever covers its file (GRPH-2958).
    if "::" in path:
        if "::" in area:
            return area.lower() == path.lower()
        path = path.split("::", 1)[0]
    # A `file::symbol` declaration (block decomposition) covers its file here: a path says
    # nothing of which symbol changed. Which symbols did is `undeclared(symbols=...)`'s job.
    if "::" in area:
        area = area.split("::", 1)[0]
    area = area.rstrip("/").lower()
    path = (path or "").strip().lower()
    if not area or not path:
        return False
    if area == path or path.startswith(area + "/"):
        return True
    if fnmatch.fnmatch(path, area):
        return True
    # A bare directory name (`backend`, `web/src`) covers everything under it, and a file
    # declared as its parent's sibling does not — that asymmetry is the server's too.
    return posixpath.dirname(path) == area


def is_file(path: str) -> bool:
    """Does this touchpoint name one concrete file, rather than a glob or a directory?

    The server's `clustering.is_file`, mirrored (GRPH-951): no glob character, no trailing
    slash, and a last segment with an extension. A bare name reads as a directory.
    """
    p = (path or "").strip()
    if not p or p.endswith("/") or any(c in p for c in "*?["):
        return False
    return "." in p.rsplit("/", 1)[-1]


def _filename_pattern(path: str) -> bool:
    """The server's `clustering._filename_pattern`, mirrored (GRPH-1848).

    A `*` or `?` in the last segment that still names files. `backend/tests/*` is the
    directory; `backend/tests/test_prd*.py` is a claim about names, and reading it as the
    directory chained every backend test into one cluster.
    """
    seg = (path or "").strip().rstrip("/").rsplit("/", 1)[-1]
    if not any(c in seg for c in "*?"):
        return False
    return bool(seg.replace("*", "").replace("?", ""))


def _atoms(pat: str) -> list | None:
    """Mirror of `clustering._atoms`. None means the caller collides rather than guessing."""
    out: list = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if not out or out[-1] != ("star",):
                out.append(("star",))
            i += 1
        elif c == "?":
            out.append(("any",))
            i += 1
        elif c == "[":
            j = pat.find("]", i + 2 if i + 1 < n and pat[i + 1] in "!^" else i + 1)
            if j == -1:
                return None
            body = pat[i + 1:j]
            i = j + 1
            neg = bool(body) and body[0] in "!^"
            if neg:
                body = body[1:]
            if not body:
                return None
            chars: set[str] = set()
            k = 0
            while k < len(body):
                if body[k] == "\\" and k + 1 < len(body):
                    chars.add(body[k + 1])
                    k += 2
                elif k + 2 < len(body) and body[k + 1] == "-" and body[k + 2] != "]":
                    start, end = ord(body[k]), ord(body[k + 2])
                    if end < start or end - start > 256:
                        return None
                    chars.update(chr(ch) for ch in range(start, end + 1))
                    k += 3
                else:
                    chars.add(body[k])
                    k += 1
            if not chars:
                return None
            out.append(("class", frozenset(chars), neg))
        else:
            out.append(("lit", c))
            i += 1
    return out


def _atom_overlap(a: tuple, b: tuple) -> bool:
    def chars(atom: tuple) -> set[str] | None:
        if atom[0] == "lit":
            return {atom[1]}
        if atom[0] == "any":
            return None
        if atom[2]:
            return None
        return set(atom[1])

    ca, cb = chars(a), chars(b)
    if ca is None and cb is None:
        return True
    if ca is None:
        if a[0] == "class" and a[2]:
            return any(ch not in a[1] for ch in cb)
        return True
    if cb is None:
        if b[0] == "class" and b[2]:
            return any(ch not in b[1] for ch in ca)
        return True
    return bool(ca & cb)


def _globs_overlap(a: str, b: str) -> bool:
    """Mirror of `clustering._globs_overlap`: some filename matches both patterns."""
    import fnmatch

    if fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
        return True
    aa, bb = _atoms(a), _atoms(b)
    if aa is None or bb is None:
        return True
    memo: dict[tuple[int, int], bool] = {}

    def rec(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len(aa) and j == len(bb):
            memo[key] = True
            return True
        if i < len(aa) and aa[i] == ("star",):
            ok = rec(i + 1, j) or (j < len(bb) and rec(i, j + 1))
            memo[key] = ok
            return ok
        if j < len(bb) and bb[j] == ("star",):
            ok = rec(i, j + 1) or (i < len(aa) and rec(i + 1, j))
            memo[key] = ok
            return ok
        if i == len(aa) or j == len(bb):
            memo[key] = False
            return False
        ok = _atom_overlap(aa[i], bb[j]) and rec(i + 1, j + 1)
        memo[key] = ok
        return ok

    return rec(0, 0)


def _filename_globs_overlap(x: str, y: str) -> bool:
    return _globs_overlap(x.rstrip("/").rsplit("/", 1)[-1], y.rstrip("/").rsplit("/", 1)[-1])


def _directory_clause(x: str, nx: str, y: str, ny: str) -> bool:
    """Shared parent, and at least one side is not a named file — unless a filename pattern
    is being read as that parent (GRPH-1848).

    Two filename patterns still relate when they can name the same file. A pattern and a
    concrete file that did not glob-match do not. Containment (`backend/tests/` over
    `backend/tests/test_prd*.py`) is the prefix clause, which already ran.
    """
    import posixpath

    if not ("/" in nx and "/" in ny and posixpath.dirname(nx) == posixpath.dirname(ny)):
        return False
    if is_file(x) and is_file(y):
        return False
    px, py = _filename_pattern(nx), _filename_pattern(ny)
    if px and py:
        return _filename_globs_overlap(nx, ny)
    if px or py:
        return False
    return True


def _symbol_file(path: str) -> str | None:
    """The file of `file::name`, or None. A glob is not a symbol (GRPH-2609)."""
    if "::" not in path or any(c in path for c in "*?["):
        return None
    file, _, name = path.partition("::")
    file, name = file.strip().rstrip("/"), name.strip()
    if not file or not name or "/" in name or "::" in name:
        return None
    return file


def collide(a: list[str], b: list[str]) -> list[str]:
    """The areas of `a` that overlap `b` — the server's `areas_collide`, mirrored (GRPH-951).

    Used by `until` to decide which siblings a merged-but-unsigned member holds. The server
    cannot see that case (it does not know the base), so the loop has to judge it, and it
    judges it by the server's rule: equal, one under the other, a glob match, a symbol and
    its own file, or a shared parent directory when at least one side is not a named file.
    A filename pattern is not its parent directory (GRPH-1848): it matches names, not every file beside it. Either
    side EMPTY collides with everything: "declared nothing" is not "disjoint".
    """
    import fnmatch

    def norm(x: str) -> str:
        return (x or "").strip().rstrip("/")

    def glob_hit(nx: str, ny: str) -> bool:
        def one(pattern: str, target: str) -> bool:
            if not any(c in pattern for c in "*?"):
                return False
            if fnmatch.fnmatch(target, pattern):
                return True
            # `*.py` does not match `file.py::name`. The file does (GRPH-2609).
            file = _symbol_file(target)
            return bool(file) and fnmatch.fnmatch(file, pattern)

        return one(nx, ny) or one(ny, nx)

    if not [x for x in a or [] if norm(x)] or not [y for y in b or [] if norm(y)]:
        return list(a or []) or ["*"]
    out = []
    for x in a:
        nx = norm(x)
        if not nx:
            continue
        for y in b:
            ny = norm(y)
            if not ny:
                continue
            if (nx == ny or nx.startswith(ny + "/") or ny.startswith(nx + "/")
                    or glob_hit(nx, ny)
                    # The server's `symbol-file`: the whole file reserves every symbol in it.
                    or _symbol_file(nx) == ny or _symbol_file(ny) == nx
                    or _directory_clause(x, nx, y, ny)):
                out.append(x)
                break
    return out


def undeclared(measured: list[str], declared: list[str],
               symbols: list[str] | None = None) -> list[str]:
    """Measured paths that no declared touch-area covers (GRPH-785).

    The partition that keeps two workers off the same file is computed from `touchpoints`.
    When a worker changes a file nobody declared, the partition's INPUT was wrong — and
    nothing noticed, because the server unions measured paths into the declaration and the
    two become indistinguishable the moment they are stored.

    An item that declared NOTHING is not drift: its areas were predicted server-side, which
    is a known-lower-confidence state the board already marks, and reporting every file it
    touched would bury the real cases.

    `symbols` (`diff_symbols` of the same branch) adds `off_symbol`: an edit outside the
    declared symbols of a file declared only by symbol. None leaves it at the file.
    """
    if not declared:
        return []
    out = {p for p in (measured or []) if not any(covers(a, p) for a in declared)}
    if symbols is not None:
        out |= set(off_symbol(measured, declared, symbols))
    return sorted(out)


def off_symbol(measured: list[str], declared: list[str], symbols: list[str]) -> list[str]:
    """Changes outside the declared symbols of a file declared ONLY by `file::symbol`
    (GRPH-2958).

    `symbols` is `diff_symbols` for the same branch. For each measured file that a symbol
    declaration covers and no file, directory or glob declaration does, every entry it has
    there must be a declared symbol: `path::other` is reported as it is, and a bare `path`
    (a change outside every symbol, or a file that does not parse) is reported as the file.
    A file with no entry was not read by symbol (an uncommitted change, a language
    `diff_symbols` does not parse) and stays covered by its file, as `covers` says.
    """
    syms = [a.strip() for a in declared if "::" in (a or "")]
    if not syms:
        return []
    plain = [a for a in declared if "::" not in (a or "")]
    entries: dict[str, list[str]] = {}
    for e in symbols or []:
        entries.setdefault(e.split("::", 1)[0], []).append(e)
    out: list[str] = []
    for p in measured or []:
        if any(covers(a, p) for a in plain) or not any(covers(a, p) for a in syms):
            continue
        for e in entries.get(p, []):
            if "::" not in e:
                out.append(p)
            elif not any(covers(a, e) for a in syms):
                out.append(e)
    return sorted(set(out))


def overlaps(touched_by_branch: dict[str, list[str]]) -> dict[str, list[str]]:
    """Files changed on more than one branch in the same wave — path -> branches.

    **The check that needs no declarations to be right.** Exact paths, plain set
    intersection, no coverage rule and no second definition of anything: two workers
    changed the same file, which is the failure the partition exists to prevent, observed
    rather than predicted. If touchpoints were wrong this still fires; if they were right
    and the divvy was wrong this still fires.
    """
    seen: dict[str, list[str]] = {}
    for branch, paths in (touched_by_branch or {}).items():
        for path in set(paths or []):
            seen.setdefault(path, []).append(branch)
    return {path: sorted(bs) for path, bs in sorted(seen.items()) if len(bs) > 1}


def checkout_base(path: str) -> str:
    """The trunk commit `measure_checkout` counts from, or "" when there is no trunk ref."""
    ref = default_ref(path, remote_for(path))
    return _git_merge_base(path, ref, "HEAD") if ref else ""


def measure_checkout(path: str) -> list[str]:
    """Files the checkout at `path` has changed since it left the trunk — committed or not.

    The child-side twin of `measure` (GRPH-1393): a child has a working directory and no
    `Worktree` record. Counted from the merge-base with the trunk ref, plus uncommitted work.
    """
    import subprocess

    def git(*a: str) -> str:
        proc = subprocess.run(["git", *a], cwd=path, capture_output=True, text=True)
        if proc.returncode != 0:
            raise ValueError(f"git {' '.join(a)}: {proc.stderr.strip()}")
        return proc.stdout

    git("rev-parse", "--show-toplevel")
    base = checkout_base(path)
    names = set(git("diff", "--name-only", base or "HEAD").split())
    names |= set(git("ls-files", "--others", "--exclude-standard").split())
    return sorted(f for f in names if not is_seat_relative(f))


def checkout_symbols(path: str) -> list[str] | None:
    """`diff_symbols` for the checkout at `path`, from its merge-base with the trunk to HEAD
    (GRPH-2958). Committed work only, as the supervisor's gate reads it. None when unread."""
    import subprocess

    def git(*a: str) -> str:
        proc = subprocess.run(["git", *a], cwd=path, capture_output=True, text=True)
        return proc.stdout.strip() if proc.returncode == 0 else ""

    top = git("rev-parse", "--show-toplevel")
    head = git("rev-parse", "HEAD")
    if not top or not head:
        return None
    ref = default_ref(top, remote_for(top))
    base = git("merge-base", ref, "HEAD") if ref else ""
    if not base:
        return None
    return diff_symbols(Worktree(path=Path(path), branch=head, repo=Path(top), base=base))


def foreign_in_checkout(path: str, item: str) -> tuple[list[tuple[str, list[str]]], set[str]]:
    """`(commits, files)` the checkout carries for an item other than `item` (GRPH-2832).

    `commits` are first-parent commits since the trunk whose subjects name another id of
    `item`'s project and not `item`. `files` are the paths ONLY those commits changed: a path
    the item's own commits, unattributed commits or the uncommitted tree also touch is the
    item's to declare. On GRPH-2823 the branch held GRPH-2824's two commits and the remedy
    printed was to declare their ten files on GRPH-2823. `([], set())` when nothing is
    attributed elsewhere, `item` is empty, or the history cannot be read.
    """
    from .worktree import attributed_commits

    if not item:
        return [], set()

    def git(*a: str) -> str:
        proc = subprocess.run(["git", *a], cwd=path, capture_output=True, text=True, check=False)
        return proc.stdout if proc.returncode == 0 else ""

    top = git("rev-parse", "--show-toplevel").strip()
    if not top:
        return [], set()
    ref = default_ref(top, remote_for(top))
    base = git("merge-base", ref, "HEAD").strip() if ref else ""
    if not base:
        return [], set()
    rows = attributed_commits(top, "HEAD", base, [item])
    foreign = [(sha, ids) for sha, ids in rows if ids and item not in ids]
    if not foreign:
        return [], set()

    def touched(sha: str) -> set[str]:
        return set(git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root",
                       sha).split())

    theirs: set[str] = set()
    for sha, _ids in foreign:
        theirs |= touched(sha)
    ours: set[str] = set()
    foreign_shas = {sha for sha, _ids in foreign}
    for sha, _ids in rows:
        if sha not in foreign_shas:
            # A trunk merge on the first-parent line names nothing; its first-parent diff
            # is the trunk's files, which `measure_checkout` does not count either.
            if len(git("rev-list", "--parents", "-n", "1", sha).split()) > 2:
                continue
            ours |= touched(sha)
    ours |= set(git("diff", "--name-only", "HEAD").split())
    ours |= set(git("ls-files", "--others", "--exclude-standard").split())
    return foreign, theirs - ours


def gate_missing(measured: list[str], declared: list[str], *, ignore=None,
                 symbols: list[str] | None = None) -> list[str]:
    """The files the PR gate will refuse this branch for, told while the child can still act
    (GRPH-1393). The supervisor's gate runs after the child exits, so its refusal reached nobody
    who could fix it; this is the same comparison (`undeclared`), runnable by the child.
    `ignore` drops mechanically generated files, as the gate does. [] means the gate passes.

    The message that tells the child how to declare lives in the CLI: this module reports and
    never writes an item.
    """
    missing = undeclared(measured, declared, symbols)
    if ignore is not None:
        missing = [f for f in missing if not ignore(f)]
    return missing
