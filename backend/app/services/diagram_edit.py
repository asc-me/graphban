"""Diagram edits the in-app assistant proposes (GRPH-2710).

A change to a ```mermaid or ```sketch block is planned here and applied only after a
person approves. Converting a sketch to a flowchart emits one Mermaid node per shape
and one edge per arrow. Mermaid has no text or freehand node, so those shapes become
rectangles and the way back cannot tell them apart. A missing block is a refusal, not
an empty diagram.
"""
from __future__ import annotations

import difflib
import json
import math
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.models import Item, Prd

_KINDS = frozenset({"rectangle", "ellipse", "diamond", "text", "freehand"})
_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FLOW = re.compile(r"^(?:flowchart|graph)\s+(?:TD|TB|LR|RL|BT)$", re.IGNORECASE)


class DiagramError(ValueError):
    """The block cannot be drawn. The message is the reason a person sees."""


@dataclass(frozen=True)
class Plan:
    before: str
    after: str
    before_lang: str
    after_lang: str
    diff: str
    new_body: str


@dataclass(frozen=True)
class _Fence:
    lang: str
    inner: str
    start: int
    end: int
    closed: bool


def load_body(db: Session, entity_type: str, entity_id: str) -> str | None:
    """The text a diagram lives in. None means the entity is not there; '' means it is,
    and it has no body. Those are different: an empty body can gain a diagram."""
    if entity_type == "prd":
        prd = db.get(Prd, entity_id)
        return None if prd is None else (prd.body or "")
    if entity_type == "item":
        item = db.get(Item, entity_id)
        return None if item is None else (item.description or "")
    return None


def plan(body: str, args: dict | None) -> Plan | str:
    """The proposal, or a reason it cannot be one. Never an empty success."""
    args = args or {}
    convert = str(args.get("convert") or "").strip()
    lang = str(args.get("lang") or "").strip().lower()
    source = args.get("source")
    if convert:
        if convert == "sketch_to_mermaid":
            return _convert(body, "sketch", "mermaid", sketch_to_mermaid)
        if convert == "mermaid_to_sketch":
            return _convert(body, "mermaid", "sketch", mermaid_to_sketch)
        return "convert must be sketch_to_mermaid or mermaid_to_sketch"
    if lang or source is not None:
        if lang not in ("mermaid", "sketch"):
            return "lang must be mermaid or sketch"
        if not isinstance(source, str) or not source.strip():
            return "the diagram source is empty"
        inner = _unwrap_fence(source, lang).strip("\n")
        if not inner.strip():
            return "the diagram source is empty"
        if lang == "sketch":
            try:
                _parse_sketch(inner)
            except DiagramError as e:
                return str(e)
        return _replace_or_append(body, lang, inner)
    return ("edit_diagram needs convert set to sketch_to_mermaid or mermaid_to_sketch, "
            "or lang and source")


def plan_for(db: Session, entity_type: str, entity_id: str, args: dict | None) -> Plan | str:
    text = load_body(db, entity_type, entity_id)
    if text is None:
        kind = "prd" if entity_type == "prd" else "item"
        return f"{kind} not found: {entity_id}"
    return plan(text, args)


def approved_refusal(db: Session, entity_type: str, entity_id: str) -> str | None:
    """Why a diagram on this entity must not change. None means it is not an approved PRD.

    The approved body is the frozen baseline. A chat proposal that a person then approves
    still must not write the diagram, and the reply names `request_rebaseline` — the
    action that re-opens the grill — rather than editing a draft copy of the baseline.
    """
    if entity_type != "prd":
        return None
    prd = db.get(Prd, entity_id)
    if prd is None or prd.status != "approved":
        return None
    return (
        f"{prd.key} is approved: this diagram is part of its frozen baseline, so the change "
        f"was refused and the body is unchanged. The PRD needs a rebaseline — call "
        f"request_rebaseline (reason_type learning|scope-change|correction)."
    )


def refusal(db: Session, entity_type: str, entity_id: str, args: dict | None) -> str | None:
    """Why this call must not be staged. None means it is a real proposal."""
    planned = plan_for(db, entity_type, entity_id, args)
    return planned if isinstance(planned, str) else None


def card_for(db: Session, entity_type: str, entity_id: str, args: dict | None) -> dict | str:
    """The approve card: the diagram before, the diagram after, and the text diff."""
    planned = plan_for(db, entity_type, entity_id, args)
    if isinstance(planned, str):
        return planned
    return {
        "before": planned.before,
        "after": planned.after,
        "before_lang": planned.before_lang,
        "after_lang": planned.after_lang,
        "diff": planned.diff,
    }


def sketch_to_mermaid(source: str) -> str:
    """One flowchart node per shape and one edge per arrow."""
    scene = _parse_sketch(source)
    used: set[str] = set()
    ids: dict[str, str] = {}
    lines = ["flowchart TD"]
    for shape in scene["shapes"]:
        nid = _node_id(shape["id"], used)
        ids[shape["id"]] = nid
        lines.append("  " + _node_line(nid, shape["kind"], shape["label"]))
    for arrow in scene["arrows"]:
        left, right = ids[arrow["from"]], ids[arrow["to"]]
        label = arrow.get("label")
        if label:
            lines.append(f'  {left} -->|"{_esc(label)}"| {right}')
        else:
            lines.append(f"  {left} --> {right}")
    return "\n".join(lines)


def mermaid_to_sketch(source: str) -> str:
    """One shape per flowchart node and one arrow per edge. Positions are a reading
    order, not a layout: Mermaid places its own nodes."""
    raw = (source or "").strip("\n")
    if not raw.strip():
        raise DiagramError("did not render: the Mermaid diagram is empty")
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not _FLOW.match(lines[0]):
        raise DiagramError("did not render: the Mermaid diagram is not a flowchart")
    nodes: list[tuple[str, str, str]] = []
    edges: list[tuple[str, str | None, str]] = []
    for line in lines[1:]:
        if "-->" in line:
            edge = _parse_edge(line)
            if edge is None:
                raise DiagramError(f"did not render: could not read Mermaid line: {line}")
            edges.append(edge)
        else:
            node = _parse_node(line)
            if node is None:
                raise DiagramError(f"did not render: could not read Mermaid line: {line}")
            nodes.append(node)
    if not nodes:
        raise DiagramError("did not render: the Mermaid diagram has no nodes")
    known = {nid for nid, _kind, _label in nodes}
    for src, _label, dst in edges:
        if src not in known:
            raise DiagramError(f'did not render: arrow from "{src}" is not a node')
        if dst not in known:
            raise DiagramError(f'did not render: arrow to "{dst}" is not a node')
    shapes = []
    for i, (nid, kind, label) in enumerate(nodes):
        col, row = i % 3, i // 3
        shapes.append({
            "id": nid, "kind": kind,
            "x": 16 + col * 160, "y": 16 + row * 100, "w": 120, "h": 48,
            "label": _unesc(label), "style": "",
        })
    arrows = []
    for src, label, dst in edges:
        arrow: dict = {"from": src, "to": dst}
        if label is not None:
            arrow["label"] = _unesc(label)
        arrows.append(arrow)
    return json.dumps({"shapes": shapes, "arrows": arrows}, indent=2)


# ---- body surgery ----
def _convert(body: str, from_lang: str, to_lang: str, fn) -> Plan | str:
    noun = "sketch" if from_lang == "sketch" else "Mermaid"
    fences = [f for f in _fences(body) if f.lang == from_lang]
    closed = [f for f in fences if f.closed]
    if not closed:
        if fences:
            return f"a {noun} block is not closed"
        return f"no {noun} block to convert"
    fence = closed[0]
    try:
        after = fn(fence.inner)
    except DiagramError as e:
        return str(e)
    return _planned(body, fence.inner, from_lang, after, to_lang, _splice(body, fence, to_lang, after))


def _replace_or_append(body: str, lang: str, inner: str) -> Plan | str:
    closed = [f for f in _fences(body) if f.lang == lang and f.closed]
    if not closed:
        return _planned(body, "", "", inner, lang, _append(body, lang, inner))
    fence = closed[0]
    if fence.inner.strip("\n") == inner:
        return "the diagram is unchanged"
    return _planned(body, fence.inner, lang, inner, lang, _splice(body, fence, lang, inner))


def _planned(body: str, before: str, before_lang: str, after: str, after_lang: str,
             new_body: str) -> Plan | str:
    if new_body == body:
        return "the diagram is unchanged"
    diff = "".join(difflib.unified_diff(
        body.splitlines(keepends=True), new_body.splitlines(keepends=True),
        fromfile="before", tofile="after",
    ))
    if not diff:
        return "the diagram is unchanged"
    return Plan(before=before, after=after, before_lang=before_lang, after_lang=after_lang,
                diff=diff, new_body=new_body)


def _fences(body: str) -> list[_Fence]:
    lines = body.split("\n")
    out: list[_Fence] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("```"):
            i += 1
            continue
        lang = _fence_lang(lines[i])
        start = i
        i += 1
        buf: list[str] = []
        while i < len(lines) and not lines[i].startswith("```"):
            buf.append(lines[i])
            i += 1
        closed = i < len(lines)
        end = i + 1 if closed else i
        if closed:
            i += 1
        out.append(_Fence(lang=lang, inner="\n".join(buf), start=start, end=end, closed=closed))
    return out


def _fence_lang(opener: str) -> str:
    rest = opener[3:].strip()
    return rest.split()[0].lower() if rest else ""


def _splice(body: str, fence: _Fence, lang: str, inner: str) -> str:
    lines = body.split("\n")
    block = [f"```{lang}", *inner.split("\n"), "```"]
    return "\n".join(lines[:fence.start] + block + lines[fence.end:])


def _append(body: str, lang: str, inner: str) -> str:
    block = f"```{lang}\n{inner}\n```\n"
    if not body.strip():
        return block
    if body.endswith("\n"):
        return body + "\n" + block
    return body + "\n\n" + block


def _unwrap_fence(source: str, lang: str) -> str:
    lines = source.strip("\n").split("\n")
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].startswith("```"):
        open_lang = _fence_lang(lines[0])
        if open_lang in ("", lang):
            return "\n".join(lines[1:-1])
    return source.strip("\n")


# ---- sketch scene (the same rules the renderer uses) ----
def _fail(detail: str) -> DiagramError:
    return DiagramError(f"did not render: {detail}")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_sketch(source: str) -> dict:
    if source.strip() == "":
        raise _fail("the sketch is empty")
    try:
        value = json.loads(source)
    except json.JSONDecodeError:
        raise _fail("the sketch is not valid JSON") from None
    if not isinstance(value, dict):
        raise _fail("the sketch is not a scene object")
    if "shapes" not in value or not isinstance(value["shapes"], list):
        raise _fail("missing shapes")
    if "arrows" not in value or not isinstance(value["arrows"], list):
        raise _fail("missing arrows")
    shapes: list[dict] = []
    ids: set[str] = set()
    for raw in value["shapes"]:
        if not isinstance(raw, dict):
            raise _fail("a shape is not an object")
        sid = raw.get("id")
        if not isinstance(sid, str) or sid == "":
            raise _fail("a shape is missing id")
        kind = raw.get("kind")
        if kind not in _KINDS:
            raise _fail(f'shape "{sid}" has unknown kind "{kind}"')
        if not all(_finite(raw.get(k)) for k in ("x", "y", "w", "h")):
            raise _fail(f'shape "{sid}" has a non-numeric x, y, w or h')
        if not isinstance(raw.get("label"), str):
            raise _fail(f'shape "{sid}" is missing label')
        if "style" not in raw:
            raise _fail(f'shape "{sid}" is missing style')
        if sid in ids:
            raise _fail(f'duplicate shape id "{sid}"')
        ids.add(sid)
        shapes.append({"id": sid, "kind": kind, "label": raw["label"]})
    arrows: list[dict] = []
    for raw in value["arrows"]:
        if not isinstance(raw, dict):
            raise _fail("an arrow is not an object")
        for end in ("from", "to"):
            if not isinstance(raw.get(end), str) or raw[end] not in ids:
                shown = f'"{raw.get(end)}"' if isinstance(raw.get(end), str) else str(raw.get(end))
                raise _fail(f"arrow {end} {shown} is not a shape id")
        if "label" in raw and raw["label"] is not None:
            if not isinstance(raw["label"], str):
                raise _fail("an arrow label is not text")
            arrows.append({"from": raw["from"], "to": raw["to"], "label": raw["label"]})
        else:
            arrows.append({"from": raw["from"], "to": raw["to"]})
    return {"shapes": shapes, "arrows": arrows}


def _node_id(raw: str, used: set[str]) -> str:
    if _ID.fullmatch(raw) and raw not in used:
        used.add(raw)
        return raw
    n = 1
    while f"n{n}" in used:
        n += 1
    nid = f"n{n}"
    used.add(nid)
    return nid


def _node_line(nid: str, kind: str, label: str) -> str:
    text = _esc(label)
    if kind == "ellipse":
        return f'{nid}(("{text}"))'
    if kind == "diamond":
        return f'{nid}{{"{text}"}}'
    return f'{nid}["{text}"]'


def _esc(label: str) -> str:
    return label.replace('"', "#quot;").replace("\n", " ").replace("\r", "")


def _unesc(label: str) -> str:
    return label.replace("#quot;", '"')


def _parse_node(line: str) -> tuple[str, str, str] | None:
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*(\(.*|\[.*|\{.*)$", line.strip())
    if not m:
        return None
    nid, rest = m.group(1), m.group(2).strip()
    if rest.startswith('(("') and rest.endswith('"))'):
        return nid, "ellipse", rest[3:-3]
    if rest.startswith("((") and rest.endswith("))"):
        return nid, "ellipse", rest[2:-2]
    if rest.startswith('{"') and rest.endswith('"}'):
        return nid, "diamond", rest[2:-2]
    if rest.startswith("{") and rest.endswith("}"):
        return nid, "diamond", rest[1:-1]
    if rest.startswith('["') and rest.endswith('"]'):
        return nid, "rectangle", rest[2:-2]
    if rest.startswith("[") and rest.endswith("]"):
        return nid, "rectangle", rest[1:-1]
    return None


def _parse_edge(line: str) -> tuple[str, str | None, str] | None:
    left, right = line.split("-->", 1)
    left, right = left.strip(), right.strip()
    if not _ID.fullmatch(left):
        return None
    label = None
    if right.startswith("|"):
        body = right[1:]
        if body.startswith('"'):
            end = body.find('"', 1)
            if end < 0 or not body[end + 1:].startswith("|"):
                return None
            label = body[1:end]
            right = body[end + 2:].strip()
        else:
            end = body.find("|")
            if end < 0:
                return None
            label = body[:end]
            right = body[end + 1:].strip()
    if not _ID.fullmatch(right):
        return None
    return left, label, right


# ---- line-stable edits of Mermaid text (GRPH-3237, PRD-157 "Diagram text") ----
def rename_box(source: str, old: str, new: str) -> str:
    """Rename one box (or group) id. Only the lines naming it change: its definition, its
    connections, its `subgraph`/`class`/`style` lines and the `%%` flow steps and groups
    that name it. Labels, edge text, class names and step text are left as written.

    The places are the ones `read_diagram` read the name at, so nothing else is touched.
    A diagram with a line it could not read is refused: the name may be on that line."""
    from app.services.diagrams import _NAME_RE, read_diagram

    if not _NAME_RE.fullmatch(new or ""):
        raise DiagramError(f'"{new}" is not a box name')
    known = read_diagram(source)
    if known.unread:
        raise DiagramError(f"line {known.unread[0]} of the diagram cannot be read, so a box cannot be renamed")
    if old not in known.boxes and old not in known.groups:
        raise DiagramError(f'"{old}" is not a box in this diagram')
    if new != old and (new in known.boxes or new in known.groups):
        raise DiagramError(f'"{new}" is already a name in this diagram')
    lines = source.split("\n")
    for lineno, spans in known.names.items():
        line = lines[lineno - 1]
        for start, end in sorted(spans, reverse=True):
            if line[start:end] == old:
                line = line[:start] + new + line[end:]
        lines[lineno - 1] = line
    return "\n".join(lines)


# ---- editing on the canvas (GRPH-3250, PRD-157 "Editing on the canvas") ----
# A person adds, renames, connects, removes, groups and moves boxes on an idea or a
# draft. Each edit rewrites only the lines it means to change and copies every other
# line through, so the text stays line-stable and reads back to the picture it drew.
# A locked surface (a locked version, the Stack map) refuses the write outright.
def _canvas_read(source: str):
    from app.services.diagrams import read_diagram

    known = read_diagram(source)
    if known.type.lower() not in ("flowchart", "graph"):
        raise DiagramError("the canvas edits flowcharts; edit this diagram as text instead")
    if known.unread:
        raise DiagramError(
            f"line {known.unread[0]} of the diagram cannot be read, so it cannot be edited on the canvas")
    return known


def _canvas_indent(lines: list[str]) -> str:
    for line in lines:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("%%"):
            return line[: len(line) - len(stripped)]
    return "  "


def _fresh_canvas_name(used: set[str], prefix: str) -> str:
    n = 1
    while f"{prefix}{n}" in used:
        n += 1
    return f"{prefix}{n}"


def _canvas_label(label: str) -> str:
    return (label or "New").replace('"', "#quot;").replace("\n", " ").replace("\r", "")


def _canvas_written_label(label: str) -> str:
    """Quote a label that holds a shape character or a quote, so the line still reads."""
    encoded = _canvas_label(label)
    raw = label or ""
    if any(ch in raw for ch in '[](){}"') or "#quot;" in encoded:
        return f'"{encoded}"'
    return encoded


def _subgraph_open_line(lines: list[str], gid: str) -> int | None:
    pat = re.compile(rf'^subgraph\s+(?:{re.escape(gid)}\b|"{re.escape(gid)}")')
    for i, line in enumerate(lines):
        if pat.match(line.strip()):
            return i
    return None


def _subgraph_end_line(lines: list[str], open_idx: int) -> int | None:
    depth = 0
    for i in range(open_idx, len(lines)):
        text = lines[i].strip()
        if re.match(r"^subgraph\b", text):
            depth += 1
        elif text == "end":
            depth -= 1
            if depth == 0:
                return i
    return None


def _own_definition(text: str, box: str) -> bool:
    """True when `text` is only this box: a bare id, or the id plus its own shape."""
    from app.services.diagrams import _NAME_RE, _read_shape

    if not text.startswith(box):
        return False
    if len(text) > len(box) and (text[len(box)].isalnum() or text[len(box)] in "_-"):
        return False
    i = len(box)
    while i < len(text) and text[i] in " \t":
        i += 1
    if i >= len(text):
        return True
    shape = _read_shape(text, i)
    if shape is None:
        return False
    i = shape[1]
    while i < len(text) and text[i] in " \t":
        i += 1
    if text.startswith(":::", i):
        cls = _NAME_RE.match(text, i + 3)
        if cls is None:
            return False
        i = cls.end()
        while i < len(text) and text[i] in " \t":
            i += 1
    return i >= len(text)


def _definition_line(lines: list[str], box: str) -> int | None:
    """The line that defines the box on its own: `box[...]` or a bare `box`, not a
    connection that also names other boxes."""
    for i, line in enumerate(lines):
        text = line.strip()
        if text.startswith("%%"):
            continue
        if _own_definition(text, box):
            return i
    return None


def _strip_from_member_list(line: str, box: str) -> str | None:
    """Remove `box` from a `%% group`/`%% lane` member list or a `class` node list. None
    drops the line when nothing is left. Any other line is returned unchanged."""
    indent = line[: len(line) - len(line.lstrip())]
    text = line.strip()
    m = re.match(r"^class\s+(.+?)\s+(\S+)\s*$", text)
    if m:
        kept = [p.strip() for p in m.group(1).split(",") if p.strip() and p.strip() != box]
        if not kept:
            return None
        return f"{indent}class {','.join(kept)} {m.group(2)}"
    m = re.match(r'^(%%\s*(?:group|lane)\s+\S+(?:\s+"[^"]*")?\s*:\s*)(.*)$', text)
    if m:
        kept = [p.strip() for p in m.group(2).split(",") if p.strip() and p.strip() != box]
        if not kept:
            return None
        return indent + m.group(1) + ", ".join(kept)
    return line


def add_box(source: str, label: str = "New", group: str | None = None) -> str:
    """Append one new box, inside `group` when given. Every other line stays as written."""
    known = _canvas_read(source)
    used = set(known.boxes) | set(known.groups)
    nid = _fresh_canvas_name(used, "N")
    lines = source.split("\n")
    indent = _canvas_indent(lines)
    node = f'{nid}["{_canvas_label(label)}"]'
    if group is None:
        lines.append(f"{indent}{node}")
        return "\n".join(lines)
    if group not in known.groups:
        raise DiagramError(f'"{group}" is not a group in this diagram')
    open_idx = _subgraph_open_line(lines, group)
    if open_idx is not None:
        end_idx = _subgraph_end_line(lines, open_idx)
        if end_idx is None:
            raise DiagramError(f'group "{group}" is not closed with end')
        lines.insert(end_idx, f"{indent}  {node}")
    else:
        lines.append(f"{indent}{node}")
        pat = re.compile(r'^(\s*%%\s*(?:group|lane)\s+' + re.escape(group) + r'(?:\s+"[^"]*")?\s*:\s*)(.*)$')
        for i, line in enumerate(lines):
            m = pat.match(line)
            if m:
                lines[i] = m.group(1) + m.group(2).rstrip() + f", {nid}"
                break
    return "\n".join(lines)


_CANVAS_SHAPES = (("[", "]"), ("(", ")"), ("{", "}"), ("[[", "]]"), ("[(", ")]"),
                  ("([", "])"), ("((", "))"), ("{{", "}}"), (">", "]"))


def relabel_box(source: str, box: str, label: str) -> str:
    """Change the label a box shows. Only the label inside its shape changes; the id,
    its connections and every other line stay as written. A box with no shape of its
    own gains one."""
    known = _canvas_read(source)
    if box not in known.boxes:
        raise DiagramError(f'"{box}" is not a box in this diagram')
    lines = source.split("\n")
    for lineno, spans in known.names.items():
        line = lines[lineno - 1]
        for start, end in spans:
            if line[start:end] != box:
                continue
            j = end
            while j < len(line) and line[j] in " \t":
                j += 1
            from app.services.diagrams import _read_shape

            shape = _read_shape(line, j)
            if shape is None:
                continue
            written = _canvas_written_label(label)
            opener = next((open_ for open_, _close in sorted(_CANVAS_SHAPES, key=lambda s: -len(s[0]))
                           if line.startswith(open_, j)), "[")
            closer = next((close for open_, close in _CANVAS_SHAPES if open_ == opener), "]")
            lines[lineno - 1] = line[:j] + opener + written + closer + line[shape[1]:]
            return "\n".join(lines)
    lines.append(f'{_canvas_indent(lines)}{box}["{_canvas_label(label)}"]')
    return "\n".join(lines)


def connect_boxes(source: str, a: str, b: str) -> str:
    """Append one connection between two boxes (or groups) that are already there."""
    known = _canvas_read(source)
    for end in (a, b):
        if end not in known.boxes and end not in known.groups:
            raise DiagramError(f'"{end}" is not a box in this diagram')
    lines = source.split("\n")
    lines.append(f"{_canvas_indent(lines)}{a} --> {b}")
    return "\n".join(lines)


def _remove_box_from_line(line: str, box: str) -> str | None:
    """The line without the box and the connections that touch it, or None to drop it."""
    from app.services.diagrams import _NAME_RE, _flow_tokens, _read_shape

    toks = _flow_tokens(line)
    if not any(t[0] == "node" and t[3] == box for t in toks):
        return line
    had_shape = any(t[0] == "node" and t[4] is not None for t in toks)
    out: list[str] = []
    prev_kept = False
    pending_link: str | None = None
    pending_amp: str | None = None
    emitted_link = False
    for kind, start, end, a, _b in toks:
        if kind == "node":
            if a == box:
                pending_link = None
                pending_amp = None
                prev_kept = False
                continue
            if pending_link is not None and prev_kept:
                out.append(pending_link)
                emitted_link = True
            elif pending_amp is not None and prev_kept:
                out.append(pending_amp)
            # The token span is the id alone; keep the shape and class that follow it.
            j = end
            while j < len(line) and line[j] in " \t":
                j += 1
            shape = _read_shape(line, j)
            node_end = shape[1] if shape else end
            if line.startswith(":::", node_end):
                cls = _NAME_RE.match(line, node_end + 3)
                if cls:
                    node_end = cls.end()
            out.append(line[start:node_end])
            prev_kept = True
            pending_link = None
            pending_amp = None
        elif kind == "link":
            pending_link = line[start:end]
            pending_amp = None
        elif kind in ("&", ";"):
            pending_amp = kind
        else:
            out.append(line[start:end])
    if not out:
        return None
    if not had_shape and not emitted_link:
        return None
    indent = line[: len(line) - len(line.lstrip())]
    return indent + " ".join(out)


def remove_box(source: str, box: str) -> str:
    """Remove a box and the connections that touch it. Its `%%` flow steps are left as
    written, so a flow that used it is reported broken at that step, not shortened."""
    known = _canvas_read(source)
    if box not in known.boxes:
        raise DiagramError(f'"{box}" is not a box in this diagram')
    out: list[str] = []
    for line in source.split("\n"):
        text = line.strip()
        if text.startswith("%%"):
            if re.match(r"^%%\s*(?:group|lane)\b", text):
                stripped = _strip_from_member_list(line, box)
                if stripped is not None:
                    out.append(stripped)
            else:
                out.append(line)
            continue
        if re.match(rf"^(?:style|click)\s+{re.escape(box)}\b", text):
            continue
        if re.match(r"^class\s+", text):
            stripped = _strip_from_member_list(line, box)
            if stripped is not None:
                out.append(stripped)
            continue
        if not text or re.match(r"^(?:classDef|subgraph|end|direction|accTitle|accDescr|linkStyle)\b", text):
            out.append(line)
            continue
        kept = _remove_box_from_line(line, box)
        if kept is not None:
            out.append(kept)
    return "\n".join(out)


def _extract_definition(lines: list[str], box: str) -> str:
    idx = _definition_line(lines, box)
    if idx is not None:
        return lines.pop(idx).strip()
    return box


def _drop_member(lines: list[str], box: str) -> list[str]:
    out: list[str] = []
    for line in lines:
        if re.match(r"^\s*%%\s*(?:group|lane)\b", line.strip()):
            stripped = _strip_from_member_list(line, box)
            if stripped is not None:
                out.append(stripped)
        else:
            out.append(line)
    return out


def _box_definition_text(known, lines: list[str], box: str) -> str:
    idx = _definition_line(lines, box)
    if idx is not None:
        return lines[idx].strip()
    return f'{box}["{_canvas_label(known.boxes[box].label)}"]'


def _pull_box_out_of_subgraph(lines: list[str], box: str, group: str) -> tuple[list[str], list[tuple[str, str]]]:
    from app.services.diagrams import _scan_flow_line

    open_idx = _subgraph_open_line(lines, group)
    if open_idx is None:
        return lines, []
    end_idx = _subgraph_end_line(lines, open_idx)
    if end_idx is None:
        return lines, []
    edges: list[tuple[str, str]] = []
    next_lines = list(lines)
    for i in range(end_idx - 1, open_idx, -1):
        scan = _scan_flow_line(next_lines[i].strip())
        if scan is None:
            continue
        boxes, found, _spans = scan
        if not any(nid == box for nid, _label in boxes):
            continue
        for src, dst, _label in found:
            if src == box or dst == box:
                edges.append((src, dst))
        kept = _remove_box_from_line(next_lines[i], box)
        if kept is not None and kept.strip():
            next_lines[i] = kept
        else:
            others = [nid for nid, _label in boxes if nid != box]
            if not others:
                next_lines.pop(i)
            else:
                indent = next_lines[i][: len(next_lines[i]) - len(next_lines[i].lstrip())]
                next_lines[i] = indent + " ".join(others)
    return next_lines, edges


def _extract_subgraph_block(lines: list[str], gid: str) -> list[str] | None:
    open_idx = _subgraph_open_line(lines, gid)
    if open_idx is None:
        return None
    end_idx = _subgraph_end_line(lines, open_idx)
    if end_idx is None:
        return None
    block = lines[open_idx:end_idx + 1]
    del lines[open_idx:end_idx + 1]
    return block


def _move_into_group(lines: list[str], node_text: str, gid: str, indent: str, box: str) -> None:
    open_idx = _subgraph_open_line(lines, gid)
    if open_idx is not None:
        end_idx = _subgraph_end_line(lines, open_idx)
        if end_idx is None:
            raise DiagramError(f'group "{gid}" is not closed with end')
        lines.insert(end_idx, f"{indent}  {node_text}")
        return
    # A comment group or lane names members; the box itself stays in the text.
    lines.append(f"{indent}{node_text}")
    for i, line in enumerate(lines):
        if re.match(rf"^\s*%%\s*(?:group|lane)\s+{re.escape(gid)}\b", line):
            lines[i] = line.rstrip() + f", {box}"
            return
    raise DiagramError(f'"{gid}" is not a group in this diagram')


def add_group(source: str, label: str | None = None, members: list[str] | None = None) -> str:
    """Add a group, taking the named boxes (or groups) into it. Other lines stay put."""
    known = _canvas_read(source)
    used = set(known.boxes) | set(known.groups)
    gid = _fresh_canvas_name(used, "G")
    members = members or []
    for member in members:
        if member not in known.boxes and member not in known.groups:
            raise DiagramError(f'"{member}" is not a box in this diagram')
        if member == gid:
            raise DiagramError("a group cannot contain itself")
    lines = source.split("\n")
    indent = _canvas_indent(lines)
    taken = [_extract_definition(lines, member) for member in members]
    lines.append(f'{indent}subgraph {gid}["{_canvas_label(label or gid)}"]')
    for node_text in taken:
        lines.append(f"{indent}  {node_text}")
    lines.append(f"{indent}end")
    return "\n".join(lines)


def move_to_group(source: str, box: str, group: str) -> str:
    """Move one box (or group) into another group, out of wherever it was."""
    known = _canvas_read(source)
    if box not in known.boxes and box not in known.groups:
        raise DiagramError(f'"{box}" is not a box in this diagram')
    if group not in known.groups:
        raise DiagramError(f'"{group}" is not a group in this diagram')
    if box == group:
        raise DiagramError("a group cannot move into itself")
    if box in known.groups:
        inner = known.groups[group].parent
        while inner is not None:
            if inner == box:
                raise DiagramError("a group cannot move into a group inside it")
            inner = known.groups[inner].parent if inner in known.groups else None
    lines = source.split("\n")
    indent = _canvas_indent(lines)
    if box in known.groups:
        if _subgraph_open_line(lines, group) is None:
            raise DiagramError(f'group "{box}" can only move into a subgraph')
        block = _extract_subgraph_block(lines, box)
        if block is None:
            raise DiagramError(f'group "{box}" has no subgraph block to move')
        lines = _drop_member(lines, box)
        open_idx = _subgraph_open_line(lines, group)
        end_idx = _subgraph_end_line(lines, open_idx) if open_idx is not None else None
        if open_idx is None or end_idx is None:
            raise DiagramError(f'group "{group}" is not closed with end')
        lines[end_idx:end_idx] = block
        return "\n".join(lines)
    node_text = _box_definition_text(known, lines, box)
    current = known.boxes[box].group
    edges: list[tuple[str, str]] = []
    if current is not None and _subgraph_open_line(lines, current) is not None:
        lines, edges = _pull_box_out_of_subgraph(lines, box, current)
    else:
        _extract_definition(lines, box)
    lines = _drop_member(lines, box)
    _move_into_group(lines, node_text, group, indent, box)
    present = {(c.source, c.target) for c in _canvas_read("\n".join(lines)).connections}
    for src, dst in edges:
        if (src, dst) in present:
            continue
        lines.append(f"{indent}{src} --> {dst}")
        present.add((src, dst))
    return "\n".join(lines)


_CANVAS_OPS = {
    "add_box": lambda src, a: add_box(src, a.get("label", "New"), a.get("group")),
    "relabel_box": lambda src, a: relabel_box(src, a["id"], a["label"]),
    "rename_box": lambda src, a: rename_box(src, a["old"], a["new"]),
    "connect": lambda src, a: connect_boxes(src, a["from"], a["to"]),
    "remove_box": lambda src, a: remove_box(src, a["id"]),
    "add_group": lambda src, a: add_group(src, a.get("label"), a.get("members")),
    "move_to_group": lambda src, a: move_to_group(src, a["id"], a["group"]),
}


def canvas_edit(source: str, op: str, args: dict | None = None, *, locked: str | None = None) -> str:
    """One edit on the canvas. `locked` names the surface that refuses writes — a locked
    version or the Stack map — and when it is set the edit is refused and nothing changes."""
    if locked:
        raise DiagramError(f"{locked} shows no editing controls, so the write was refused")
    fn = _CANVAS_OPS.get(op)
    if fn is None:
        raise DiagramError(f'unknown canvas edit "{op}"')
    return fn(source, args or {})
