"""Diagram edits the in-app assistant proposes (GRPH-2710).

A change to a ```mermaid or ```sketch block is planned here and applied only after a
person approves. Converting a sketch to a flowchart emits one Mermaid node per shape
and one edge per arrow. Mermaid has no text or freehand node, so those shapes become
rectangles and the way back cannot tell them apart. A missing block is a refusal, not
an empty diagram.
"""
# area: core
from __future__ import annotations

import difflib
import json
import math
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app import errors
from app.models import Document, Item, Prd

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


def draft_head(db: Session, doc_id: str) -> Document | None:
    """The newest draft of the spec line this draft row belongs to (same PRD, same slug).
    Each approved edit saves a new version row, so a chat opened on an older row still
    edits the draft on screen's line, never a stale copy."""
    from sqlalchemy import select

    doc = db.get(Document, doc_id)
    if doc is None or doc.status != "draft" or not doc.prd_id:
        return doc
    newest = db.scalars(select(Document).where(
        Document.project_id == doc.project_id, Document.kind == doc.kind,
        Document.slug == doc.slug, Document.prd_id == doc.prd_id,
        Document.status == "draft").order_by(Document.version.desc())).first()
    return newest or doc


def load_body(db: Session, entity_type: str, entity_id: str) -> str | None:
    """The text a diagram lives in. None means the entity is not there; '' means it is,
    and it has no body. Those are different: an empty body can gain a diagram."""
    if entity_type == "prd":
        prd = db.get(Prd, entity_id)
        return None if prd is None else (prd.body or "")
    if entity_type == "item":
        item = db.get(Item, entity_id)
        return None if item is None else (item.description or "")
    if entity_type == "document":
        from app.services import documents as docs_svc

        doc = draft_head(db, entity_id)
        return None if doc is None else docs_svc.body_text(doc)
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
        kind = {"prd": "prd", "document": "spec draft"}.get(entity_type, "item")
        return f"{kind} not found: {entity_id}"
    return plan(text, args)


def replaced_span(body: str, args: dict | None) -> tuple[int, int] | None:
    """The characters of `body` a lang/source call would replace: the first closed block
    of that lang. None when the call converts (a rewrite the server does from the block
    itself) or adds a block where there is none."""
    args = args or {}
    if str(args.get("convert") or "").strip():
        return None
    lang = str(args.get("lang") or "").strip().lower()
    closed = [f for f in _fences(body) if f.lang == lang and f.closed]
    if not closed:
        return None
    lines = body.split("\n")
    start = sum(len(ln) + 1 for ln in lines[:closed[0].start])
    end = min(len(body), sum(len(ln) + 1 for ln in lines[:closed[0].end]))
    return start, end


def approved_refusal(db: Session, entity_type: str, entity_id: str) -> str | None:
    """Why a diagram on this entity must not change. None means it is not an approved PRD.

    The approved body is the frozen baseline. A chat proposal that a person then approves
    still must not write the diagram, and the reply names `request_rebaseline` — the
    action that re-opens the grill — rather than editing a draft copy of the baseline.
    """
    if entity_type == "document":
        doc = draft_head(db, entity_id)
        if doc is None or doc.status == "draft":
            return None
        return (f"{entity_id} is not a draft ({doc.status}): its text is not edited here, "
                f"so the change was refused and the document is unchanged.")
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
    # `%% type:` (and other comments) are not nodes. A tagged flowchart still converts.
    lines = [ln.strip() for ln in raw.splitlines()
             if ln.strip() and not ln.strip().startswith("%%")]
    if not lines or not _FLOW.match(lines[0]):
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
    scene: dict = {"shapes": shapes, "arrows": arrows}
    # Keep the type on the sketch so converting back can restore a tag that fits.
    from app.services.diagrams import read_diagram
    tag = read_diagram(raw).type_tag
    if tag:
        scene["type"] = tag
    return json.dumps(scene, indent=2)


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
    after = _keep_type_tag(fence.inner, from_lang, after, to_lang)
    return _planned(body, fence.inner, from_lang, after, to_lang, _splice(body, fence, to_lang, after))


def _replace_or_append(body: str, lang: str, inner: str) -> Plan | str:
    closed = [f for f in _fences(body) if f.lang == lang and f.closed]
    if not closed:
        return _planned(body, "", "", inner, lang, _append(body, lang, inner))
    fence = closed[0]
    inner = _keep_type_tag(fence.inner, lang, inner, lang)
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


def _keep_type_tag(old_inner: str, old_lang: str, new_inner: str, new_lang: str) -> str:
    """Keep the replaced block's `%% type:` tag when the new source has none and the tag
    fits the new drawing. An untagged flowchart would otherwise become Freeform, and a
    spec draft could no longer become a spec (GRPH-3389)."""
    if new_lang != "mermaid":
        return new_inner
    from app.services.diagrams import IDEA_TYPE_TAGS, _classify_block, read_diagram

    old_tag = None
    if old_lang == "mermaid":
        old_tag = read_diagram(old_inner).type_tag
    elif old_lang == "sketch":
        try:
            held = json.loads(old_inner).get("type")
        except (json.JSONDecodeError, AttributeError, TypeError):
            held = None
        old_tag = held if isinstance(held, str) and held else None
    if not old_tag or read_diagram(new_inner).type_tag:
        return new_inner
    tagged = f"%% type: {old_tag}\n{new_inner}"
    _family, got, idea_only, reason = _classify_block("mermaid", tagged)
    if got != old_tag:
        return new_inner
    if not idea_only:
        return tagged
    # Mind map and freeform are always ideas; keep the tag when it still fits.
    if old_tag in IDEA_TYPE_TAGS and "does not fit" not in reason and "no type tag" not in reason:
        return tagged
    return new_inner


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
    """The indent a new line takes: that of the first indented line of the diagram."""
    for line in lines:
        stripped = line.lstrip()
        if stripped and stripped != line and not stripped.startswith("%%"):
            return line[: len(line) - len(stripped)]
    return "    "


def _fresh_canvas_name(used: set[str], prefix: str) -> str:
    n = 1
    while f"{prefix}{n}" in used:
        n += 1
    return f"{prefix}{n}"


def _canvas_label(label: str) -> str:
    return (label or "New").replace('"', "#quot;").replace("\n", " ").replace("\r", "")


# A label of letters, digits, spaces and simple punctuation reads the same unquoted. Any
# other character can end the shape or the statement (`]`, `|`, `;`), so it is quoted.
_SIMPLE_LABEL = re.compile(r"[A-Za-z0-9 .,!?'_:-]*")
# Words Mermaid reads as its own when they stand unquoted in a label.
_MERMAID_WORD = re.compile(
    r"\b(?:end|graph|subgraph|flowchart|style|default|class|classDef|click|linkStyle|direction)\b", re.I)
_LINK_STYLE = re.compile(r"^(\s*linkStyle\s+)(\d+(?:\s*,\s*\d+)*)(.*)$")


def _canvas_written_label(label: str, was_quoted: bool = False) -> str:
    """The label as it is written: quoted when it was quoted, or when it holds more than
    plain text."""
    encoded = _canvas_label(label)
    if was_quoted or not _SIMPLE_LABEL.fullmatch(encoded) or _MERMAID_WORD.search(encoded):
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


def relabel_box(source: str, box: str, label: str) -> str:
    """Change the label a box shows. Every place that writes the label changes, so Mermaid
    and the canvas show the same text. The shape stays as written, and so do the quotes.
    The id, the connections and every other line stay as they are. A box with no shape of
    its own gains one. A label that is the one shown already writes nothing."""
    from app.services.diagrams import _shape_at

    known = _canvas_read(source)
    if box not in known.boxes:
        raise DiagramError(f'"{box}" is not a box in this diagram')
    if _unesc(_canvas_label(label)) == known.boxes[box].label:
        return source
    lines = source.split("\n")
    written = False
    for lineno, spans in known.names.items():
        line = lines[lineno - 1]
        if line.lstrip().startswith("%%"):
            continue
        for start, end in sorted(spans, reverse=True):
            if line[start:end] != box:
                continue
            shape = _shape_at(line, end)
            if shape is None:
                continue
            closes, opened, _closed = shape
            raw = line[end + opened:closes].strip()
            was_quoted = len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"'
            line = line[:end + opened] + _canvas_written_label(label, was_quoted) + line[closes:]
            written = True
        lines[lineno - 1] = line
    if not written:
        lines.append(f"{_canvas_indent(lines)}{box}[{_canvas_written_label(label)}]")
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


@dataclass
class _Block:
    """One `subgraph` … `end`: its group, its two lines, and the block around it (-1: none)."""
    gid: str | None
    open: int
    end: int
    parent: int


def _read_blocks(lines: list[str]) -> tuple[list[_Block], list[int], list[int]]:
    """The subgraph blocks of a flowchart, the block each line sits in directly (-1: none),
    and the lines that can hold a box or a connection."""
    from app.services.diagrams import _OPAQUE, _SUBGRAPH, _header

    head, _word = _header(lines)
    blocks: list[_Block] = []
    inner: list[int] = []
    flow: list[int] = []
    stack: list[int] = []
    for i, raw in enumerate(lines):
        text = raw.strip()
        inner.append(stack[-1] if stack else -1)
        if i <= head or not text or text.startswith("%%"):
            continue
        if text == "end":
            if stack:
                closed = stack.pop()
                blocks[closed].end = i
                inner[i] = blocks[closed].parent
            continue
        if re.match(r"subgraph\b", text):
            m = _SUBGRAPH.match(text)
            blocks.append(_Block(gid=(m.group(1) or m.group(3)) if m else None, open=i, end=-1, parent=inner[i]))
            stack.append(len(blocks) - 1)
            continue
        if _OPAQUE.match(text):
            continue
        flow.append(i)
    return blocks, inner, flow


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _line_nodes(line: str, with_class: bool = False) -> list[tuple[str, str]]:
    """Each box a flowchart line names, as `(id, the id with its shape as written)`."""
    from app.services.diagrams import _NAME_RE, _flow_tokens, _shape_at

    out: list[tuple[str, str]] = []
    for kind, start, end, name, _label in _flow_tokens(line):
        if kind != "node":
            continue
        shape = _shape_at(line, end)
        stop = shape[0] + shape[2] if shape else end
        if with_class and line.startswith(":::", stop):
            cls = _NAME_RE.match(line, stop + 3)
            if cls:
                stop = cls.end()
        out.append((name or "", line[start:stop]))
    return out


def _link_count(line: str) -> int:
    from app.services.diagrams import _scan_flow_line

    scan = _scan_flow_line(line)
    return len(scan[1]) if scan else 0


def _remove_box_from_line(line: str, box: str) -> list[tuple[str, str | None]]:
    """What is left of a line without the box and the connections that touch it, as the
    lines to write in its place: `(text, bare)`. `bare` names a box that is alone on its
    line with no shape of its own, kept only when nothing else names it.

    A line is groups of boxes joined by `&`, with a connection between one group and the
    next. The box leaves its group. A group left empty takes the connections on both its
    sides with it, and each side stays on a line of its own: two boxes with no connection
    between them are not a line Mermaid reads."""
    from app.services.diagrams import _flow_tokens

    toks = _flow_tokens(line)
    if not any(t[0] == "node" and t[3] == box for t in toks) or any(t[0] == "?" for t in toks):
        return [(line, None)]
    indent = _indent_of(line)
    texts = iter(_line_nodes(line, with_class=True))
    out: list[tuple[str, str | None]] = []
    groups: list[list[tuple[str, str]]] = [[]]
    links: list[str] = []

    def write(run: list[list[tuple[str, str]]], between: list[str]) -> None:
        if not run:
            return
        if len(run) == 1 and len(run[0]) == 1 and run[0][0][0] == run[0][0][1]:
            out.append((indent + run[0][0][1], run[0][0][0]))
            return
        parts = [" & ".join(text for _nid, text in run[0])]
        for link, group in zip(between, run[1:]):
            parts += [link, " & ".join(text for _nid, text in group)]
        out.append((indent + " ".join(parts), None))

    def statement() -> None:
        run: list[list[tuple[str, str]]] = []
        between: list[str] = []
        for k, group in enumerate(groups):
            kept = [(nid, text) for nid, text in group if nid != box]
            if not kept:
                write(run, between)
                run, between = [], []
                continue
            if run:
                between.append(links[k - 1])
            run.append(kept)
        write(run, between)

    for kind, start, end, _a, _b in toks:
        if kind == "node":
            groups[-1].append(next(texts))
        elif kind == "link":
            links.append(line[start:end])
            groups.append([])
        elif kind == ";":
            statement()
            groups, links = [[]], []
    statement()
    return out


def remove_box(source: str, box: str) -> str:
    """Remove a box and the connections that touch it. Every other box stays, with its
    label, shape and group, and every other connection stays as written. linkStyle numbers
    follow the connections that are left; a style for a removed connection goes with it. The
    `%%` flow steps are left as written, so a flow that used the box is reported broken
    at that step, not shortened."""
    from app.services.diagrams import _scan_flow_line

    known = _canvas_read(source)
    if box not in known.boxes:
        raise DiagramError(f'"{box}" is not a box in this diagram')
    lines = source.split("\n")
    _blocks, inner, flow_lines = _read_blocks(lines)
    flow = set(flow_lines)
    # The connections in the order Mermaid numbers them, and whether each one stays.
    stays: list[bool] = []
    kept: list[tuple[str, str | None, bool, int]] = []
    for i, line in enumerate(lines):
        text = line.strip()
        if i in flow:
            scan = _scan_flow_line(line)
            stays.extend(src != box and dst != box for src, dst, _label in (scan[1] if scan else []))
            kept.extend((left, bare, True, inner[i]) for left, bare in _remove_box_from_line(line, box))
            continue
        if re.match(r"^%%\s*(?:group|lane)\b", text) or re.match(r"^class\s+", text):
            stripped = _strip_from_member_list(line, box)
            if stripped is not None:
                kept.append((stripped, None, False, -1))
            continue
        if re.match(rf"^(?:style|click)\s+{re.escape(box)}(?![\w-])", text):
            continue
        kept.append((line, None, False, -1))

    # A box that only this line named stays as a line of its own; one named elsewhere does not.
    named = {nid for text, bare, is_flow, _b in kept if is_flow and bare is None for nid, _t in _line_nodes(text)}
    # A bare line inside a subgraph is what holds its box there: it stays when no other line
    # in that subgraph names the box, even one the diagram names elsewhere.
    in_block: dict[int, set[str]] = {}
    for text, bare, is_flow, block in kept:
        if is_flow and bare is None:
            in_block.setdefault(block, set()).update(nid for nid, _t in _line_nodes(text))
    numbers: list[int] = []
    left_links = 0
    for alive in stays:
        numbers.append(left_links if alive else -1)
        left_links += alive
    out: list[str] = []
    for text, bare, is_flow, block in kept:
        if bare is not None:
            if bare in named and (block < 0 or bare in in_block.get(block, ())):
                continue
            named.add(bare)
            in_block.setdefault(block, set()).add(bare)
        m = None if is_flow else _LINK_STYLE.match(text)
        if m is None:
            out.append(text)
            continue
        named_links = [int(n) for n in m.group(2).split(",")]
        left = [numbers[n] if n < len(numbers) else n for n in named_links]
        left = [n for n in left if n >= 0]
        if left:
            out.append(m.group(1) + ",".join(str(n) for n in left) + m.group(3))
    return "\n".join(out)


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
    lines.append(f'{indent}subgraph {gid}["{_canvas_label(label or gid)}"]')
    # A group that joins is named inside; a box is moved, so its connections stay whole.
    lines.extend(f"{indent}  {member}" for member in members if member in known.groups)
    lines.append(f"{indent}end")
    result = "\n".join(lines)
    for member in members:
        if member in known.boxes:
            result = move_to_group(result, member, gid)
    return result


def _drawn_shapes(source: str) -> dict[str, str]:
    """The shape Mermaid draws each box with: where a box is written with a shape more
    than once, the last one wins. Each is given as written, with its label."""
    lines = source.split("\n")
    drawn: dict[str, str] = {}
    for i in _read_blocks(lines)[2]:
        for nid, text in _line_nodes(lines[i]):
            if text != nid:
                drawn[nid] = text
    return drawn


def _block_indent(lines: list[str], block: _Block) -> str:
    """The indent a new line inside a block takes: that of its first line, or one step in."""
    for i in range(block.open + 1, block.end):
        if lines[i].strip():
            return _indent_of(lines[i])
    return _indent_of(lines[block.open]) + "  "


def _only_the_group_changed(before, after, box: str, group: str) -> bool:
    """True when the move changed the group of `box` and nothing else a reader sees."""
    if after.unread or set(after.boxes) != set(before.boxes):
        return False
    for nid, was in before.boxes.items():
        now = after.boxes[nid]
        if now.label != was.label or now.group != (group if nid == box else was.group):
            return False

    def links(d) -> list[tuple[str, str, str]]:
        return sorted((c.source, c.target, c.label or "") for c in d.connections)

    if links(before) != links(after):
        return False
    for gid, now in after.groups.items():
        was = before.groups.get(gid)
        if was is None or was.parent != now.parent or was.label != now.label:
            return False
    # The one group that may go is a comment group the box was the last member of.
    return all(gid in after.groups or was.members == [box] for gid, was in before.groups.items())


def _move_box_to_group(source: str, known, box: str, group: str) -> str:
    """Move one box into `group`. A line that names the box is never taken apart: its
    label, its arrow and the shapes on it stay as written. Where the line would hold the
    box in the group it leaves, the whole line moves out to just after that group, and
    each other box on it keeps its own definition there. linkStyle numbers follow their
    connections."""
    from app.services.diagrams import read_diagram

    if known.boxes[box].group == group:
        return source
    lines = source.split("\n")
    blocks, inner, flow = _read_blocks(lines)
    target = next((k for k, block in enumerate(blocks) if block.gid == group), -1)
    # A line directly in the target, or in a group around it, leaves the box in the target.
    allowed = {-1}
    at = target
    while at >= 0:
        allowed.add(at)
        at = blocks[at].parent
    target_end = blocks[target].end if target >= 0 else len(lines)
    nodes = {i: _line_nodes(lines[i]) for i in flow}
    links = {i: _link_count(lines[i]) for i in flow}
    mentions = [i for i in flow if any(nid == box for nid, _text in nodes[i])]
    own = next((i for i in mentions if _own_definition(lines[i].strip(), box)), None)

    # What the target subgraph gains: the box's own line, or its definition as written.
    moved = -1
    def_text: str | None = None
    if target >= 0:
        if own is not None:
            if inner[own] != target:
                moved, def_text = own, lines[own].strip()
        elif not any(inner[i] == target for i in mentions):
            written = [text for i in mentions for nid, text in nodes[i] if nid == box]
            def_text = next((text for text in written if text != box), box)

    # The target already names the box on another line: the definition goes in first, so the
    # shape written first — the label the reader reports — stays the one it was.
    insert_at = target_end
    if moved >= 0 and any(inner[i] == target for i in mentions if i != moved):
        insert_at = blocks[target].open + 1

    # The lines that would hold the box where it was: a group closed before the target's
    # definition is read takes the box first, as Mermaid does.
    hoisted = [i for i in mentions if i != moved and inner[i] not in allowed and i < target_end]
    gone = set(hoisted) | ({moved} if moved >= 0 else set())
    replaced: dict[int, list[str]] = {}
    after: dict[int, list[tuple[str, int | None]]] = {}
    stubbed: dict[int, set[str]] = {}
    for i in hoisted:
        block = inner[i]
        seen = stubbed.setdefault(block, set())
        stubs: list[str] = []
        for nid, _text in nodes[i]:
            if nid == box or nid in seen:
                continue
            if nid in known.boxes:
                home = known.boxes[nid].group
            else:
                home = known.groups[nid].parent if nid in known.groups else None
            if home != blocks[block].gid:
                continue
            if any(o != i and o not in gone and inner[o] == block and any(n == nid for n, _t in nodes[o])
                   for o in flow):
                continue
            seen.add(nid)
            stubs.append(_indent_of(lines[i]) + next((t for n, t in nodes[i] if n == nid and t != n), nid))
        replaced[i] = stubs
        outer = block
        while blocks[outer].parent not in allowed:
            outer = blocks[outer].parent
        after.setdefault(blocks[outer].end, []).append(
            (_indent_of(lines[blocks[outer].open]) + lines[i].strip(), i))

    out: list[tuple[str, int | None]] = []
    for i, line in enumerate(lines):
        if i == insert_at and def_text is not None:
            out.append((_block_indent(lines, blocks[target]) + def_text, None))
        if i in replaced:
            out.extend((stub, None) for stub in replaced[i])
        elif i != moved:
            out.append((line, i))
        out.extend(after.get(i, []))

    # `%% group` and `%% lane` lines: the box leaves every list but the target's.
    listing = re.compile(r'^(\s*%%\s*(?:group|lane)\s+(\S+?)(?:\s+"[^"]*")?\s*:\s*)(.*)$')
    kept: list[tuple[str, int | None]] = []
    found = False
    for text, src in out:
        m = listing.match(text)
        if m and m.group(2) == group and target < 0 and not found:
            found = True
            listed = [part.strip() for part in m.group(3).split(",") if part.strip()]
            if box not in listed:
                text = m.group(1) + ", ".join([*listed, box])
        elif m:
            stripped = _strip_from_member_list(text, box)
            if stripped is None:
                continue
            text = stripped
        kept.append((text, src))
    if target < 0 and not found:
        raise DiagramError(f'"{group}" is not a group in this diagram')
    out = kept

    # A connection keeps its linkStyle: when a line moved past another, the numbers follow.
    first: dict[int, int] = {}
    count = 0
    for i in range(len(lines)):
        first[i] = count
        count += links.get(i, 0)
    renumber: dict[int, int] = {}
    count = 0
    reordered = False
    for _text, src in out:
        if src is None:
            continue
        for k in range(links.get(src, 0)):
            renumber[first[src] + k] = count + k
            reordered = reordered or first[src] + k != count + k
        count += links.get(src, 0)
    # A linkStyle line that named connections above it still does: Mermaid refuses one that
    # comes before its connection, so it waits until that connection is written.
    texts: list[str] = []
    waiting: list[tuple[str, int]] = []
    written_links = 0
    for text, src in out:
        m = _LINK_STYLE.match(text) if reordered and src is not None else None
        if m is not None and src is not None:
            named = [int(n) for n in m.group(2).split(",")]
            numbers = [renumber.get(n, n) for n in named]
            text = m.group(1) + ",".join(str(n) for n in numbers) + m.group(3)
            if max(named) < first[src] and max(numbers) >= written_links:
                waiting.append((text, max(numbers)))
                continue
        texts.append(text)
        written_links += links.get(src, 0) if src is not None else 0
        texts.extend(held for held, last in waiting if last < written_links)
        waiting = [(held, last) for held, last in waiting if last >= written_links]
    texts.extend(held for held, _last in waiting)

    # A box written with two shapes is drawn with the last. Where the move changed which
    # one is last, the one that was drawn is written again below, where it names no group.
    drawn = _drawn_shapes(source)
    now = _drawn_shapes("\n".join(texts))
    texts.extend(_canvas_indent(lines) + shape for nid, shape in drawn.items() if now.get(nid) != shape)

    result = "\n".join(texts)
    kept_shapes = _drawn_shapes(result)
    if (not _only_the_group_changed(known, read_diagram(result), box, group)
            or any(kept_shapes.get(nid) != shape for nid, shape in drawn.items())):
        raise DiagramError(f'moving "{box}" would change more than its group, so nothing was written')
    return result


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
    return _move_box_to_group(source, known, box, group)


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


# ---- Mind maps and boards: start a flow from a branch or a section (GRPH-3255, PRD-157) ----

#: The diagram kinds a branch or a section can start. Each is a spec type tag (PRD-156).
FLOW_KINDS = frozenset({"user-flow", "logic-flow", "architecture"})

# Mermaid 13's mind map grammar, read as its own parser reads it (probed from the
# diagram-mindmap chunk in web/node_modules/mermaid) and as the web reader reads it
# (web/src/lib/canvas/mindmap.ts): an id is any run of characters up to a shape opener —
# spaces, dots and a leading digit included — and the shape's words are the label
# (`Research (on effectiveness)` labels "on effectiveness"). `::icon(…)` and `:::class`
# lines decorate the node above them and are not branches. A shape's text, quoted or
# markdown, may span lines. The label's words are read the way mermaid draws them
# (`_mindmap_marks`, GRPH-3332). A line this reader cannot faithfully read makes the
# whole map None: start_flow never seeds from a map it cannot read.
_ID_STOP = frozenset("([)]{}")
_OPENERS = (("{{", "}}"), ("((", "))"), ("))", "(("), ("(-", ")"),
            ("(", ")"), (")", "("), ("[", "]"))
_TEXT_STOP = frozenset(")]}(")

# Mermaid 13 draws every mind map label as markdown (`markdownAlwaysOn`), so the label
# reader below is a port of its own — `cook`, `labelSource`, `markdownLines`, `inline`,
# `emphasisAt`, `tidy` and `finish` — and mirrors `markSpans` in
# web/src/lib/canvas/mindmap.ts line for line: change both together. The web test
# `mindmap.mermaid.test.ts` renders every shared fixture with the real library.
#
# JavaScript's whitespace (`\s`, `trim`), spelled out: Python's own set differs (it has
# \x1c-\x1f and lacks \ufeff), and the two readers must agree on every character.
_JS_WS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_JS_WS_RE = re.compile(f"[{_JS_WS}]")
_JS_LEAD = re.compile(f"^[{_JS_WS}]+")
_JS_TRAIL = re.compile(f"[{_JS_WS}]+\\Z")


def _js_trim(text: str) -> str:
    return _JS_TRAIL.sub("", _JS_LEAD.sub("", text))


# Mermaid's entity names (core/src/text/entities.ts). It knows no others: `&eacute;` is
# drawn as written. The legacy ones are also read without their `;`, as HTML does.
_NAMED_ENTITIES = {
    "amp": "&", "lt": "<", "gt": ">", "quot": '"', "nbsp": "\u00a0", "shy": "\u00ad",
    "copy": "©", "reg": "®", "deg": "°", "plusmn": "±", "times": "×", "divide": "÷",
    "middot": "·", "sect": "§", "para": "¶", "pound": "£", "yen": "¥", "cent": "¢",
    "laquo": "«", "raquo": "»",
    "apos": "'", "trade": "™", "bull": "•", "hellip": "…", "ndash": "–", "mdash": "—",
    "lsquo": "\u2018", "rsquo": "\u2019", "ldquo": "\u201c", "rdquo": "\u201d",
    "euro": "€", "larr": "←", "rarr": "→", "uarr": "↑", "darr": "↓", "harr": "↔",
    "rArr": "⇒", "lArr": "⇐", "hArr": "⇔", "ne": "≠", "le": "≤", "ge": "≥",
    "infin": "∞", "check": "✓", "hearts": "♥",
    "colon": ":", "semi": ";", "vert": "|", "verbar": "|", "lpar": "(", "rpar": ")",
    "lsqb": "[", "rsqb": "]", "lcub": "{", "rcub": "}", "num": "#", "excl": "!",
    "quest": "?", "commat": "@", "equals": "=", "plus": "+", "comma": ",",
    "period": ".", "sol": "/", "bsol": "\\", "grave": "`", "lowbar": "_",
    "percnt": "%", "dollar": "$", "ast": "*",
}
_LEGACY_ENTITIES = frozenset({
    "amp", "lt", "gt", "quot", "nbsp", "shy", "copy", "reg", "deg", "plusmn", "times",
    "divide", "middot", "sect", "para", "pound", "yen", "cent", "laquo", "raquo",
})
_ENTITY = re.compile(r"&(?:#([0-9]+)|#[xX]([0-9a-fA-F]+)|([A-Za-z][A-Za-z0-9]*))(;?)")
_HASH_ENTITY = re.compile(r"#([A-Za-z0-9_]+);")


def _entity_at(source: str, at: int) -> tuple[str, int] | None:
    """The entity written at `at` as (its character, the source length it takes), or
    None. Mermaid's `entityAt`."""
    m = _ENTITY.match(source, at)
    if not m:
        return None
    dec, hexa, name, semi = m.groups()
    if name is not None:
        if semi and name in _NAMED_ENTITIES:
            return _NAMED_ENTITIES[name], len(m.group(0))
        for n in range(len(name), 1, -1):
            if name[:n] in _LEGACY_ENTITIES:
                return _NAMED_ENTITIES[name[:n]], n + 1
        return None
    code = int(dec) if dec is not None else int(hexa, 16)
    ok = 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF
    return chr(code if ok else 0xFFFD), len(m.group(0))


def _entity_refs(text: str) -> str:
    """Mermaid's `cook`: `#name;` becomes `&name;` where mermaid knows the name, and
    `#35;` becomes `&#35;`. The entity is decoded later, as text: `#42;x#42;` draws
    `*x*`, not an italic x."""
    def ref(m: re.Match) -> str:
        name = m.group(1)
        if name.isascii() and name.isdigit():
            return f"&#{name};"
        return f"&{name};" if _entity_at(f"&{name};", 0) else m.group(0)
    return _HASH_ENTITY.sub(ref, text)


_QUOTED_MARKDOWN = re.compile(r'^"`([^`]*)`"\Z')
_WRITTEN_BREAK = re.compile(r"\$\$[\s\S]*?\$\$|\\n", re.IGNORECASE)
_BLANK_LINES = re.compile(f"\n[{_JS_WS}]*\n")
_END_BR = re.compile(f"<br[{_JS_WS}]*/?>\\Z", re.IGNORECASE)
_MD_BREAK = re.compile(f"<br[{_JS_WS}]*/?>|\r\n?", re.IGNORECASE)
_BULLET = re.compile(f"^([ \t]*)[-*] +(?=[^{_JS_WS}])")
_BULLETS = ("\u2022 ", "\u25e6 ")


def _label_source(label: str, markdown_string: bool) -> str:
    """Mermaid's `labelSource`: a written `\\n` is a line break (not inside `$$…$$`),
    blank lines go, and so do the breaks and blanks at the end. A bare "`…`" is its
    inside."""
    quoted = None if markdown_string else _QUOTED_MARKDOWN.match(_js_trim(label))
    text = quoted.group(1) if quoted else label
    text = _WRITTEN_BREAK.sub(lambda m: m.group(0) if len(m.group(0)) > 2 else "<br>", text)
    text = _BLANK_LINES.sub("\n", text)
    while True:
        end = len(text)
        while end > 0 and text[end - 1] <= " ":
            end -= 1
        text = text[:end]
        br = _END_BR.search(text)
        if not br:
            return text
        text = text[:br.start()]


def _markdown_lines(text: str) -> list[tuple[str, str | None]]:
    """Mermaid's `markdownLines`: the written lines as (source, bullet), without their
    common indent and without blank ones; a `- ` or `* ` line is a bullet, a deeper
    one a nested bullet."""
    source = _MD_BREAK.sub("\n", text).split("\n")
    common: int | None = None
    for line in source:
        if _js_trim(line) != "":
            lead = len(line) - len(_JS_LEAD.sub("", line))
            common = lead if common is None else min(common, lead)
    out: list[tuple[str, str | None]] = []
    top: int | None = None
    for raw in source:
        if _js_trim(raw) == "":
            continue
        line = raw[common or 0:]
        m = _BULLET.match(line)
        if not m:
            out.append((line, None))
            continue
        indent = len(m.group(1))
        nested = top is not None and indent > top
        if not nested:
            top = indent
        out.append((line[m.end():], _BULLETS[1 if nested else 0]))
    return out


_BOLD = 1
_ITALIC = 2
_MONO = 4
_SUB = 8
_SUP = 16
_UNDERLINE = 32
_STRIKE = 64
# The tags mermaid reads as styling (core/src/text/formatting-tag.ts). A `<br>` it did
# not take as a line break (`</br>`, `<br class="x">`) is read and draws nothing.
_TAG_STYLE = {"b": _BOLD, "strong": _BOLD, "i": _ITALIC, "em": _ITALIC, "sub": _SUB,
              "sup": _SUP, "u": _UNDERLINE, "ins": _UNDERLINE, "s": _STRIKE,
              "strike": _STRIKE, "del": _STRIKE}
_TAG = re.compile(
    f"<(/?)(br|b|strong|i|em|sub|sup|u|ins|s|strike|del)(?:[{_JS_WS}][^<>]*)?/?>",
    re.IGNORECASE)
# A link or an image. Mermaid draws a link nothing here can follow and shortens an
# image's source, so a label holding one is not read.
_NOT_READ = re.compile(f"<(?:a(?=[{_JS_WS}>])|img(?=[{_JS_WS}/>]))", re.IGNORECASE)
_ESCAPABLE = re.compile(r"[!-/:-@\[-`{-~]")
_WORD = re.compile(r"[A-Za-z0-9_]")
_SPACES = re.compile(r"[ \t]+")
# What mermaid's SVG writer leaves out of a text: soft hyphens (dropped before it) and
# the characters XML cannot hold.
_NOT_DRAWN = re.compile("[\u00ad\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _tag_closes(source: str, at: int, body_start: int) -> bool:
    """Mermaid's `tagEnd`: whether the `<a` or `<img` at `at` is a tag — a `>` closes it
    before another `<` opens, quotes skipped. `x <a b` is words, not a tag."""
    if at >= source.rfind(">"):
        return False
    quote = ""
    for ch in source[body_start:]:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == ">":
            return True
        elif ch == "<":
            return False
    return False


def _emphasis_len(source: str, i: int, ch: str, marked: int) -> int:
    """Mermaid's `emphasisAt`: how many characters at `i` are a mark, or 0. A mark
    opens before a non-space when a closer follows, and closes after a non-space, so
    `2 * 3 * 4` is not one. A `_` between word characters is part of the word."""
    double = source[i + 1:i + 2] == ch
    length = 2 if double else 1
    prev = source[i - 1] if i else " "
    nxt = source[i + length:i + length + 1] or " "
    opening = (marked & (_BOLD if double else _ITALIC)) == 0
    if opening:
        can = (not _JS_WS_RE.match(nxt)
               and source.find(ch + ch if double else ch, i + length + 1) >= 0)
    else:
        can = not _JS_WS_RE.match(prev)
    intra_word = ch == "_" and bool(_WORD.match(prev)) and bool(_WORD.match(nxt))
    return length if can and not intra_word else 0


def _inline_pieces(source: str, tags: dict[int, int]) -> list[tuple[str, int]] | None:
    """Mermaid's `inline` for one written line: the words as (text, style) pieces, or
    None where the line holds a link or an image. `**` and `__` toggle bold and `*`
    and `_` italic for the rest of the line; a tag counts up and down in `tags`, which
    carries on to the next line; a backslash before punctuation, an entity and a
    backtick span are text, never marks. The walk is on the string as written:
    lowercasing it first would shift every index after an İ."""
    out: list[tuple[str, int]] = []
    buf: list[str] = []
    style = 0
    marked = 0

    def flush() -> None:
        if buf:
            out.append(("".join(buf), style))
            buf.clear()

    def restyle() -> None:
        nonlocal style
        nxt = marked
        for bit, count in tags.items():
            if count > 0:
                nxt |= bit
        if nxt != style:
            flush()
            style = nxt

    restyle()
    i = 0
    while i < len(source):
        ch = source[i]
        if ch == "<":
            m = _TAG.match(source, i)
            if m:
                bit = _TAG_STYLE.get(m.group(2).lower())
                if bit is not None:
                    tags[bit] = max(0, tags.get(bit, 0) + (-1 if m.group(1) == "/" else 1))
                restyle()
                i = m.end()
                continue
            tag = _NOT_READ.match(source, i)
            if tag and _tag_closes(source, i, tag.end()):
                return None
        elif ch == "&":
            entity = _entity_at(source, i)
            if entity:
                buf.append(entity[0])
                i += entity[1]
                continue
        elif ch == "\\" and _ESCAPABLE.match(source[i + 1:i + 2]):
            buf.append(source[i + 1])
            i += 2
            continue
        elif ch == "`":
            end = source.find("`", i + 1)
            if end > i + 1:
                flush()
                out.append((source[i + 1:end], style | _MONO))
                i = end + 1
                continue
        elif ch in "*_":
            length = _emphasis_len(source, i, ch, marked)
            if length:
                marked ^= _BOLD if length == 2 else _ITALIC
                restyle()
                i += length
                continue
        buf.append(ch)
        i += 1
    flush()
    return out


def _merge_pieces(pieces: list[tuple[str, int]]) -> list[list]:
    merged: list[list] = []
    for text, style in pieces:
        if merged and merged[-1][1] == style:
            merged[-1][0] += text
        else:
            merged.append([text, style])
    return merged


def _drawn_line(pieces: list[tuple[str, int]], bullet: str | None) -> list[tuple[str, int]]:
    """Mermaid's `tidy` then `finish` for one line that did not wrap: runs of spaces
    are one space, none at a piece's start after a space, none at the line's ends;
    soft hyphens and the characters XML cannot hold are not drawn."""
    tidy: list[list] = []
    space = True
    for text, style in pieces:
        t = _SPACES.sub(" ", text)
        if space and t.startswith(" "):
            t = t[1:]
        if t == "":
            continue
        space = t.endswith(" ")
        tidy.append([t, style])
    if tidy and tidy[-1][0].endswith(" "):
        tidy[-1][0] = tidy[-1][0][:-1]
    kept = [(t, style) for t, style in tidy if t != ""]
    if bullet is not None:
        kept.insert(0, (bullet, 0))
    merged = _merge_pieces(kept)
    if merged:
        merged[0][0] = _JS_LEAD.sub("", merged[0][0])
        merged[-1][0] = _JS_TRAIL.sub("", merged[-1][0])
    drawn = [(_NOT_DRAWN.sub("", t), style) for t, style in merged]
    return [(t, style) for t, style in drawn if t != ""]


def _mindmap_marks(label: str, markdown_string: bool = False) -> list[tuple[str, int]] | None:
    """A label as mermaid draws it: the words as (text, style) spans, the marks
    themselves gone. `**`/`__`/`<b>`/`<strong>` are bold and `*`/`_`/`<i>`/`<em>`
    italic, alone or overlapping; `<u>`, `<s>`, `<sub>`, `<sup>` and a backtick span
    are read too. An entity, a backslash-escaped mark and any other tag are text. The
    label's lines (`<br>`, a written `\\n`, a new line in a quoted label) are joined
    by a space; a mark never runs past its line. None when the label holds a link or
    an image, which only Mermaid draws. `markdown_string` says the label was written
    as "`…`". Mirrors `markSpans` in web/src/lib/canvas/mindmap.ts."""
    text = _label_source(_entity_refs(label), markdown_string)
    if "](" in text:
        return None
    tags: dict[int, int] = {}
    words: list[tuple[str, int]] = []
    for source, bullet in _markdown_lines(text):
        pieces = _inline_pieces(source, tags)
        if pieces is None:
            return None
        drawn = _drawn_line(pieces, bullet)
        if not drawn:
            continue
        if words:
            words.append((" ", 0))
        # Inside both <sub> and <sup>, mermaid draws raised.
        words.extend((t, style & ~_SUB if style & _SUP else style) for t, style in drawn)
    return [(t, style) for t, style in _merge_pieces(words)]


def _mindmap_plain_marks(label: str, markdown_string: bool = False) -> str | None:
    """The label's plain words as mermaid draws them, or None when the label holds a
    link or an image."""
    marks = _mindmap_marks(label, markdown_string)
    return None if marks is None else "".join(text for text, _style in marks)


def _mindmap_statement(lines: list[str], start: int) -> tuple[str, bool, int] | None:
    """One node statement at `start`: its label as written, whether that was a markdown
    string, and the lines it spans; None when the lines are not a node this reader can
    faithfully read."""
    first = lines[start].strip()
    j = 0
    while j < len(first) and first[j] not in _ID_STOP:
        j += 1
    rest = first[j:]
    if rest == "":
        # Mermaid's lexer takes spaces and tabs off a bare line, nothing else.
        return lines[start].strip(" \t"), False, 1
    opener = next(((o, c) for o, c in _OPENERS if rest.startswith(o)), None)
    if opener is None:
        return None
    open_, close = opener
    # `j` is an index on the trimmed line; the buffer keeps the original indent.
    indent = len(lines[start]) - len(lines[start].lstrip())
    buf = "\n".join(lines[start:])
    p = indent + j + len(open_)
    md = False
    if buf[p:p + 1] == '"':
        md = buf[p + 1:p + 2] == "`"
        end_token = '`"' if md else '"'
        e = buf.find(end_token, p + 1)
        if e < 0:
            return None
        inner = buf[p + 2:e] if md else buf[p + 1:e]
        p = e + len(end_token)
    else:
        e = p
        while e < len(buf) and buf[e] not in _TEXT_STOP:
            e += 1
        if e >= len(buf):
            return None
        inner = buf[p:e]
        p = e
    if not buf.startswith(close, p):
        return None
    p += len(close)
    nl = buf.find("\n", p)
    tail = (buf[p:] if nl < 0 else buf[p:nl]).strip()
    if tail != "" and not tail.startswith("%%"):
        return None
    return inner, md, buf[:p].count("\n") + 1


def read_mindmap(source: str) -> list[dict] | None:
    """The nodes of a mermaid mind map, in text order, or None when it is not one or
    holds a line this reader cannot faithfully read (the web reader lets Mermaid draw
    such a map; start_flow seeds from none of it).

    Each node is `{id, label, depth, line, parent, children}`; `id` is `n<line>`, the
    line it is written on (1-based in the fence), so the reader and this service name
    the same branch. `label` is the plain words as mermaid draws them, its marks read
    as styling (GRPH-3332); a label holding a link or an image is one this reader
    cannot read. Depth comes from indentation, as mermaid reads it. An empty mind
    map returns `[]` — no branches, which is not the same as not a mind map.
    """
    lines = (source or "").split("\n")
    first = next((i for i, ln in enumerate(lines) if ln.strip() != ""), None)
    if first is None:
        return None
    start = 0
    if lines[first].strip() == "---":
        close = next((i for i in range(first + 1, len(lines)) if lines[i].strip() == "---"), None)
        if close is None:
            return None
        start = close + 1
    header = next((i for i in range(start, len(lines))
                   if lines[i].strip() != "" and not lines[i].strip().startswith("%%")), None)
    if header is None or lines[header].strip().split()[0].lower() != "mindmap":
        return None
    nodes: list[dict] = []
    stack: list[tuple[int, dict]] = []
    base: int | None = None
    i = header + 1
    while i < len(lines):
        raw = lines[i]
        text = raw.strip()
        if text == "" or text.startswith("%%"):
            i += 1
            continue
        if text.startswith("::icon("):
            if not nodes:
                return None
            buf = "\n".join(lines[i:])
            e = buf.find(")", len("::icon("))
            if e < 0:
                return None
            i += buf[:e + 1].count("\n") + 1
            continue
        if text.startswith(":::"):
            if not nodes or text[3:].strip() == "":
                return None
            i += 1
            continue
        indent = len(raw) - len(raw.lstrip())
        if base is None:
            base = indent
        elif indent <= base:
            return None
        stmt = _mindmap_statement(lines, i)
        if stmt is None:
            return None
        written, markdown_string, consumed = stmt
        label = _mindmap_plain_marks(written, markdown_string)
        if label is None:
            return None
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1] if stack else None
        node = {"id": f"n{i + 1}", "label": label, "depth": len(stack),
                "line": i + 1, "parent": parent["id"] if parent else None, "children": []}
        if parent is not None:
            parent["children"].append(node["id"])
        nodes.append(node)
        stack.append((indent, node))
        i += consumed
    return nodes


def _mindmap_subtree(nodes: list[dict], root_id: str) -> list[dict]:
    by_id = {n["id"]: n for n in nodes}
    out: list[dict] = []

    def walk(nid: str) -> None:
        node = by_id[nid]
        out.append(node)
        for child in node["children"]:
            walk(child)

    walk(root_id)
    return out


def _seeded_flow(labels: list[tuple[str, int | None]], kind: str) -> str:
    """A flowchart seeded from `(label, parent_index)` pairs, tagged with its kind.
    The first label is the root (parent None); every other node hangs off its parent."""
    used: set[str] = set()
    ids = [_node_id("", used) for _ in labels]
    lines = ["flowchart TD", f"  %% type: {kind}"]
    for nid, (label, _parent) in zip(ids, labels):
        lines.append("  " + _node_line(nid, "rectangle", label))
    for i, (_label, parent) in enumerate(labels):
        if parent is None:
            continue
        lines.append(f"  {ids[parent]} --> {ids[i]}")
    return "\n".join(lines)


def _board_sections(shapes: list[dict]) -> list[dict]:
    """A freeform board's named sections: the rectangles that carry a label."""
    return [s for s in shapes if s.get("kind") == "rectangle" and str(s.get("label", "")).strip()]


def _notes_in_section(shapes: list[dict], section: dict) -> list[dict]:
    """The board's notes (text shapes) whose centre the section holds, reading order.
    A note belongs to the smallest section that holds it, so nested sections keep theirs."""
    sections = _board_sections(shapes)

    def holds(s: dict, note: dict) -> bool:
        nx, ny = note["x"] + note["w"] / 2, note["y"] + note["h"] / 2
        return s["x"] <= nx <= s["x"] + s["w"] and s["y"] <= ny <= s["y"] + s["h"]

    out = []
    for note in (s for s in shapes if s.get("kind") == "text"):
        containing = [s for s in sections if holds(s, note)]
        if not containing:
            continue
        smallest = min(containing, key=lambda s: s["w"] * s["h"])
        if smallest["id"] == section["id"]:
            out.append(note)
    return sorted(out, key=lambda s: (s["y"], s["x"]))


def _flow_slug(branch: str, kind: str) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", branch.lower()).strip("-")
    return f"{words}-{kind}" if words else f"flow-{kind}"


def start_flow(db: Session, *, project_id: str, doc_id: str, branch: str, kind: str,
               created_by: str, slug: str = "", title: str = "") -> dict:
    """Start a user flow, logic flow or architecture diagram from a mind map branch or a
    board section (GRPH-3255). The new diagram is an idea that cites the document it came
    from (`@doc:`); the source is read, never written, so its hash is unchanged. The
    citation is a link and not a dependency: a later change to the source changes nothing
    in the new diagram's text, and a source that is gone leaves the citation unresolved.

    `branch` is the branch's or section's label as the reader names it — plain words,
    marks read as styling (GRPH-3332). A label two nodes share is
    refused, not guessed at. The default slug is the branch's words plus the kind, made
    unique so every start is a new idea; an explicit slug keeps put_idea's versioning.
    """
    from app.models import Document
    from app.services import documents as docs_svc
    from app.services.specs import _reference_text

    if kind not in FLOW_KINDS:
        raise errors.Validation(
            f"kind must be one of {', '.join(sorted(FLOW_KINDS))}: {kind!r}",
            hint="a branch or section starts a user flow, a logic flow or an architecture diagram")
    branch = (branch or "").strip()
    if not branch:
        raise errors.Validation("branch is empty",
                                hint="name the mind map branch or board section to start from")
    doc = db.get(Document, doc_id)
    if doc is None or doc.project_id != project_id:
        raise errors.NotFound(f"document not found in this project: {doc_id}")
    body = _reference_text(doc)
    if body is None:
        raise errors.Validation(
            f"the body of {doc_id} could not be read back to its hash",
            hint="the stored text does not rebuild this row; save it again before starting a flow")

    picked: list[tuple[str, list[tuple[str, int | None]]]] = []
    for fence in _fences(body):
        if fence.lang == "mermaid":
            nodes = read_mindmap(fence.inner)
            if nodes is None:
                continue
            for node in nodes:
                if node["label"] == branch:
                    subtree = _mindmap_subtree(nodes, node["id"])
                    index = {n["id"]: i for i, n in enumerate(subtree)}
                    # The branch itself is the new flow's root, even when the map has a
                    # root above it: that parent is not part of the branch.
                    labels = [(n["label"], None if i == 0 else index[n["parent"]])
                              for i, n in enumerate(subtree)]
                    picked.append(("mind map branch", labels))
        elif fence.lang == "sketch":
            try:
                _parse_sketch(fence.inner)
                shapes = json.loads(fence.inner)["shapes"]
            except (DiagramError, json.JSONDecodeError):
                continue
            for section in _board_sections(shapes):
                if str(section["label"]).strip() == branch:
                    notes = _notes_in_section(shapes, section)
                    labels = [(str(section["label"]).strip(), None)] + [
                        (str(n["label"]), 0) for n in notes]
                    picked.append(("board section", labels))
    if not picked:
        raise errors.Validation(
            f"no mind map branch or board section named {branch!r} in {doc_id}",
            hint="the branch is the label as the reader names it: plain words, marks read as styling")
    if len(picked) > 1:
        raise errors.Validation(
            f"{branch!r} names {len(picked)} branches or sections in {doc_id}",
            hint="rename one so the label names a single branch or section")
    surface, labels = picked[0]

    flow = _seeded_flow(labels, kind)
    # No trailing newline: the row's chunks strip it, and a body that does not rebuild
    # its hash reads as `unreadable` in the Spec reader.
    new_body = (f'Started from @doc:{doc_id} — {surface} "{branch}".\n\n'
                f"```mermaid\n{flow}\n```")
    if not title:
        title = f"{branch} — {kind.replace('-', ' ')}"
    if not slug:
        base_slug = _flow_slug(branch, kind)
        slug = base_slug
        n = 2
        while docs_svc._spec_rows(db, project_id, slug):
            slug = f"{base_slug}-{n}"
            n += 1
    return docs_svc.put_idea(db, project_id=project_id, body=new_body, title=title,
                             slug=slug, created_by=created_by)
