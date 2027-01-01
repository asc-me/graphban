"""Which diagrams in a body cannot be drawn (GRPH-3011, PRD-142 "Write feedback").

A write that carries a body (`update_prd`, `create_prd`, `put_document`, `put_contract`,
and `create_item`/`update_item` with a description) answers with `diagram_problems`: one
`{block, lang, reason}` per ```mermaid or ```sketch block that will not draw. `block` is
the block's position among the diagram blocks of the body, counting from 1; a fence of any
other language is not counted.

A sketch is checked by the scene rules the renderer uses (`diagram_edit._parse_sketch`).
A Mermaid block is checked for an empty body, an unclosed fence and an unknown diagram
type on its first line. The full Mermaid grammar is not parsed here, so a Mermaid block
with no entry can still fail in the browser.

A problem never refuses the write. An empty list means the body was checked and nothing
was found.

Diagram text (GRPH-3237, PRD-157 "Diagram text"). `read_diagram` is the one parser for
the `%%` comment lines a Mermaid block can carry for the canvas, which other Mermaid
viewers ignore:

    %% flow "A person signs in"
    %%   1. browser > web: Opens the sign-in page
    %%   2. (screen) web > browser: Shows the form
    %% base: @spec:stack@3.0
    %% group edge "Edge": browser, cdn
    %% lane person "Person signing up": browser, web
    %% section "Sign in"

A step names two boxes and must follow a connection that exists, in either direction.
A step kind, in brackets after the number, is one of `STEP_KINDS`. A `%% group` names a
group and its members, without a `subgraph`. Only a flowchart shows flows, groups and
lanes; on any other type `diagram_problems` reports each such line. A `%% lane` is read the
same way and marks the group a lane: the canvas draws it as one role's band in a logic flow. A
`%% section "Name"` names a stretch of a sequence diagram; it sits at the top level,
not inside `alt`, `opt` or `loop`. A bad line is reported by `diagram_problems` with
its line number in the body; it never refuses the write.

Boxes and connections are read for flowcharts, state diagrams and ER diagrams, without
the full Mermaid grammar. A line of one of these that is not read here is listed in
`DiagramText.unread`, and then a step or a group is not checked against the names: a
problem names "a name that does not exist" only when every line was read.

The type tag (GRPH-3262, PRD-156 "Specs and PRDs"). A `%% type: auth-flow` line says what
a diagram is for; the drawing does not. `read_diagram` reads it into `DiagramText.type_tag`,
and `idea_only_blocks` answers which blocks of a body can never be a spec: a mind map, a
freeform sketch, a block with no tag or a tag nobody knows (both Freeform), and a tag that
does not fit the drawing. Only a system spec is gated by this; a PRD body, an item or a
reference document holds any diagram, tagged or not.
"""
# area: core
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services.diagram_edit import DiagramError, _fences, _parse_sketch

DIAGRAM_LANGS = ("mermaid", "sketch")

# The first word of a Mermaid diagram (mermaid 11). Compared case-sensitively, as mermaid
# does, except flowchart/graph which mermaid accepts in any case.
MERMAID_TYPES = frozenset({
    "flowchart", "graph", "sequenceDiagram", "classDiagram", "classDiagram-v2",
    "stateDiagram", "stateDiagram-v2", "erDiagram", "journey", "gantt", "pie",
    "quadrantChart", "requirementDiagram", "gitGraph", "C4Context", "C4Container",
    "C4Component", "C4Dynamic", "C4Deployment", "mindmap", "timeline", "zenuml",
    "sankey-beta", "sankey", "xychart-beta", "xychart", "block-beta", "block",
    "packet-beta", "packet", "kanban", "architecture-beta", "architecture",
    "radar-beta", "treemap-beta", "treemap",
})


def _mermaid_problem(inner: str) -> str | None:
    lines = inner.split("\n")
    i = 0
    # Front matter (`---` … `---`) holds config, not the diagram.
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip() == "---":
        i += 1
        while i < len(lines) and lines[i].strip() != "---":
            i += 1
        i += 1
    first = ""
    for line in lines[i:]:
        text = line.strip()
        if not text or text.startswith("%%"):
            continue
        first = text
        break
    if not first:
        return "the diagram is empty"
    word = first.split()[0].rstrip(":;")
    if word in MERMAID_TYPES or word.lower() in ("flowchart", "graph"):
        return None
    return f'unknown diagram type "{word}" on the first line'


STEP_KINDS = frozenset({"screen", "email", "device", "auto"})

# The types whose boxes and connections are read here. Every other type keeps only its
# `%%` lines, and its names are never checked.
_READ = frozenset({"flowchart", "stateDiagram", "stateDiagram-v2", "erDiagram"})
_DIRECTIONS = frozenset({"TB", "TD", "BT", "RL", "LR"})

_NAME = r"[A-Za-z_]\w*(?:-\w+)*"
_NAME_RE = re.compile(_NAME)
# A connection as Mermaid's lexer reads it: `-->`, `---`, `--x`, `<-->`, `o--o`, `---->`,
# `==>`, `-.->`, `-.-`, `~~~`. `_LINK_OPEN` starts one that carries its text inside
# (`-- text -->`, `== text ==>`, `-. text .->`), closed by the same family.
_LINK = re.compile(r"[xo<]?(?:--+[-xo>]|==+[=xo>]|-?\.+-[xo>]?|~~~+)")
_LINK_OPEN = re.compile(r"[xo<]?(--|==|-\.)")
_LINK_CLOSE = {"--": re.compile(r"--+[-xo>]"), "==": re.compile(r"==+[=xo>]"),
               "-.": re.compile(r"\.+-[xo>]?")}
# Shape openers, longest first, as Mermaid reads them.
_SHAPES = (("(((", ")))"), ("([", "])"), ("[[", "]]"), ("[(", ")]"), ("((", "))"),
           ("{{", "}}"), ("[/", "/]"), ("[\\", "\\]"), ("[/", "\\]"), ("[\\", "/]"),
           (">", "]"), ("(", ")"), ("[", "]"), ("{", "}"))
_OPAQUE = re.compile(r"^(?:classDef|class|style|linkStyle|click|direction|accTitle|accDescr)\b")
_STYLED = re.compile(rf"^(?:style|click)\s+({_NAME})(?!\S)")
_CLASSED = re.compile(r"^class\s+(\S+)\s+\S+\s*;?$")
# The bracket title is captured raw and trimmed in `_flow_line`: `\s*"?(.*?)"?\s*`
# let three parts of the pattern share a run of spaces, so a long run with no `]`
# backtracked over every split of it. `\s*+` never gives a space back.
_SUBGRAPH = re.compile(rf'^subgraph\s+(?:({_NAME})\s*+(?:\[(.*?)\])?|"(.*)")\s*$')
_FLOW_LINE = re.compile(r'^flow\s+"([^"]+)"\s*$')
_STEP_LINE = re.compile(
    rf"^(\d+)\.\s*(?:\((\w+)\)\s*)?({_NAME})\s*>\s*({_NAME})\s*:\s*(\S.*)$")
_BASE_LINE = re.compile(r"^base\s*:\s*(\S.*?)\s*$")
_TYPE_LINE = re.compile(r"^type\s*:\s*(\S+)\s*$")
# Possessive `\s*+`: two plain `\s*` around the optional title re-split a long run
# of spaces on every backtrack when the colon is absent, which is quadratic.
_GROUP_LINE = re.compile(rf'^(group|lane)\s+({_NAME})\s*+(?:"([^"]*)")?\s*+:\s*(.*)$')
_SECTION_LINE = re.compile(r'^section\s+"([^"]+)"\s*$')
_SECTION_WORD = re.compile(r"^section\b")
_SEQ_OPEN = re.compile(r"^(?:alt|opt|loop|par|critical|break|rect|box)\b")
_SEQ_END = re.compile(r"^end\b")
_STACK_LINE = re.compile(rf"^stack\s+({_NAME})\s*:\s*(\S+)\s*$")
_OFFMAP_LINE = re.compile(rf'^off-map\s+({_NAME})\s*:\s*"([^"]*)"\s*$')
_UNDRAWN_LINE = re.compile(r'^undrawn\s+(\S+?)\s*:\s*"([^"]*)"\s*$')
_DB_SHAPE = re.compile(rf"(?<![\w-])({_NAME})\s*\[\(")
_BOUNDARY_LINE = re.compile(rf"^boundary\s+({_NAME})\s*$")
_DATA_LINE = re.compile(rf"^data\s+({_NAME})\s*:\s*(\S.*)$")
_LINKLABEL_LINE = re.compile(rf"^link\s+({_NAME})\s*>\s*({_NAME})\s*:\s*(\S.*)$")
_KEYWORD = re.compile(r"^(?:flow|base|group|lane|type|stack|off-map|undrawn|boundary|data|link)\b|^\d+\.")
_STATE_END = rf"(\[\*\]|{_NAME})(?::::{_NAME})?"
_STATE_EDGE = re.compile(rf"^{_STATE_END}\s*-->\s*{_STATE_END}\s*(?::.*)?$")
_STATE_ALIAS = re.compile(rf'^state\s+"[^"]*"\s+as\s+({_NAME})\s*\{{?$')
_STATE_BLOCK = re.compile(rf"^state\s+({_NAME})\s*(?:<<\w+>>|\[\[\w+\]\]|\{{)?$")
_STATE_DESC = re.compile(rf"^({_NAME})(?::::{_NAME})?\s*(?::.*)?$")
_STATE_NOTE = re.compile(rf"^note\s+(?:right|left)\s+of\s+({_NAME})\s*(:.*)?$")
_STATE_QUIET = re.compile(r"^(?:hide\s+empty\s+description|scale\s+\d+(?:\s+\w+)?)$")
_ER_REL = re.compile(rf"^({_NAME})\s+[|o{{}}]+(?:--|\.\.)[|o{{}}]+\s+({_NAME})\s*(?::.*)?$")
_ER_ENTITY = re.compile(rf"^({_NAME})\s*(\{{)?$")

Span = tuple[int, int]


@dataclass
class Box:
    id: str
    label: str
    line: int
    group: str | None = None


@dataclass
class Connection:
    source: str
    target: str
    line: int
    label: str | None = None


@dataclass
class Group:
    id: str
    label: str
    line: int
    parent: str | None = None
    members: list[str] = field(default_factory=list)
    lane: bool = False


@dataclass
class Step:
    number: int
    source: str
    target: str
    text: str
    line: int
    kind: str | None = None


@dataclass
class Flow:
    name: str
    line: int
    steps: list[Step] = field(default_factory=list)


@dataclass
class DiagramText:
    """What a Mermaid block says, as the canvas reads it. `line` is 1-based in the block."""
    type: str
    boxes: dict[str, Box] = field(default_factory=dict)
    connections: list[Connection] = field(default_factory=list)
    groups: dict[str, Group] = field(default_factory=dict)
    flows: list[Flow] = field(default_factory=list)
    base: str | None = None
    # The `%% type:` tag (GRPH-3262), as written. None when the block carries no type line.
    type_tag: str | None = None
    # The lines of a read type that could not be read. Mermaid may still draw them, so a
    # box or connection can be missing from `boxes` and `connections`.
    unread: list[int] = field(default_factory=list)
    # True when every box and connection was read. Only then are the names in a step or
    # a group checked: a name this parser missed is not a name that does not exist.
    names_known: bool = False
    # Where each line names a box or group, as `(start, end)` in that line. An edit that
    # renames one changes these and nothing else.
    names: dict[int, list[Span]] = field(default_factory=dict)
    problems: list[dict] = field(default_factory=list)
    # GRPH-3460: `%% stack <box>: <id>` links a box to an id in the Stack map;
    # `%% off-map <box>: "<reason>"` declares a box that will never be in it;
    # `%% undrawn <id>: "<reason>"` declares a Stack component deliberately not drawn.
    stack_links: dict[str, str] = field(default_factory=dict)
    off_map: dict[str, str] = field(default_factory=dict)
    undrawn: dict[str, str] = field(default_factory=dict)
    # GRPH-3461: `%% boundary <group>` marks a group as a trust boundary;
    # `%% data <box>: <class>, ...` says what a store holds;
    # `%% link <a> > <b>: auth=<x>, transit=<y>` labels a connection.
    boundaries: dict[str, int] = field(default_factory=dict)
    data: dict[str, list[str]] = field(default_factory=dict)
    data_lines: dict[str, int] = field(default_factory=dict)
    # Boxes drawn with the database shape, `id[(label)]`.
    db_boxes: set[str] = field(default_factory=set)
    links: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    link_lines: dict[tuple[str, str], int] = field(default_factory=dict)

    def problem(self, line: int, reason: str) -> None:
        self.problems.append({"line": line, "reason": reason})


@dataclass
class _Cursor:
    """Where the reader is: the open groups `(id, line)`, and the line that ends a note or
    an entity, inside which nothing is read."""
    stack: list[tuple[str | None, int]] = field(default_factory=list)
    until: str | None = None


def _shape_at(line: str, i: int) -> tuple[int, int, int] | None:
    """The shape that opens at `i`: where its closer starts, and the lengths of its opener
    and closer. None when no shape opens there."""
    best: tuple[int, int, int] | None = None  # (where it closes, opener length, closer length)
    for open_, close in _SHAPES:
        if not line.startswith(open_, i):
            continue
        if best is not None and len(open_) < best[1]:
            break
        start = i + len(open_)
        if line.startswith('"', start):
            # A quoted label can hold the closing characters.
            quote = line.find('"', start + 1)
            if quote < 0:
                continue
            start = quote + 1
        end = line.find(close, start)
        if end >= 0 and (best is None or end < best[0]):
            best = (end, len(open_), len(close))
    return best


def _read_shape(line: str, i: int) -> tuple[str, int] | None:
    """The label of the shape that opens at `i` and where it ends, or None."""
    best = _shape_at(line, i)
    if best is None:
        return None
    end, opened, closed = best
    label = line[i + opened:end].strip()
    if len(label) >= 2 and label[0] == '"' and label[-1] == '"':
        label = label[1:-1]
    return label.replace("#quot;", '"'), end + closed


def _flow_tokens(line: str) -> list[tuple[str, int, int, str | None, str | None]]:
    """A flowchart line as `(kind, start, end, a, b)`: a `node` (its id at start:end, a the
    id, b its label or None), a `link` (a its text or None), `&`, `;`, or `?` for a
    character that is none of these."""
    out: list[tuple[str, int, int, str | None, str | None]] = []
    i, n = 0, len(line)
    after_node = False
    # Opener families whose closer search already failed on this line. `i` only
    # advances, so a closer absent after one opener is absent after every later
    # one; re-searching the tail per opener made a line of them quadratic.
    no_closer: set[str] = set()
    while i < n:
        ch = line[i]
        if ch in " \t":
            i += 1
            continue
        if ch in "&;":
            out.append((ch, i, i + 1, None, None))
            after_node = False
            i += 1
            continue
        if after_node:
            # Only after a box: `o--o` at the start of one is the box `o`, then a link.
            end, text = -1, None
            m = _LINK.match(line, i)
            if m:
                end = m.end()
            else:
                opened = _LINK_OPEN.match(line, i)
                closed = None
                if opened and opened.group(1) not in no_closer:
                    closed = _LINK_CLOSE[opened.group(1)].search(line, opened.end())
                    if closed is None:
                        no_closer.add(opened.group(1))
                if opened and closed:
                    end, text = closed.end(), line[opened.end():closed.start()].strip().strip('"')
            if end >= 0:
                bar = end
                while bar < n and line[bar] in " \t":
                    bar += 1
                if bar < n and line[bar] == "|":
                    close = line.find("|", bar + 1)
                    if close >= 0:
                        end, text = close + 1, line[bar + 1:close].strip().strip('"')
                out.append(("link", i, end, text, None))
                after_node = False
                i = end
                continue
        m = _NAME_RE.match(line, i)
        if not m:
            out.append(("?", i, i + 1, None, None))
            i += 1
            continue
        i = m.end()
        label = None
        shape = _read_shape(line, i)
        if shape:
            label, i = shape
        if line.startswith(":::", i):
            cls = _NAME_RE.match(line, i + 3)
            if cls:
                i = cls.end()
        out.append(("node", m.start(), m.end(), m.group(0), label))
        after_node = True
    return out


def _scan_flow_line(line: str) -> tuple[list[tuple[str, str | None]], list[tuple[str, str, str | None]], list[Span]] | None:
    """The boxes `(id, label or None)` and connections a flowchart line names, and where
    each id is in the line. None when the line cannot be read."""
    boxes: list[tuple[str, str | None]] = []
    edges: list[tuple[str, str, str | None]] = []
    spans: list[Span] = []
    left: list[str] = []  # the boxes before the open link: `a & b -->`
    here: list[str] = []
    text: str | None = None
    linked = False
    want = True  # the next token must be a box

    def close() -> None:
        if linked:
            edges.extend((a, b, text) for a in left for b in here)

    for kind, start, end, a, b in _flow_tokens(line):
        if kind == "node":
            if not want:
                return None
            here.append(a or "")
            boxes.append((a or "", b))
            spans.append((start, end))
            want = False
        elif kind == "&":
            if want:
                return None
            want = True
        elif kind == "link":
            if want:
                return None
            close()
            left, here, text, linked, want = here, [], a, True, True
        elif kind == ";":
            if want and (here or linked):
                return None
            close()
            left, here, text, linked, want = [], [], None, False, True
        else:
            return None
    if want and (here or linked):
        return None
    close()
    return (boxes, edges, spans) if boxes else None


def _opaque_names(text: str) -> list[Span] | None:
    """Where a `style`, `click` or `class` line names a box. An empty list for a line that
    names none (`classDef`, `linkStyle`, `direction`), None for any other line."""
    if not _OPAQUE.match(text):
        return None
    m = _STYLED.match(text)
    if m:
        return [m.span(1)]
    m = _CLASSED.match(text)
    if m:
        return [(m.start(1) + x.start(), m.start(1) + x.end()) for x in _NAME_RE.finditer(m.group(1))]
    return []


def _header(lines: list[str]) -> tuple[int, str]:
    """Index of the type line and its first word ('' when the block is empty)."""
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip() == "---":
        i += 1
        while i < len(lines) and lines[i].strip() != "---":
            i += 1
        i += 1
    while i < len(lines):
        text = lines[i].strip()
        if text and not text.startswith("%%"):
            return i, text.split()[0].rstrip(":;")
        i += 1
    return len(lines), ""


def _add_box(d: DiagramText, nid: str, label: str | None, line: int, group: str | None) -> None:
    box = d.boxes.get(nid)
    if box is None:
        if nid in d.groups:
            return
        d.boxes[nid] = Box(id=nid, label=label if label is not None else nid, line=line, group=group)
        if group is not None:
            d.groups[group].members.append(nid)
        return
    if label is not None and box.label == box.id:
        box.label = label
    if group is None or box.group == group:
        return
    # Mermaid moves a box into a subgraph that names it later, unless an earlier, closed
    # subgraph holds it: the box joins only from the top level or from a subgraph still
    # open around this one, which is one of `group`'s parents.
    joins = box.group is None
    g: str | None = group
    while g is not None and not joins:
        joins = g == box.group
        g = d.groups[g].parent
    if not joins:
        return
    if box.group is not None:
        d.groups[box.group].members.remove(nid)
    box.group = group
    d.groups[group].members.append(nid)


def _flow_line(d: DiagramText, cur: _Cursor, text: str, lineno: int) -> list[Span] | None:
    if text == "end":
        if not cur.stack:
            return None
        cur.stack.pop()
        return []
    parent = cur.stack[-1][0] if cur.stack else None
    if re.match(r"subgraph\b", text):
        m = _SUBGRAPH.match(text)
        if not m:
            # Still a group to Mermaid: its `end` must not close the group outside it.
            cur.stack.append((None, lineno))
            return None
        at = 1 if m.group(1) else 3
        gid = m.group(at)
        title = m.group(2)
        if title is not None:
            # What `\s*"?(.*?)"?\s*` used to capture: whitespace off both ends,
            # then at most one quote off each end, independently.
            title = title.strip()
            if title.startswith('"'):
                title = title[1:]
            if title.endswith('"'):
                title = title[:-1]
        if gid not in d.groups:
            # A connection above can name the group before this line opens it.
            early = d.boxes.pop(gid, None)
            if early is not None and early.group is not None:
                d.groups[early.group].members.remove(gid)
            d.groups[gid] = Group(id=gid, label=title or m.group(3) or gid, line=lineno, parent=parent)
            if parent is not None:
                d.groups[parent].members.append(gid)
        cur.stack.append((gid, lineno))
        return [m.span(at)]
    spans = _opaque_names(text)
    if spans is not None:
        return spans
    scan = _scan_flow_line(text)
    if scan is None:
        return None
    boxes, edges, spans = scan
    for nid, label in boxes:
        _add_box(d, nid, label, lineno, parent)
    for src, dst, label in edges:
        d.connections.append(Connection(source=src, target=dst, line=lineno, label=label))
    return spans


def _state_line(d: DiagramText, cur: _Cursor, text: str, lineno: int) -> list[Span] | None:
    m = _STATE_NOTE.match(text)
    if m:
        if m.group(2) is None:
            cur.until = "end note"
        return [m.span(1)]
    if text in ("}", "--") or _STATE_QUIET.match(text):
        return []
    spans = _opaque_names(text)
    if spans is not None:
        return spans
    m = _STATE_EDGE.match(text)
    if m:
        ends = [g for g in (1, 2) if m.group(g) != "[*]"]
        for g in ends:
            _add_box(d, m.group(g), None, lineno, None)
        if len(ends) == 2:
            d.connections.append(Connection(source=m.group(1), target=m.group(2), line=lineno))
        return [m.span(g) for g in ends]
    m = _STATE_ALIAS.match(text) or _STATE_BLOCK.match(text) or _STATE_DESC.match(text)
    if m:
        _add_box(d, m.group(1), None, lineno, None)
        return [m.span(1)]
    return None


def _er_line(d: DiagramText, cur: _Cursor, text: str, lineno: int) -> list[Span] | None:
    spans = _opaque_names(text)
    if spans is not None:
        return spans
    m = _ER_REL.match(text)
    if m:
        _add_box(d, m.group(1), None, lineno, None)
        _add_box(d, m.group(2), None, lineno, None)
        d.connections.append(Connection(source=m.group(1), target=m.group(2), line=lineno))
        return [m.span(1), m.span(2)]
    m = _ER_ENTITY.match(text)
    if m:
        _add_box(d, m.group(1), None, lineno, None)
        if m.group(2):
            cur.until = "}"  # the attributes of the entity
        return [m.span(1)]
    return None


_LINE = {"flowchart": _flow_line, "stateDiagram": _state_line, "stateDiagram-v2": _state_line,
         "erDiagram": _er_line}


def read_diagram(inner: str) -> DiagramText:
    """Read one Mermaid block: boxes, connections, groups, flows, base and the problems in
    its `%%` lines. Never raises. A line of a flowchart, state diagram or ER diagram that
    it cannot read is listed in `unread`, and then no name is reported as missing."""
    lines = (inner or "").split("\n")
    head, word = _header(lines)
    d = DiagramText(type=word)
    family = "flowchart" if word.lower() in ("flowchart", "graph") else word
    read_line = _LINE.get(family)
    cur = _Cursor()
    comments: list[tuple[int, int, str]] = []
    seq_depth = 0
    seq_depth_at: dict[int, int] = {}
    sequence = word == "sequenceDiagram"
    for idx, raw in enumerate(lines):
        text = raw.strip()
        lineno = idx + 1
        off = len(raw) - len(raw.lstrip())
        if text.startswith("%%"):
            if not text.startswith("%%{"):
                said = text[2:].lstrip()
                comments.append((lineno, off + len(text) - len(said), said))
            if sequence:
                seq_depth_at[lineno] = seq_depth
            continue
        if sequence and text:
            if _SEQ_OPEN.match(text):
                seq_depth += 1
            elif _SEQ_END.match(text) and seq_depth:
                seq_depth -= 1
            seq_depth_at[lineno] = seq_depth
        if idx < head or not text or read_line is None:
            continue
        if idx == head:
            # `graph TD; a --> b` puts a statement on the type line.
            rest = text[len(text.split()[0]):].strip().rstrip(";").strip()
            if rest and not (family == "flowchart" and rest in _DIRECTIONS):
                d.unread.append(lineno)
            continue
        if cur.until is not None:
            if text == cur.until:
                cur.until = None
            continue
        if family == "flowchart":
            d.db_boxes.update(m.group(1) for m in _DB_SHAPE.finditer(text))
        spans = read_line(d, cur, text, lineno)
        if spans is None:
            d.unread.append(lineno)
        elif spans:
            d.names[lineno] = [(a + off, b + off) for a, b in spans]
    # A group left open: Mermaid does not draw the block.
    d.unread = sorted({*d.unread, *(line for _gid, line in cur.stack)})
    d.names_known = read_line is not None and not d.unread
    _read_comments(d, comments, seq_depth_at)
    d.problems.sort(key=lambda p: p["line"])
    return d


def _read_comments(d: DiagramText, comments: list[tuple[int, int, str]],
                   seq_depth_at: dict[int, int] | None = None) -> None:
    flow: Flow | None = None
    declared: list[tuple[Group, list[str]]] = []
    depth_at = seq_depth_at or {}
    for lineno, off, text in comments:
        if d.type == "sequenceDiagram" and _SECTION_WORD.match(text):
            m = _SECTION_LINE.match(text)
            if not m:
                d.problem(lineno, f"could not read the line: %% {text}")
                continue
            if depth_at.get(lineno, 0) > 0:
                d.problem(lineno, "a %% section line sits inside a block")
            continue
        if not _KEYWORD.match(text):
            continue
        m = _FLOW_LINE.match(text)
        if m:
            flow = Flow(name=m.group(1), line=lineno)
            d.flows.append(flow)
            continue
        m = _STEP_LINE.match(text)
        if m:
            number, kind, src, dst, what = int(m.group(1)), m.group(2), m.group(3), m.group(4), m.group(5)
            d.names.setdefault(lineno, []).extend((a + off, b + off) for a, b in (m.span(3), m.span(4)))
            if flow is None:
                d.problem(lineno, f"step {number} is not under a %% flow line")
                continue
            if kind is not None and kind not in STEP_KINDS:
                d.problem(lineno, f'unknown step kind "{kind}" (use {", ".join(sorted(STEP_KINDS))})')
                kind = None
            expected = len(flow.steps) + 1
            if number != expected:
                d.problem(lineno, f'step {number} of flow "{flow.name}" should be step {expected}')
            flow.steps.append(Step(number=number, source=src, target=dst, text=what.strip(),
                                   line=lineno, kind=kind))
            continue
        m = _BASE_LINE.match(text)
        if m:
            if d.base is not None:
                d.problem(lineno, "the diagram names a second base")
            else:
                d.base = m.group(1)
            continue
        m = _TYPE_LINE.match(text)
        if m:
            if d.type_tag is not None:
                d.problem(lineno, "the diagram names a second type")
            else:
                d.type_tag = m.group(1)
            continue
        m = _STACK_LINE.match(text)
        if m:
            _read_link(d, lineno, off, m, "stack")
            continue
        m = _OFFMAP_LINE.match(text)
        if m:
            _read_link(d, lineno, off, m, "off-map")
            continue
        m = _UNDRAWN_LINE.match(text)
        if m:
            if not m.group(2).strip():
                d.problem(lineno, f'undrawn "{m.group(1)}" needs a reason')
            elif m.group(1) in d.undrawn:
                d.problem(lineno, f'"{m.group(1)}" is already declared undrawn')
            else:
                d.undrawn[m.group(1)] = m.group(2).strip()
            continue
        if _read_security(d, lineno, text):
            continue
        m = _GROUP_LINE.match(text)
        if m:
            word = m.group(1)
            gid = m.group(2)
            members = [x.strip() for x in m.group(4).split(",") if x.strip()]
            bad = [x for x in members if not _NAME_RE.fullmatch(x)]
            if bad or not members:
                d.problem(lineno, f'could not read the members of {word} "{gid}"')
                continue
            at = m.start(4) + off
            d.names.setdefault(lineno, []).extend(
                [(m.start(2) + off, m.end(2) + off)]
                + [(at + x.start(), at + x.end()) for x in _NAME_RE.finditer(m.group(4))])
            if gid in d.groups or gid in d.boxes:
                d.problem(lineno, f'"{gid}" is already a name in this diagram')
                continue
            group = Group(id=gid, label=m.group(3) or gid, line=lineno, lane=word == "lane")
            d.groups[gid] = group
            declared.append((group, members))
            continue
        d.problem(lineno, f"could not read the line: %% {text}")
    for group, members in declared:
        word = "lane" if group.lane else "group"
        for member in members:
            if d.names_known and member not in d.boxes and member not in d.groups:
                d.problem(group.line, f'{word} "{group.id}" names "{member}", which does not exist')
                continue
            group.members.append(member)
            if member in d.groups and d.groups[member].parent is None and member != group.id:
                d.groups[member].parent = group.id
            elif member in d.boxes and d.boxes[member].group is None:
                d.boxes[member].group = group.id
    if d.names_known:
        for gid, line in d.boundaries.items():
            if gid not in d.groups:
                d.problem(line, f'boundary "{gid}" is not a group in this diagram')
        for box, line in d.data_lines.items():
            if box not in d.boxes:
                d.problem(line, f'"{box}" is not a box in this diagram')
        for (a, b), line in d.link_lines.items():
            if a not in d.boxes or b not in d.boxes:
                d.problem(line, f'link "{a} > {b}" names a box that is not in this diagram')
            elif not any({c.source, c.target} == {a, b} for c in d.connections):
                d.problem(line, f'link "{a} > {b}" is not a connection in this diagram')
        for box in [*d.stack_links, *d.off_map]:
            if box not in d.boxes:
                d.problem(_link_line(comments, box), f'"{box}" is not a box in this diagram')
    for group, _members in declared:
        if _contains_itself(d, group.id):
            word = "lane" if group.lane else "group"
            d.problem(group.line, f'{word} "{group.id}" contains itself')
    if not d.names_known:
        return
    linked = {(c.source, c.target) for c in d.connections}
    for flow_ in d.flows:
        for step in flow_.steps:
            missing = [x for x in (step.source, step.target) if x not in d.boxes and x not in d.groups]
            if missing:
                d.problem(step.line, f'step {step.number} names "{missing[0]}", which does not exist')
                continue
            if (step.source, step.target) not in linked and (step.target, step.source) not in linked:
                d.problem(step.line, f'step {step.number} goes from "{step.source}" to "{step.target}", '
                                     "which are not connected")


DATA_CLASSES = ("public", "internal", "personal", "credentials", "payment")
LINK_AUTH = ("none", "session", "token", "key", "mtls", "sso")
LINK_TRANSIT = ("tls", "ssh", "local", "none")


def _read_security(d: DiagramText, lineno: int, text: str) -> bool:
    """Read a `boundary`, `data` or `link` line (GRPH-3461). True when the line was one of
    them, good or bad; a bad one is a problem and never refuses a save."""
    m = _BOUNDARY_LINE.match(text)
    if m:
        if m.group(1) in d.boundaries:
            d.problem(lineno, f'"{m.group(1)}" is already marked a boundary')
        else:
            d.boundaries[m.group(1)] = lineno
        return True
    if re.match(r"^boundary\b", text):
        d.problem(lineno, f"could not read the line: %% {text}")
        return True
    m = _DATA_LINE.match(text)
    if m:
        box = m.group(1)
        classes = [c.strip() for c in m.group(2).split(",")]
        bad = [c for c in classes if c not in DATA_CLASSES]
        if bad:
            d.problem(lineno, f'unknown data class "{bad[0]}" (use {", ".join(DATA_CLASSES)})')
        elif box in d.data:
            d.problem(lineno, f'"{box}" already has a data line')
        else:
            d.data[box] = classes
            d.data_lines[box] = lineno
        return True
    if re.match(r"^data\b", text):
        d.problem(lineno, f"could not read the line: %% {text}")
        return True
    m = _LINKLABEL_LINE.match(text)
    if m:
        a, b = m.group(1), m.group(2)
        got: dict[str, str] = {}
        err = None
        for pair in (x.strip() for x in m.group(3).split(",")):
            k, eq, v = pair.partition("=")
            k, v = k.strip(), v.strip()
            allowed = {"auth": LINK_AUTH, "transit": LINK_TRANSIT}.get(k)
            if not eq or allowed is None:
                err = f'could not read "{pair}" (use auth=... and transit=...)'
            elif v not in allowed:
                err = f'{k}={v} is not one of {", ".join(allowed)}'
            elif k in got:
                err = f"{k} is given twice"
            else:
                got[k] = v
            if err:
                break
        if err:
            d.problem(lineno, err)
        elif (a, b) in d.links:
            d.problem(lineno, f'"{a} > {b}" already has a link line')
        else:
            d.links[(a, b)] = got
            d.link_lines[(a, b)] = lineno
        return True
    if re.match(r"^link\b", text):
        d.problem(lineno, f"could not read the line: %% {text}")
        return True
    return False


def _link_line(comments: list[tuple[int, int, str]], box: str) -> int:
    pat = re.compile(rf"^(?:stack|off-map)\s+{re.escape(box)}\s*:")
    return next((n for n, _o, t in comments if pat.match(t)), 1)


def _read_link(d: DiagramText, lineno: int, off: int, m: re.Match, word: str) -> None:
    box, value = m.group(1), m.group(2).strip()
    d.names.setdefault(lineno, []).append((m.start(1) + off, m.end(1) + off))
    if word == "off-map" and not value:
        d.problem(lineno, f'off-map "{box}" needs a reason')
    elif box in d.stack_links or box in d.off_map:
        d.problem(lineno, f'"{box}" already has a stack or off-map line: one box links to one id')
    elif word == "stack":
        d.stack_links[box] = value
    else:
        d.off_map[box] = value


def _contains_itself(d: DiagramText, gid: str) -> bool:
    seen: set[str] = set()
    todo = list(d.groups[gid].members)
    while todo:
        cur = todo.pop()
        if cur == gid:
            return True
        if cur in seen or cur not in d.groups:
            continue
        seen.add(cur)
        todo.extend(d.groups[cur].members)
    return False


def _unshown_lines(d: DiagramText) -> list[dict]:
    """The flow, step, group and lane lines of a drawing no view shows them on (GRPH-3369).
    Only a flowchart reaches the canvas; every other type is a plain picture."""
    if _drawing_family(d.type) == "flowchart":
        return []
    why = f"is not shown: only a flowchart or graph shows flows and groups, not {d.type}"
    named = [(f.line, f'flow "{f.name}"') for f in d.flows]
    named += [(s.line, f'step {s.number} of flow "{f.name}"') for f in d.flows for s in f.steps]
    named += [(g.line, f'{"lane" if g.lane else "group"} "{g.id}"') for g in d.groups.values()]
    return [{"line": line, "reason": f"{what} {why}"} for line, what in named]


def diagram_problems(body: str | None) -> list[dict]:
    """One `{block, lang, reason}` per diagram block that cannot be drawn, in body order,
    then one `{block, lang, reason, line}` per bad `%%` line of a block that can, where
    `line` counts from 1 in the whole body."""
    out: list[dict] = []
    position = 0
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        position += 1
        reason: str | None
        if not fence.closed:
            reason = "the fence is not closed"
        elif fence.lang == "sketch":
            try:
                _parse_sketch(fence.inner)
                reason = None
            except DiagramError as e:
                reason = str(e)
        else:
            reason = _mermaid_problem(fence.inner)
            if reason is None:
                d = read_diagram(fence.inner)
                for p in sorted(d.problems + _unshown_lines(d), key=lambda p: p["line"]):
                    out.append({"block": position, "lang": fence.lang, "reason": p["reason"],
                                "line": fence.start + 1 + p["line"]})
        if reason:
            out.append({"block": position, "lang": fence.lang, "reason": reason})
    return out


# ---------------------------------------------------------------------------------------
# The type tag (GRPH-3262, PRD-156 "Specs and PRDs"). The tag says what a diagram is for;
# the drawing does not. A spec type can become a spec only when its tag fits the drawing.
# Mind map and freeform are always ideas. No tag, or a tag nobody knows, means Freeform.
# ---------------------------------------------------------------------------------------

#: Types that can become a spec when the tag fits the drawing.
SPEC_TYPE_TAGS = frozenset({"user-flow", "auth-flow", "logic-flow", "architecture", "data-model"})
#: Types that are always an idea, whatever the drawing.
IDEA_TYPE_TAGS = frozenset({"mind-map", "freeform"})
ALL_TYPE_TAGS = SPEC_TYPE_TAGS | IDEA_TYPE_TAGS

# The drawing families each spec type may be drawn as. Freeform fits any drawing, so it is
# not listed; it is always an idea anyway.
_TYPE_DRAWINGS = {
    "user-flow": frozenset({"flowchart", "journey"}),
    "auth-flow": frozenset({"sequence", "flowchart", "state"}),
    "logic-flow": frozenset({"flowchart", "state", "sequence"}),
    "architecture": frozenset({"flowchart", "architecture", "c4"}),
    "data-model": frozenset({"er", "class"}),
    "mind-map": frozenset({"mindmap"}),
}


def _drawing_family(word: str) -> str:
    """The drawing family of a Mermaid first word, for the tag-fit check."""
    w = (word or "").lower()
    if w in ("flowchart", "graph"):
        return "flowchart"
    if w == "journey":
        return "journey"
    if w == "sequencediagram":
        return "sequence"
    if w in ("statediagram", "statediagram-v2"):
        return "state"
    if w == "erdiagram":
        return "er"
    if w in ("classdiagram", "classdiagram-v2"):
        return "class"
    if w in ("architecture", "architecture-beta"):
        return "architecture"
    if w.startswith("c4"):
        return "c4"
    if w == "mindmap":
        return "mindmap"
    return w


# Every drawing family the server knows: Mermaid types collapsed to families, plus the
# sketch block. A family no spec type lists (gantt, pie, …) is idea-only until a type
# names it. Tests walk this set so a drawing added later is walked too (GRPH-3265).
SPEC_DRAWINGS = frozenset(_drawing_family(t) for t in MERMAID_TYPES) | frozenset({"sketch"})


def _classify_block(lang: str, inner: str) -> tuple[str, str | None, bool, str]:
    """`(drawing, tag, idea_only, reason)` for one diagram block. `reason` names the drawing
    and the tag when the block is an idea; it is empty when the block can be a spec."""
    if lang == "sketch":
        return "sketch", None, True, "a freeform sketch is always an idea"
    d = read_diagram(inner)
    word = d.type
    family = _drawing_family(word)
    tag = d.type_tag
    if family == "mindmap":
        if tag is not None and tag != "mind-map":
            return family, tag, True, (
                f"drawn as a mind map but tagged {tag!r}: the tag does not fit the drawing, "
                "and a mind map is always an idea")
        return family, tag, True, "a mind map is always an idea"
    if tag is None:
        return family, None, True, (
            f"drawn as {word!r} with no type tag; no tag means Freeform, which is always an idea")
    if tag not in ALL_TYPE_TAGS:
        return family, tag, True, (
            f"drawn as {word!r} with unknown type tag {tag!r}; it stays Freeform, "
            "which is always an idea")
    if tag in IDEA_TYPE_TAGS:
        return family, tag, True, f"type {tag!r} is always an idea"
    if family not in _TYPE_DRAWINGS[tag]:
        return family, tag, True, (
            f"drawn as {word!r} but tagged {tag!r}: the tag does not fit the drawing")
    return family, tag, False, ""


def _listed_type(drawing: str, tag: str | None) -> str:
    """The type one block is listed under, drawing first: a mind map is `mind-map` whatever
    its tag and a sketch is `freeform`, because each has one possible type and needs no
    tag (P156). Any other drawing is its tag when the tag is a known type, else `freeform`."""
    if drawing == "mindmap":
        return "mind-map"
    if drawing == "sketch":
        return "freeform"
    return tag if tag in ALL_TYPE_TAGS else "freeform"


def diagram_type(body: str | None) -> str:
    """The one type a document is listed and filtered under (GRPH-3271): always one of
    `ALL_TYPE_TAGS`. It reads each block through `_classify_block`, so the list and the
    spec gate cannot disagree about what a mind map or a sketch is.

    A document can hold several diagrams of different types and is listed under one:
    - the tag of the first block that can be a spec (its tag fits its drawing), since
      that diagram is what makes the document a spec;
    - failing that, the type of the first block that is not freeform (a mind map, or a
      known tag on a drawing it does not fit);
    - failing that, `freeform`: no diagram block, only sketches, or no known tag.
    This is the row's main type; the filter matches every type in `diagram_type_set`.
    """
    first = ""
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        drawing, tag, idea_only, _ = _classify_block(fence.lang, fence.inner)
        if not idea_only:
            return tag
        listed = _listed_type(drawing, tag)
        if not first and listed != "freeform":
            first = listed
    return first or "freeform"


def diagram_types(body: str | None) -> list[dict]:
    """One `{block, type}` per diagram block in body order (GRPH-3274), `block` counting
    from 1 as `diagram_problems` does. `type` is the type the block is listed under: its
    tag when that fits, else `freeform` / `mind-map` (the same reading as `diagram_type`)."""
    out: list[dict] = []
    position = 0
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        position += 1
        drawing, tag, idea_only, _ = _classify_block(fence.lang, fence.inner)
        out.append({"block": position, "type": _listed_type(drawing, tag) if idea_only else tag})
    return out


def diagram_type_set(body: str | None) -> list[str]:
    """Every distinct type a document holds a diagram of, in body order (GRPH-3398): what the
    type filter matches. A document with no diagram block is `["freeform"]`, as `diagram_type`."""
    seen: list[str] = []
    for entry in diagram_types(body):
        if entry["type"] not in seen:
            seen.append(entry["type"])
    return seen or ["freeform"]


def idea_only_blocks(body: str | None) -> list[dict]:
    """One `{block, lang, drawing, tag, reason}` per diagram block that can never be a spec,
    in body order (GRPH-3262). `block` counts diagram blocks from 1, as `diagram_problems`
    does. Empty: every diagram block was checked and its type can be a spec.

    A mind map, a freeform sketch, a block with no tag or a tag nobody knows (both Freeform),
    and a tag that does not fit the drawing are all ideas. Only a system spec is gated by
    this; a PRD body, an item or a reference document holds any diagram, tagged or not.
    """
    out: list[dict] = []
    position = 0
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        position += 1
        drawing, tag, idea_only, reason = _classify_block(fence.lang, fence.inner)
        if idea_only:
            out.append({"block": position, "lang": fence.lang, "drawing": drawing,
                        "tag": tag, "reason": reason})
    return out


def has_spec_diagram(body: str | None) -> bool:
    """Whether the body holds at least one diagram that can be a spec (GRPH-3334, P156
    "What a spec contains"): a block whose type tag fits its drawing. One function for
    accept-as-built and the grill hold (GRPH-3267). A body with no diagram block at all
    is False — an absence the acceptance refusal names, never a clean pass."""
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        _, _, idea_only, _ = _classify_block(fence.lang, fence.inner)
        if not idea_only:
            return True
    return False
