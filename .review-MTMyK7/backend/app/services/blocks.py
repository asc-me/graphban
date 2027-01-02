"""Blocks from the code graph (GRPH-P141, "Blocks from the code graph").

A block is the symbols that have to change together to deliver some acceptance clauses,
cut into pieces small enough for a cheap subagent. `propose` reads the clauses decompose
is about to file and the live code graph, and nothing else. It never writes, and it never
guesses a path: a name it cannot place is reported as unplaced.

A symbol is placed only when
  * a clause writes it as `path::name`, or the section body writes that for the name;
  * the graph holds the name in exactly one non-test file (or the clause names which); or
  * the graph does not hold it and the clause names exactly one file it can go in.

Grouping: a clause and its symbols are one unit. Units that share a symbol are one block,
across sections. Units of one section whose files the graph joins with an edge (any type
but `owns`) are one block too. A unit with no symbol the graph already holds has no edge
to be judged by, so it joins its section's first block. A block of fewer than two pieces
is not reported: that work stays a plain item.
"""
# area: core
from __future__ import annotations

import json
import re

from app.services.prds import (
    _blank_quoted_spans,
    _is_symbol_name,
    _named_things,
    _node_file,
    command_home,
    listed_command_words,
    prd_commands,
)

#: A piece's files, its test included. The test takes one, so two are left for the change.
PIECE_FILES = 3
#: Code-graph neighbours listed on a piece. The rest are counted, not dropped silently.
NEIGHBOUR_CAP = 10

_TICKED = re.compile(r"`([^`]+)`")
_ROUTE = re.compile(r"^(?:GET|POST|PUT|PATCH|DELETE)\s+/\S*$")
_PATHISH = re.compile(
    r"^(?!/)[\w.\-/]+\.(?:py|tsx?|jsx?|mjs|go|rs|sh|sql|md|json|ya?ml|toml|css|html)$")
_TEST_PATH = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_[^/]*\.py$|\.test\.[tj]sx?$")
#: A file a block can be checked by (GRPH-3593). Under a `tests/` directory a helper such as
#: `decoy.py` or `conftest.py` is not collected by pytest, so running it checks nothing.
_CHECKABLE_TEST = re.compile(
    r"(?:^|/)tests?/(?:[^/]+/)*test_[^/]*\.py$|(?:^|/)test_[^/]*\.py$"
    r"|(?:^|/)tests?/.+\.[tj]sx?$|\.test\.[tj]sx?$|(?:^|/)__tests__/")
_MIGRATION = re.compile(r"(?:^|/)alembic/versions/")
_MIGRATION_WORD = re.compile(r"\bmigration\b(?:\s+(\d{4}))?", re.IGNORECASE)
_GENERATED_WORD = re.compile(r"\bregenerat|\bgenerated\b", re.IGNORECASE)

#: The fence `gbfleet.block` reads a block by. The two must agree.
_RECORD = re.compile(r"^```block[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_RECORD_OPEN = re.compile(r"^```block[ \t]*$", re.MULTILINE)


def record(block: dict) -> str:
    """The block object as the fenced section an item's description carries (GRPH-2887)."""
    return f"```block\n{json.dumps(block, indent=2, ensure_ascii=False)}\n```"


def unfenced(text: str) -> str:
    """`text` with any `block` fence it quotes relabelled, so it is not read as a record."""
    return _RECORD_OPEN.sub("```json", (text or "").replace("\r\n", "\n"))


def recorded_sections(description: str) -> list[str]:
    """The PRD sections the block record in `description` names; [] when it has none."""
    if "```block" not in description:
        return []
    found = _RECORD.findall(description.replace("\r\n", "\n"))
    if len(found) != 1:
        return []
    try:
        raw = json.loads(found[0])
    except ValueError:
        return []
    named = raw.get("sections") if isinstance(raw, dict) else None
    return [s for s in named if isinstance(s, str) and s] if isinstance(named, list) else []


def _recorded(description: str) -> tuple[bool, list[dict]]:
    """`(is a block, its pieces)`. The rule is `gbfleet.block.block_of`'s: fewer than two
    pieces is a plain item, and a record that is there and cannot be read is a block whose
    pieces are not known, never a plain item."""
    text = (description or "").replace("\r\n", "\n")
    if "```block" not in text or not _RECORD_OPEN.search(text):
        return False, []
    found = _RECORD.findall(text)
    if len(found) != 1:
        return True, []
    try:
        raw = json.loads(found[0])
    except ValueError:
        return True, []
    listed = raw.get("pieces") if isinstance(raw, dict) else None
    if not isinstance(listed, list) or not listed:
        return True, []
    pieces = []
    for p in listed:
        pid, job = (p.get("id"), p.get("job")) if isinstance(p, dict) else (None, None)
        if not isinstance(pid, str) or not pid or not isinstance(job, str):
            return True, []
        touch = p.get("touchpoints")
        pieces.append({"id": pid[:64], "job": " ".join(job.split()), "touchpoints": [
            t for t in touch if isinstance(t, str) and t] if isinstance(touch, list) else []})
    if len({p["id"] for p in pieces}) != len(pieces):
        return True, []
    return (True, pieces) if len(pieces) > 1 else (False, [])


def is_block(description: str) -> bool:
    """Whether an item's description carries a block record (GRPH-2840)."""
    return _recorded(description)[0]


def recorded_pieces(description: str) -> list[dict]:
    """`{id, job, touchpoints}` per piece of the block record; [] when there is none to read."""
    return _recorded(description)[1]


#: The line of a bounce reason that names the pieces to rework. `gbfleet.block` reads the same
#: line to reopen them. The two must agree.
_BOUNCED = re.compile(r"^(?:needs_tier=[\w-]+:[ \t]*)?Pieces:[ \t]*(.+)$",
                      re.MULTILINE | re.IGNORECASE)


def piece_ids(description: str) -> list[str]:
    """The ids of the pieces of the block recorded in `description`; [] for a plain item, for
    a block of one piece, and for a record that cannot be read."""
    if "```block" not in (description or ""):
        return []
    found = _RECORD.findall(description.replace("\r\n", "\n"))
    if len(found) != 1:
        return []
    try:
        raw = json.loads(found[0])
    except ValueError:
        return []
    pieces = raw.get("pieces") if isinstance(raw, dict) else None
    ids = [p["id"] for p in pieces if isinstance(p, dict) and isinstance(p.get("id"), str)
           and p["id"]] if isinstance(pieces, list) else []
    return ids if len(ids) > 1 else []


def _said(reason: str) -> list[str]:
    return [t.rstrip(".") for line in _BOUNCED.findall((reason or "").replace("\r\n", "\n"))
            for t in re.split(r"[,\s]+", line) if t.rstrip(".")]


def bounced_pieces(description: str, reason: str) -> list[str]:
    """The pieces of the block a stored bounce reason sends back; [] when it names none."""
    said = _said(reason)
    return [i for i in piece_ids(description) if i in said]


def bounce_refusal(description: str, reason: str) -> str:
    """Why this bounce reason does not say which pieces of the block to rework, or ""
    (GRPH-2839). Always "" for a plain item."""
    ids = piece_ids(description)
    if not ids:
        return ""
    how = (f"add a line `Pieces: {ids[0]}` to the reason, naming every piece to rework and "
           f"no other (this block's are {', '.join(ids)})")
    said = _said(reason)
    if not said:
        return f"this item is a block, and a bounce of a block names its pieces: {how}"
    unknown = [t for t in said if t not in ids]
    if unknown:
        return (f"the `Pieces:` line holds piece ids only, and {', '.join(unknown[:5])} "
                f"{'is' if len(unknown) == 1 else 'are'} not a piece of this block: {how}")
    return ""


def layer_of(path: str) -> str:
    """The one layer a file is in (P141, owner decision on layers)."""
    p = path.split("::", 1)[0]
    if _MIGRATION.search(p) or "/models/" in p or p.endswith("/models.py"):
        return "migration+model"
    if p.startswith("docs/") or p.endswith(".md"):
        return "docs/generated"
    if p.startswith("fleet/"):
        return "fleet module"
    if p.startswith("cli/"):
        return "CLI"
    if p.startswith("web/"):
        return "web data" if p.startswith("web/src/lib/") else "web component"
    if "/routers/" in p or "/schemas/" in p or p.endswith(("/schemas.py", "/mcp_server.py")):
        return "router/schema"
    if "/services/" in p:
        return "service"
    return "other"


class _Graph:
    def __init__(self, nodes, edges, gone: set[str], prd_text: str = ""):
        self.gone = gone
        self._nodes = list(nodes)
        self._edges = list(edges)
        #: `{sub: "program sub"}` the PRD names, so a bare `keys` it lists is `gban keys`.
        self.commands = prd_commands(prd_text)
        self._homes: dict[str, tuple[str, str] | None] = {}
        #: Touchpoints placed only because a clause names a command. They are where the
        #: work goes, but a clause that only names `gban setup` ("the page names `gban
        #: setup`") is no symbol to build a block on, and two clauses naming commands in
        #: one file do not change one thing together.
        self.command_paths: set[str] = set()
        self.files: set[str] = {_node_file(n) for n in nodes} - {""}
        self.defines: dict[str, set[str]] = {}
        self.symbols: set[str] = set()
        #: file -> files an edge other than `owns` joins it to.
        self.near: dict[str, set[str]] = {}
        ends = [n.path for n in nodes]
        for e in edges:
            src, dst = (e.src or "").strip(), (e.dst or "").strip()
            a, b = src.split("::", 1)[0], dst.split("::", 1)[0]
            if a in gone or b in gone or not a or not b:
                continue
            ends += [src, dst]
            self.files |= {a, b}
            if e.type != "owns" and a != b:
                self.near.setdefault(a, set()).add(b)
                self.near.setdefault(b, set()).add(a)
        for end in ends:
            file, sep, name = (end or "").partition("::")
            if sep and file and name and file not in gone:
                self.defines.setdefault(name, set()).add(file)
                self.symbols.add(end)

    def known(self, touchpoint: str) -> bool:
        return touchpoint in (self.symbols if "::" in touchpoint else self.files)

    def command_home(self, command: str) -> str | None:
        """Where `command` lives, or None (GRPH-3061): the file that implements it, or its
        `cmd_<sub>` handler in the file that registers it."""
        key = command.lower()
        if key not in self._homes:
            self._homes[key] = command_home(self._nodes, self._edges, command)
        home = self._homes[key]
        if not home or home[0] in self.gone:
            return None
        path, sub = home[0], command.split()[1].lower().replace("-", "_")
        if sub not in path.rsplit("/", 1)[-1].lower().replace("-", "_"):
            # A dispatcher (`cli.py`) registers every command: two clauses naming two of
            # its commands change two handlers, not one file.
            path = f"{path}::cmd_{sub}"
        self.command_paths.add(path)
        return path


def _ticked(text: str) -> list[str]:
    return [" ".join(m.group(1).split()) for m in _TICKED.finditer(_blank_quoted_spans(text))]


def _file_for(token: str, graph: _Graph) -> tuple[str | None, str]:
    """The path a file token names, or why it names none."""
    if token in graph.gone:
        return None, "the code graph says this file is gone"
    if token in graph.files or "/" in token:
        return token, ""
    held = sorted(f for f in graph.files if f.rsplit("/", 1)[-1] == token)
    if len(held) == 1:
        return held[0], ""
    return None, (f"{len(held)} files are called this" if held
                  else "no file in the code graph is called this")


def _place(clause: str, body: str, graph: _Graph) -> tuple[list[str], list[dict]]:
    """`(touchpoints, unplaced)` for one acceptance clause."""
    placed: list[str] = []
    unplaced: list[dict] = []
    paths: list[str] = []
    routes: list[str] = []

    def miss(name: str, why: str) -> None:
        unplaced.append({"name": name, "clause": clause, "why": why})

    for token in _ticked(clause):
        if _ROUTE.match(token):
            routes.append(token)
        elif "::" in token:
            file, _, name = token.partition("::")
            path, why = _file_for(file, graph)
            if path and name and not any(c in token for c in "*?[ "):
                placed.append(f"{path}::{name}")
            else:
                miss(token, why or "not a `file::symbol` path")
        elif _PATHISH.match(token):
            path, why = _file_for(token, graph)
            if path:
                paths.append(path)
            else:
                miss(token, why)

    stated = {}
    for token in _ticked(body):
        file, sep, name = token.partition("::")
        if sep and "/" in file and file not in graph.gone and name:
            stated.setdefault(name, set()).add(file)

    commands: list[str] = []
    listed = listed_command_words(clause, graph.commands)
    for token, kind in _named_things(clause):
        if kind == "name" and token.lower() in listed:
            # GRPH-3061. "`seats`, `agents` and `keys` list ..." in a PRD that names
            # `gban keys` is that command, not `backend/app/services/keys.py`.
            token, kind = listed[token.lower()], "command"
        if kind == "command":
            commands.append(token)
            continue
        if kind != "name" or not _is_symbol_name(token) or _PATHISH.match(token):
            continue
        is_test = token.startswith("test_")
        name = token
        held = graph.defines.get(name, set()) | stated.get(name, set())
        if not held and "." in token:
            module, _, member = token.rpartition(".")
            held = {f for f in graph.defines.get(member, set())
                    if f.rsplit("/", 1)[-1].split(".")[0] == module}
            name = member if held else token
        if not is_test:
            held = {f for f in held if not _TEST_PATH.search(f)}
        named = held & set(paths)
        if len(named or held) == 1:
            placed.append(f"{next(iter(named or held))}::{name}")
        elif held:
            miss(token, "defined in more than one file: " + ", ".join(sorted(held)))
        else:
            homes = [p for p in paths
                     if bool(_TEST_PATH.search(p)) == is_test and not _MIGRATION.search(p)
                     and not p.endswith(".md")]
            if len(homes) == 1:
                placed.append(f"{homes[0]}::{name}")
            else:
                miss(token, "not in the code graph, and the clause names no one file for it")

    symbol_files = {t.split("::", 1)[0] for t in placed}
    for path in paths:
        if path not in symbol_files:
            # An Alembic revision's work is its `upgrade`; any other file is named whole.
            placed.append(f"{path}::upgrade" if _MIGRATION.search(path) else path)

    migration = _MIGRATION_WORD.search(_blank_quoted_spans(clause))
    if migration and not any(_MIGRATION.search(t) for t in placed):
        miss(f"migration {migration.group(1)}" if migration.group(1) else "migration",
             "no migration file is named")
    if not any(layer_of(t) == "router/schema" for t in placed):
        for route in routes:
            miss(route, "no router or handler is named for this route")
    # GRPH-3061. A command the code graph holds is placed on the file that implements or
    # registers it. One it does not hold is unplaced unless the clause names a CLI file.
    named_cli = any(layer_of(t) == "CLI" for t in placed)
    for command in dict.fromkeys(commands):
        home = graph.command_home(command)
        if home:
            placed.append(home)
        elif not named_cli:
            miss(command, "no CLI file or handler is named for this command, and the code "
                          "graph holds none for it")
    if not placed and not unplaced:
        miss(clause, "the clause names no symbol or file the graph can place")
    return list(dict.fromkeys(placed)), unplaced


def place(clauses: list[str], body: str, nodes, edges,
          gone: set[str], prd_text: str = "") -> tuple[list[str], bool]:
    """`(touchpoints, whole)`: where the graph puts `clauses`, and whether it put every
    name in them somewhere. `prd_text` is the whole PRD, for the commands it names."""
    graph = _Graph(nodes, edges, gone, prd_text or body)
    read = [_place(c, body, graph) for c in clauses]
    return (list(dict.fromkeys(t for placed, _missed in read for t in placed)),
            not any(missed for _placed, missed in read))


def _files(touchpoints) -> list[str]:
    return list(dict.fromkeys(t.split("::", 1)[0] for t in touchpoints))


def _job(symbols: list[str], clause: str, graph: _Graph) -> str:
    def said(t: str) -> str:
        return f"`{t.split('::', 1)[-1]}`"

    new = [said(t) for t in symbols if not graph.known(t)]
    old = [said(t) for t in symbols if graph.known(t)]
    parts = ([f"add {', '.join(new)}"] if new else []) + (
        [f"change {', '.join(old)}"] if old else [])
    return f"{' and '.join(parts)} for: {clause}"


def _pieces(units: list[dict], graph: _Graph) -> list[dict]:
    """One piece per clause and layer, at most `PIECE_FILES` files, then the unplaced ones."""
    groups: dict[tuple[int | None, str], list[str]] = {}
    clause_of: dict[tuple[int | None, str], str] = {}
    tests: dict[str, list[str]] = {}
    taken: set[str] = set()
    for i, unit in enumerate(units):
        source = [t for t in unit["placed"] if not _TEST_PATH.search(t.split("::", 1)[0])]
        checks = [t for t in unit["placed"] if t not in source]
        tests.setdefault(unit["clause"], []).extend(checks)
        for t in source or checks:
            if t in taken:
                continue
            taken.add(t)
            layer = layer_of(t)
            # A model and its migration are one layer, even when two clauses name them.
            key = (None if layer == "migration+model" else i, layer)
            groups.setdefault(key, []).append(t)
            clause_of.setdefault(key, unit["clause"])

    pieces: list[dict] = []
    for (key, layer), symbols in groups.items():
        clause = clause_of[(key, layer)]
        files = _files(symbols)
        for at in range(0, len(files), PIECE_FILES - 1):
            chunk = files[at:at + PIECE_FILES - 1]
            own = [t for t in symbols if t.split("::", 1)[0] in chunk]
            named = [t for t in tests.get(clause, []) + [t for t in own if _TEST_PATH.search(t)]
                     if _CHECKABLE_TEST.search(t.split("::", 1)[0])]
            existing = sorted(n for f in chunk for n in graph.near.get(f, ())
                              if _CHECKABLE_TEST.search(n.split("::", 1)[0]))
            test = (named or existing or [None])[0]
            if test:
                check = {"kind": "test", "path": test}
            elif layer == "docs/generated" and _GENERATED_WORD.search(clause):
                check = {"kind": "generator", "path": None}
            else:
                check = None
            touch = list(own)
            if test and test.split("::", 1)[0] not in chunk:
                touch.append(test)
            near = sorted({n for f in chunk for n in graph.near.get(f, ())} - set(_files(touch)))
            pieces.append({
                "job": _job(own, clause, graph), "layer": layer, "touchpoints": touch,
                "check": check, "unplaced": [],
                # A piece with no named check is not handed out.
                "owner": "subagent" if check else "parent",
                "neighbours": near[:NEIGHBOUR_CAP],
                "neighbours_omitted": max(len(near) - NEIGHBOUR_CAP, 0),
            })
    seen: set[str] = set()
    for unit in units:
        for miss in unit["unplaced"]:
            if miss["name"] in seen:
                continue
            seen.add(miss["name"])
            pieces.append({
                "job": f"place and build `{miss['name']}` for: {miss['clause']}",
                "layer": None, "touchpoints": [], "check": None, "unplaced": [miss["name"]],
                "owner": "parent", "neighbours": [], "neighbours_omitted": 0,
            })
    for n, piece in enumerate(pieces, 1):
        piece["id"] = f"P{n}"
    return pieces


def propose(sections: list[tuple[str, str, list[str]]], nodes, edges,
            gone: set[str], prd_text: str = "") -> tuple[list[dict], dict[str, list[dict]]]:
    """`(blocks, unplaced_by_section)` for `(section, body, clauses)` in document order.

    `unplaced_by_section` has an entry for every section given. An empty list means each
    of its clauses was read and every name in it placed.
    """
    graph = _Graph(nodes, edges, gone,
                   prd_text or "\n\n".join(body for _s, body, _c in sections))
    units: list[dict] = []
    unplaced: dict[str, list[dict]] = {}
    for section, body, clauses in sections:
        unplaced[section] = []
        for clause in clauses:
            placed, missed = _place(clause, body, graph)
            units.append({"section": section, "clause": clause,
                          "placed": placed, "unplaced": missed})
            unplaced[section].extend(
                {"name": m["name"], "clause": m["clause"], "why": m["why"]} for m in missed)

    root = list(range(len(units)))

    def find(i: int) -> int:
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    def join(i: int, j: int) -> None:
        a, b = find(i), find(j)
        root[max(a, b)] = min(a, b)

    # GRPH-3061. A command's home is where a clause's work goes, not a symbol it builds on.
    for u in units:
        u["anchored"] = [t for t in u["placed"] if t not in graph.command_paths]
    # A test a clause checks with is not a symbol two blocks share.
    changed = [{t for t in u["anchored"] if not _TEST_PATH.search(t.split("::", 1)[0])}
               for u in units]
    for i, a in enumerate(units):
        for j in range(i):
            b = units[j]
            if changed[i] & changed[j]:
                join(i, j)
            elif a["section"] == b["section"] and any(
                    f in graph.near.get(g, ()) for f in _files(changed[i])
                    for g in _files(changed[j])):
                join(i, j)
    for i, unit in enumerate(units):
        if any(graph.known(t) for t in unit["anchored"]):
            continue
        anchors = [j for j, other in enumerate(units)
                   if j != i and other["section"] == unit["section"]
                   and any(graph.known(t) for t in other["anchored"])]
        # With nothing of the section in the graph, its clauses stay together.
        peers = anchors or [j for j, other in enumerate(units[:i])
                            if other["section"] == unit["section"]]
        if peers:
            join(i, peers[0])

    grouped: dict[int, list[dict]] = {}
    for i, unit in enumerate(units):
        grouped.setdefault(find(i), []).append(unit)
    blocks: list[dict] = []
    for members in grouped.values():
        # A block that placed nothing has no symbols to be a block of.
        if not any(u["anchored"] for u in members):
            continue
        pieces = _pieces(members, graph)
        if len(pieces) < 2:
            continue
        blocks.append({
            "id": f"B{len(blocks) + 1}",
            "sections": list(dict.fromkeys(u["section"] for u in members)),
            "clauses": list(dict.fromkeys(u["clause"] for u in members)),
            "touchpoints": list(dict.fromkeys(t for p in pieces for t in p["touchpoints"])),
            "pieces": pieces,
        })
    return blocks, unplaced
