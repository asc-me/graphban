"""Planner tasks and their four scores (GRPH-P175, "Planner tasks", D10). Pure: no git, no network.

A planner task gives a model a closed PRD and the code graph (the repository's paths) at the
date the PRD was built, and asks for tickets in `plan.json`. The plan is scored against what was
really merged for that PRD, which ships inside gbfleet as `template/planner/<prd>/reference.json`
and is never placed in the child's tree. The number of tickets is not compared. Each of the four
numbers stands alone; there is no combined planner score.

`plan.json`::

    {"tickets": [{"id": "T1", "title": "...", "section": "<PRD section heading>",
                  "files": ["path", ...], "depends_on": ["T0", ...]}]}

- coverage: share of the PRD's buildable sections that some ticket names.
- files: share of the changed files that existed when the PRD was written (the paths in
  `graph.txt`) that some ticket names, less the share of named existing files that did not change
  (never below 0). A named path that is not in `graph.txt` neither helps nor hurts.
- order: share of dependent pairs of work that are in one ticket or in order. Two pieces of work
  are dependent when the merges that did them changed the same function; the merge that came
  first has to be first.
- size: share of tickets no larger than the large size (`LARGE_MAX_FILES` files).
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass
from pathlib import Path

#: The plan the child writes and commits, at the root of its tree.
PLAN_FILE = "plan.json"
#: Where the PRD and the code graph are placed in the child's tree.
STAGE_DIR = "planner"
#: D2's large size is 5 files or more; a ticket past this many is larger than large.
LARGE_MAX_FILES = 15
#: The four numbers, in the order they are shown and posted.
SCORE_KEYS = ("coverage", "files", "order", "size")


class PlanError(ValueError):
    """A plan the scorer cannot read. Says what is wrong in one line."""


@dataclass(frozen=True)
class Ticket:
    id: str
    section: str
    files: tuple[str, ...]
    depends_on: tuple[str, ...] = ()
    title: str = ""


@dataclass(frozen=True)
class Piece:
    """One merge's worth of work: the section it served, the files and functions it changed."""
    id: str
    section: str
    files: tuple[str, ...]
    functions: tuple[str, ...]


@dataclass(frozen=True)
class Reference:
    prd: str
    sections: tuple[str, ...]
    #: In merge order, earliest first.
    pieces: tuple[Piece, ...]
    #: Paths that existed when the PRD was written (`graph.txt`); None means every path did.
    graph: frozenset[str] | None = None

    def existing(self, files) -> set[str]:
        """The files among `files` a planner could have known the name of."""
        return set(files) if self.graph is None else {f for f in files if f in self.graph}

    @property
    def changed(self) -> frozenset[str]:
        return frozenset(f for p in self.pieces for f in p.files)

    def dependent_pairs(self) -> list[tuple[Piece, Piece]]:
        """(earlier, later) for every two pieces whose merges changed the same function."""
        return [(a, b) for a, b in itertools.combinations(self.pieces, 2)
                if set(a.functions) & set(b.functions)]


def planner_dir() -> Path:
    return Path(__file__).with_name("template") / "planner"


def reference(prd: str, directory: Path | None = None) -> Reference:
    path = (directory or planner_dir()) / prd / "reference.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        graph_path = path.with_name("graph.txt")
        graph = (frozenset(_path(ln) for ln in graph_path.read_text(encoding="utf-8").splitlines()
                           if ln.strip()) if graph_path.is_file() else None)
        return Reference(
            prd=str(data["prd"]), sections=tuple(data["sections"]),
            pieces=tuple(Piece(p["id"], p["section"], tuple(p["files"]), tuple(p["functions"]))
                         for p in data["pieces"]), graph=graph)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PlanError(f"no planner reference for {prd!r}: {exc}") from exc


def stage(tree: Path, prd: str, directory: Path | None = None) -> None:
    """Put the PRD and the code graph in the child's tree. The reference is never copied."""
    src = (directory or planner_dir()) / prd
    dest = Path(tree) / STAGE_DIR
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("prd.md", "graph.txt"):
        (dest / name).write_bytes((src / name).read_bytes())


def parse_plan(text: str) -> tuple[Ticket, ...]:
    """The tickets of a `plan.json`. Raises PlanError for anything that is not a plan."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise PlanError(f"{PLAN_FILE} is not valid JSON: {exc}") from exc
    rows = data.get("tickets") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise PlanError(f'{PLAN_FILE} needs a non-empty "tickets" list')
    out, seen = [], set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise PlanError(f"ticket #{i + 1} is not an object")
        tid = row.get("id")
        if not isinstance(tid, str) or not tid.strip():
            raise PlanError(f"ticket #{i + 1} needs an id")
        tid = tid.strip()
        if tid in seen:
            raise PlanError(f"ticket id {tid!r} appears twice")
        seen.add(tid)
        files = row.get("files", [])
        deps = row.get("depends_on", [])
        for name, val in (("files", files), ("depends_on", deps)):
            if not isinstance(val, list) or not all(isinstance(v, str) for v in val):
                raise PlanError(f"ticket {tid!r}: {name} must be a list of strings")
        section = row.get("section", "")
        if not isinstance(section, str):
            raise PlanError(f"ticket {tid!r}: section must be a string")
        out.append(Ticket(tid, section.strip(), tuple(_path(f) for f in files if f.strip()),
                          tuple(d.strip() for d in deps), str(row.get("title") or "")))
    return tuple(out)


def _path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    return p[2:] if p.startswith("./") else p


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def _same_section(ticket_section: str, section: str) -> bool:
    a, b = _norm(ticket_section), _norm(section)
    if not a or not b:
        return False
    return a == b or a.startswith(b + " ") or b.startswith(a + " ")


def _ratio(num: int, den: int) -> float:
    return num / den if den else 1.0


def _coverage(tickets, ref: Reference) -> float:
    hit = sum(1 for s in ref.sections if any(_same_section(t.section, s) for t in tickets))
    return _ratio(hit, len(ref.sections))


def _files(tickets, ref: Reference) -> float:
    named = ref.existing(f for t in tickets for f in t.files)
    changed = ref.existing(ref.changed)
    recall = _ratio(len(named & changed), len(changed))
    wrong = len(named - changed) / len(named) if named else 0.0
    return max(0.0, recall - wrong)


def _size(tickets) -> float:
    return _ratio(sum(1 for t in tickets if len(set(t.files)) <= LARGE_MAX_FILES), len(tickets))


def _ancestors(tickets) -> dict[str, set[str]]:
    """Ticket id -> every ticket it comes after, through any chain of `depends_on`."""
    direct = {t.id: set(t.depends_on) for t in tickets}
    out: dict[str, set[str]] = {}

    def walk(tid: str, path: frozenset[str]) -> set[str]:
        if tid in out:
            return out[tid]
        got: set[str] = set()
        for d in direct.get(tid, ()):
            if d in path or d not in direct:
                continue
            got |= {d} | walk(d, path | {tid})
        out[tid] = got
        return got
    for tid in direct:
        walk(tid, frozenset())
    return out


def _tickets_of(piece: Piece, tickets, ref: Reference) -> set[str]:
    """The tickets that do some of a piece of work. Only files that existed when the PRD was
    written count, since a planner cannot know the names of new ones. First the tickets naming a
    file only that piece changed (so a split ticket is still found and a wide ticket is not taken
    for every piece sharing one of its files). With no such file, the tickets for the piece's
    section naming the most of its existing files; if none name any, the tickets for its section.
    When no ticket is labelled with the piece's section (one ticket holding the work of two
    sections), the tickets naming the most of its existing files, whatever their section."""
    mine = ref.existing(piece.files)
    others = ref.existing(f for p in ref.pieces if p.id != piece.id for f in p.files)
    own = mine - others
    if own:
        return {t.id for t in tickets if own & set(t.files)}
    in_section = [t for t in tickets if _same_section(t.section, piece.section)]
    if not in_section:
        counts = {t.id: len(set(t.files) & mine) for t in tickets}
        best = max(counts.values(), default=0)
        return ({tid for tid, n in counts.items() if n == best} if best
                else {t.id for t in tickets})
    counts = {t.id: len(set(t.files) & mine) for t in in_section}
    best = max(counts.values(), default=0)
    if best:
        return {tid for tid, n in counts.items() if n == best}
    return {t.id for t in in_section}


def _order(tickets, ref: Reference) -> float:
    pairs = ref.dependent_pairs()
    after = _ancestors(tickets)
    ok = 0
    for earlier, later in pairs:
        first, second = _tickets_of(earlier, tickets, ref), _tickets_of(later, tickets, ref)
        if first & second or any(after[s] & first for s in second):
            ok += 1
    return _ratio(ok, len(pairs))


def score_plan(tickets, ref: Reference) -> dict[str, float]:
    """The four numbers, each 0 to 1."""
    tickets = tuple(tickets)
    return {"coverage": _coverage(tickets, ref), "files": _files(tickets, ref),
            "order": _order(tickets, ref), "size": _size(tickets)}


def score_text(text: str, ref: Reference) -> dict[str, float]:
    return score_plan(parse_plan(text), ref)


def reference_plan(ref: Reference) -> tuple[Ticket, ...]:
    """A plan built from the real merges: a ticket for each merge, cut into ordered tickets of
    at most `LARGE_MAX_FILES` files, each after the tickets of the merges it depends on."""
    last: dict[str, str] = {}
    out: list[Ticket] = []
    earlier_of: dict[str, list[str]] = {p.id: [] for p in ref.pieces}
    for a, b in ref.dependent_pairs():
        earlier_of[b.id].append(a.id)
    for p in ref.pieces:
        chunks = [p.files[i:i + LARGE_MAX_FILES] for i in range(0, len(p.files), LARGE_MAX_FILES)]
        deps = tuple(dict.fromkeys(last[a] for a in earlier_of[p.id]))
        for n, chunk in enumerate(chunks or [()]):
            tid = p.id if len(chunks) <= 1 else f"{p.id}-{n + 1}"
            out.append(Ticket(tid, p.section, tuple(chunk), deps if n == 0 else (out[-1].id,),
                              title=p.id))
            last[p.id] = tid
    return tuple(out)


def plan_json(tickets) -> str:
    return json.dumps({"tickets": [
        {"id": t.id, "title": t.title, "section": t.section, "files": list(t.files),
         "depends_on": list(t.depends_on)} for t in tickets]}, indent=1)


def description(prd: str) -> str:
    """What the child is told. It names the two files it may read and the one it writes, and
    says nothing about the real tickets, merges or changed files."""
    return (
        f"Plan the work for a product requirements document. Read `{STAGE_DIR}/prd.md` (the PRD, "
        f"closed) and `{STAGE_DIR}/graph.txt` (every path in the repository when the PRD was "
        f"written). Write the tickets a team would build it with to `{PLAN_FILE}` at the root "
        "of your tree and commit it. Do not write code.\n\n"
        'Format: {"tickets": [{"id": "T1", "title": "...", "section": "<the PRD section '
        'heading the ticket builds>", "files": ["paths the ticket changes or adds"], '
        '"depends_on": ["ids of tickets that must be done first"]}]}.\n\n'
        "Give every section that asks for something to be built at least one ticket. Name the "
        "files each ticket changes, and name only files it changes (new files may be named, but are "
        "not scored). Put a ticket after the "
        "tickets whose work it builds on. Keep each ticket to no more than "
        f"{LARGE_MAX_FILES} files; split a bigger one into tickets in order. You are not scored "
        "on how many tickets you write.")
