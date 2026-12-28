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
    that name it. Labels, edge text and step text are left as written."""
    from app.services.diagrams import _NAME_RE, read_diagram

    if not _NAME_RE.fullmatch(new or ""):
        raise DiagramError(f'"{new}" is not a box name')
    known = read_diagram(source)
    if old not in known.boxes and old not in known.groups:
        raise DiagramError(f'"{old}" is not a box in this diagram')
    if new != old and (new in known.boxes or new in known.groups):
        raise DiagramError(f'"{new}" is already a name in this diagram')
    return "\n".join(_rename_line(line, old, new) for line in source.split("\n"))


_STEP_NAMES = re.compile(r"^(\s*%%\s*\d+\.\s*(?:\(\w+\)\s*)?)([^:]*)(:.*)$")
_GROUP_NAMES = re.compile(r'^(\s*%%\s*group\s+)([^\s":]+)(\s*(?:"[^"]*")?\s*:)(.*)$')


def _swap_names(text: str, old: str, new: str) -> str:
    return re.sub(rf"(?<![\w-]){re.escape(old)}(?![\w-]*\w)", new, text)


def _rename_line(line: str, old: str, new: str) -> str:
    stripped = line.strip()
    if stripped.startswith("%%"):
        m = _STEP_NAMES.match(line)
        if m:
            return m.group(1) + _swap_names(m.group(2), old, new) + m.group(3)
        m = _GROUP_NAMES.match(line)
        if m:
            gid = new if m.group(2) == old else m.group(2)
            return m.group(1) + gid + m.group(3) + _swap_names(m.group(4), old, new)
        return line
    from app.services.diagrams import _NAME_RE, _read_shape

    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == '"':
            end = line.find('"', i + 1)
            end = n if end < 0 else end + 1
            out.append(line[i:end])
            i = end
            continue
        if ch == "|":
            end = line.find("|", i + 1)
            end = n if end < 0 else end + 1
            out.append(line[i:end])
            i = end
            continue
        m = _NAME_RE.match(line, i) if (i == 0 or not (line[i - 1].isalnum() or line[i - 1] in "_-")) else None
        if m:
            out.append(new if m.group(0) == old else m.group(0))
            i = m.end()
            shape = _read_shape(line, i)
            if shape:
                out.append(line[i:shape[1]])
                i = shape[1]
            continue
        out.append(ch)
        i += 1
    return "".join(out)
