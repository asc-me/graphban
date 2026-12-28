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

A step names two boxes and must follow a connection that exists, in either direction.
A step kind, in brackets after the number, is one of `STEP_KINDS`. A `%% group` names a
group and its members, for a type with no `subgraph`. A bad line is reported by
`diagram_problems` with its line number in the body; it never refuses the write.
"""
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

_NAME = r"[A-Za-z_]\w*(?:-\w+)*"
_NAME_RE = re.compile(_NAME)
_EDGE_OPS = ("-.->", "==>", "-->", "---", "--x", "--o", "<-->", "-.-", "===")
# Shape openers, longest first, as Mermaid reads them.
_SHAPES = (("(((", ")))"), ("([", "])"), ("[[", "]]"), ("[(", ")]"), ("((", "))"),
           ("{{", "}}"), ("[/", "/]"), ("[\\", "\\]"), ("[/", "\\]"), ("[\\", "/]"),
           (">", "]"), ("(", ")"), ("[", "]"), ("{", "}"))
_OPAQUE = re.compile(r"^(?:classDef|class|style|linkStyle|click|direction|accTitle|accDescr)\b")
_SUBGRAPH = re.compile(rf'^subgraph\s+(?:({_NAME})\s*(?:\[\s*"?(.*?)"?\s*\])?|"(.*)")\s*$')
_FLOW_LINE = re.compile(r'^flow\s+"([^"]+)"\s*$')
_STEP_LINE = re.compile(
    rf"^(\d+)\.\s*(?:\((\w+)\)\s*)?({_NAME})\s*>\s*({_NAME})\s*:\s*(\S.*)$")
_BASE_LINE = re.compile(r"^base\s*:\s*(\S.*?)\s*$")
_GROUP_LINE = re.compile(rf'^group\s+({_NAME})\s*(?:"([^"]*)")?\s*:\s*(.*)$')
_KEYWORD = re.compile(r"^(?:flow|base|group)\b|^\d+\.")
_STATE_EDGE = re.compile(rf"^(\[\*\]|{_NAME})\s*-->\s*(\[\*\]|{_NAME})\s*(?::.*)?$")
_STATE_ALIAS = re.compile(rf'^state\s+"[^"]*"\s+as\s+({_NAME})\s*$')
_STATE_BLOCK = re.compile(rf"^state\s+({_NAME})\b")
_ER_REL = re.compile(rf"^({_NAME})\s+[|o{{}}]+(?:--|\.\.)[|o{{}}]+\s+({_NAME})\s*(?::.*)?$")
_ER_ENTITY = re.compile(rf"^({_NAME})\s*\{{\s*$")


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
    # True when boxes and connections were read, so names and steps can be checked.
    names_known: bool = False
    problems: list[dict] = field(default_factory=list)

    def problem(self, line: int, reason: str) -> None:
        self.problems.append({"line": line, "reason": reason})


def _read_shape(line: str, i: int) -> tuple[str, int] | None:
    for open_, close in _SHAPES:
        if not line.startswith(open_, i):
            continue
        end = line.find(close, i + len(open_))
        if end < 0:
            continue
        label = line[i + len(open_):end].strip()
        if len(label) >= 2 and label[0] == '"' and label[-1] == '"':
            label = label[1:-1]
        return label, end + len(close)
    return None


def _scan_flow_line(line: str) -> tuple[list[tuple[str, str | None]], list[tuple[str, str, str | None]]] | None:
    """The boxes `(id, label or None)` and connections a flowchart line names, or None."""
    boxes: list[tuple[str, str | None]] = []
    edges: list[tuple[str, str, str | None]] = []
    last: str | None = None
    i, n = 0, len(line)
    pending_label: str | None = None
    expecting = True
    while i < n:
        if line[i] in " \t;":
            i += 1
            continue
        op = next((o for o in _EDGE_OPS if line.startswith(o, i)), None)
        if op:
            if last is None or expecting:
                return None
            i += len(op)
            while i < n and line[i] == " ":
                i += 1
            pending_label = None
            if i < n and line[i] == "|":
                end = line.find("|", i + 1)
                if end < 0:
                    return None
                pending_label = line[i + 1:end].strip().strip('"')
                i = end + 1
            expecting = True
            continue
        if not expecting:
            return None
        m = _NAME_RE.match(line, i)
        if not m:
            return None
        nid = m.group(0)
        i = m.end()
        label = None
        shape = _read_shape(line, i)
        if shape:
            label, i = shape
        boxes.append((nid, label))
        if last is not None:
            edges.append((last, nid, pending_label))
        last, expecting, pending_label = nid, False, None
    if expecting and last is not None:
        return None
    return (boxes, edges) if boxes else None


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
    elif label is not None and box.label == box.id:
        box.label = label


def read_diagram(inner: str) -> DiagramText:
    """Read one Mermaid block: boxes, connections, groups, flows, base and the problems in
    its `%%` lines. Never raises; a line it cannot read is left out."""
    lines = (inner or "").split("\n")
    head, word = _header(lines)
    d = DiagramText(type=word)
    family = "flowchart" if word.lower() in ("flowchart", "graph") else word
    stack: list[str] = []
    comments: list[tuple[int, str]] = []
    for idx, raw in enumerate(lines):
        text = raw.strip()
        lineno = idx + 1
        if text.startswith("%%"):
            if not text.startswith("%%{"):
                comments.append((lineno, text[2:].strip()))
            continue
        if idx <= head or not text:
            continue
        if family == "flowchart":
            d.names_known = True
            if text == "end":
                if stack:
                    stack.pop()
                continue
            if text.startswith("subgraph"):
                m = _SUBGRAPH.match(text)
                if not m:
                    continue
                gid = m.group(1) or m.group(3)
                label = m.group(2) or m.group(3) or gid
                parent = stack[-1] if stack else None
                if gid not in d.groups:
                    d.groups[gid] = Group(id=gid, label=label, line=lineno, parent=parent)
                    if parent is not None:
                        d.groups[parent].members.append(gid)
                stack.append(gid)
                continue
            if _OPAQUE.match(text):
                continue
            scan = _scan_flow_line(text)
            if scan is None:
                continue
            boxes, edges = scan
            for nid, label in boxes:
                _add_box(d, nid, label, lineno, stack[-1] if stack else None)
            for src, dst, label in edges:
                d.connections.append(Connection(source=src, target=dst, line=lineno, label=label))
        elif family in ("stateDiagram", "stateDiagram-v2"):
            d.names_known = True
            m = _STATE_EDGE.match(text)
            if m:
                ends = [x for x in (m.group(1), m.group(2)) if x != "[*]"]
                for nid in ends:
                    _add_box(d, nid, None, lineno, None)
                if len(ends) == 2:
                    d.connections.append(Connection(source=ends[0], target=ends[1], line=lineno))
                continue
            m = _STATE_ALIAS.match(text) or _STATE_BLOCK.match(text)
            if m:
                _add_box(d, m.group(1), None, lineno, None)
        elif family == "erDiagram":
            d.names_known = True
            m = _ER_REL.match(text)
            if m:
                _add_box(d, m.group(1), None, lineno, None)
                _add_box(d, m.group(2), None, lineno, None)
                d.connections.append(Connection(source=m.group(1), target=m.group(2), line=lineno))
                continue
            m = _ER_ENTITY.match(text)
            if m:
                _add_box(d, m.group(1), None, lineno, None)
    _read_comments(d, comments)
    d.problems.sort(key=lambda p: p["line"])
    return d


def _read_comments(d: DiagramText, comments: list[tuple[int, str]]) -> None:
    flow: Flow | None = None
    declared: list[tuple[Group, list[str]]] = []
    for lineno, text in comments:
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
        m = _GROUP_LINE.match(text)
        if m:
            gid = m.group(1)
            members = [x.strip() for x in m.group(3).split(",") if x.strip()]
            bad = [x for x in members if not _NAME_RE.fullmatch(x)]
            if bad or not members:
                d.problem(lineno, f'could not read the members of group "{gid}"')
                continue
            if gid in d.groups or gid in d.boxes:
                d.problem(lineno, f'"{gid}" is already a name in this diagram')
                continue
            group = Group(id=gid, label=m.group(2) or gid, line=lineno)
            d.groups[gid] = group
            declared.append((group, members))
            continue
        d.problem(lineno, f"could not read the line: %% {text}")
    for group, members in declared:
        for member in members:
            if d.names_known and member not in d.boxes and member not in d.groups:
                d.problem(group.line, f'group "{group.id}" names "{member}", which does not exist')
                continue
            group.members.append(member)
            if member in d.groups and d.groups[member].parent is None and member != group.id:
                d.groups[member].parent = group.id
            elif member in d.boxes and d.boxes[member].group is None:
                d.boxes[member].group = group.id
    for group, _members in declared:
        if _contains_itself(d, group.id):
            d.problem(group.line, f'group "{group.id}" contains itself')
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
                for p in read_diagram(fence.inner).problems:
                    out.append({"block": position, "lang": fence.lang, "reason": p["reason"],
                                "line": fence.start + 1 + p["line"]})
        if reason:
            out.append({"block": position, "lang": fence.lang, "reason": reason})
    return out
