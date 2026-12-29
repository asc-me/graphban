/** GRPH-3255 — a mind map read as branches that fold; selecting one dims the rest.
 *  Reading only: the text stays the source, edited as text or in chat. The parser
 *  mirrors `diagram_edit.read_mindmap` on the server, so a branch the reader names is
 *  the branch `start_flow` seeds from. */

/** A run of a label's words drawn in one style (GRPH-3332). The reader draws these as
 *  React elements, never by inserting the source as HTML. */
export interface MindMapMark {
  text: string;
  bold: boolean;
  italic: boolean;
}

export interface MindMapNode {
  /** `n<line>` — the line the node is written on, 1-based in the fence. */
  id: string;
  /** The plain words, marks read as styling — the same label `read_mindmap` gives. */
  label: string;
  marks: MindMapMark[];
  depth: number;
  line: number;
  parent: string | null;
  children: string[];
}

export interface MindMap {
  nodes: MindMapNode[];
  roots: string[];
  byId: Record<string, MindMapNode>;
}

// Mermaid 13's mind map grammar, as its own parser reads it (probed from the
// diagram-mindmap chunk in web/node_modules/mermaid): an id is any run of characters
// up to a shape opener — spaces, dots and a leading digit included — and the shape's
// words are the label (`Research (on effectiveness)` labels "on effectiveness").
// `::icon(…)` and `:::class` lines decorate the node above them and are not branches.
// A shape's text, quoted or markdown, may span lines. Entities decode as the browser
// draws them; bold/italic marks read as styling, not text (GRPH-3332). A line this
// reader cannot read faithfully makes the whole map null:
// Mermaid draws it instead, never wrong branches.
const ID_STOP = new Set(["(", "[", ")", "]", "{", "}"]);
const OPENERS: ReadonlyArray<readonly [string, string]> = [
  ["((", "))"], ["))", "(("], ["{{", "}}"], ["(-", ")"],
  ["(", ")"], [")", "("], ["[", "]"],
];
const TEXT_STOP = new Set([")", "]", "(", "}"]);

// The named entities this reader decodes. Any other `#…;` or `&…;` makes the map
// unreadable, so Mermaid draws it rather than the reader showing a code mermaid renders.
const NAMED: Record<string, string> = {
  quot: '"', amp: "&", lt: "<", gt: ">", apos: "'", nbsp: "\u00a0",
  copy: "©", reg: "®", trade: "™", hellip: "…", mdash: "—", ndash: "–",
  lsquo: "\u2018", rsquo: "\u2019", ldquo: "\u201c", rdquo: "\u201d",
  laquo: "«", raquo: "»", deg: "°", plusmn: "±", frac12: "½", frac14: "¼", frac34: "¾",
  sup1: "¹", sup2: "²", sup3: "³", micro: "µ", para: "¶", middot: "·",
  times: "×", divide: "÷", ne: "≠", le: "≤", ge: "≥", infin: "∞",
  larr: "←", rarr: "→", bull: "•", dagger: "†", permil: "‰", prime: "′",
  euro: "€", pound: "£", yen: "¥", cent: "¢", sect: "§", not: "¬",
  uml: "¨", macr: "¯", acute: "´", cedil: "¸", ordm: "º", ordf: "ª",
  aring: "å", eacute: "é", egrave: "è", ecirc: "ê", auml: "ä", ouml: "ö", uuml: "ü", szlig: "ß",
};

/** Entity-decoded text, or null when an entity cannot be decoded. */
function cook(text: string): string | null {
  let out = "";
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c === "#" || c === "&") {
      const m = /^[#&](\d+|[A-Za-z][A-Za-z0-9]*);/.exec(text.slice(i));
      if (m) {
        const name = m[1];
        let ch: string | undefined;
        if (/^\d+$/.test(name)) {
          const code = Number.parseInt(name, 10);
          ch = code > 0 && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff)
            ? String.fromCodePoint(code) : "\ufffd";
        } else {
          ch = NAMED[name];
        }
        if (ch === undefined) return null;
        out += ch;
        i += m[0].length;
        continue;
      }
    }
    out += c;
    i += 1;
  }
  return out;
}

function normalizeLabel(text: string): string {
  return text.replace(/<br\s*\/?>/gi, " ").replace(/\s+/g, " ").trim();
}

// Mermaid 13's label reader (`emphasisAt` + `formattingTagAt` in core/src/text/label.ts),
// walked on the original string. `**` and `*` toggle, so `***Both***` is one bold
// delimiter and one italic delimiter, and the trailing `***` of `**Bold *inner***`
// closes both. `<b>`/`<i>` are counters (case-insensitive, attributes allowed) and may
// hold whitespace; edge spaces come off the way mermaid's `tidy` + `trimEnds` trim a
// drawn line. Any other tag stays literal text. Mirrored by `_mindmap_plain_marks`.
// Never lowercase the whole label: İ (U+0130) lowercases to two code points, and those
// indexes slice the original into `İ *old*`.
const BOLD = 1;
const ITALIC = 2;
const HTML_MARK = /^<(\/?)(b|i)(?:\s[^<>]*)?\/?>/i;

function emphasisLen(source: string, i: number, marked: number): number {
  if (source[i] !== "*") return 0;
  const double = source[i + 1] === "*";
  const len = double ? 2 : 1;
  const prev = source[i - 1] ?? " ";
  const next = source[i + len] ?? " ";
  const bit = double ? BOLD : ITALIC;
  const opening = (marked & bit) === 0;
  const can = opening
    ? next.trim() !== "" && source.includes(double ? "**" : "*", i + len + 1)
    : prev.trim() !== "";
  return can ? len : 0;
}

/** The label's words as styled spans: `**`/`<b>` bold, `*`/`<i>` italic, including
 *  where the delimiters overlap and where an HTML mark holds whitespace. A `*` opens
 *  on a non-space only when a closer exists, and closes after a non-space, so
 *  `2 * 3 * 4` is not a mark. The reader draws the spans as React elements, so no
 *  source ever reaches the page as HTML. */
export function markSpans(text: string): MindMapMark[] {
  const pieces: { text: string; style: number }[] = [];
  let buf = "";
  let marked = 0;
  const tags = [0, 0];
  let style = 0;
  const flush = () => {
    if (buf === "") return;
    const last = pieces[pieces.length - 1];
    if (last && last.style === style) last.text += buf;
    else pieces.push({ text: buf, style });
    buf = "";
  };
  const restyle = (next: number) => {
    if (next === style) return;
    flush();
    style = next;
  };
  const styleNow = () => marked | (tags[0] > 0 ? BOLD : 0) | (tags[1] > 0 ? ITALIC : 0);
  for (let i = 0; i < text.length; ) {
    if (text[i] === "<") {
      const m = HTML_MARK.exec(text.slice(i));
      if (m) {
        const bit = m[2].toLowerCase() === "b" ? 0 : 1;
        tags[bit] = Math.max(0, tags[bit] + (m[1] === "/" ? -1 : 1));
        restyle(styleNow());
        i += m[0].length;
        continue;
      }
    }
    const len = emphasisLen(text, i, marked);
    if (len > 0) {
      marked ^= len === 2 ? BOLD : ITALIC;
      restyle(styleNow());
      i += len;
      continue;
    }
    buf += text[i];
    i += 1;
  }
  flush();
  return tidyMarks(pieces);
}

/** Mermaid's `tidy` then `trimEnds` for one already-collapsed line: one leading space
 *  drops when the previous run ended on one, one trailing space drops off the last
 *  run, then the line's remaining edge whitespace goes. */
function tidyMarks(pieces: { text: string; style: number }[]): MindMapMark[] {
  const out: { text: string; style: number }[] = [];
  let space = true;
  for (const piece of pieces) {
    let t = piece.text.replace(/[ \t]+/g, " ");
    if (space && t.startsWith(" ")) t = t.slice(1);
    if (t === "") continue;
    space = t.endsWith(" ");
    const last = out[out.length - 1];
    if (last && last.style === piece.style) last.text += t;
    else out.push({ text: t, style: piece.style });
  }
  if (out.length > 0) {
    out[out.length - 1].text = out[out.length - 1].text.replace(/ $/, "");
    out[0].text = out[0].text.trimStart();
    out[out.length - 1].text = out[out.length - 1].text.trimEnd();
  }
  return out.filter((p) => p.text !== "").map((p) => ({
    text: p.text,
    bold: (p.style & BOLD) !== 0,
    italic: (p.style & ITALIC) !== 0,
  }));
}

/** One node statement at `start`: its label and the lines it spans, or null when the
 *  lines are not a node this reader can faithfully read. */
function nodeStatement(lines: string[], start: number): { label: string; consumed: number } | null {
  const first = lines[start].trim();
  let j = 0;
  while (j < first.length && !ID_STOP.has(first[j])) j += 1;
  const rest = first.slice(j);
  if (rest === "") {
    const label = cook(first);
    return label === null ? null : { label: normalizeLabel(label), consumed: 1 };
  }
  const opener = OPENERS.find(([o]) => rest.startsWith(o));
  if (!opener) return null;
  const [open, close] = opener;
  // `j` is an index on the trimmed line; the buffer keeps the original indent.
  const indent = lines[start].length - lines[start].trimStart().length;
  const buf = lines.slice(start).join("\n");
  let p = indent + j + open.length;
  let inner: string;
  if (buf[p] === '"') {
    const md = buf[p + 1] === "`";
    const endToken = md ? '`"' : '"';
    const e = buf.indexOf(endToken, p + 1);
    if (e < 0) return null;
    inner = md ? buf.slice(p + 2, e) : buf.slice(p + 1, e);
    p = e + endToken.length;
  } else {
    let e = p;
    while (e < buf.length && !TEXT_STOP.has(buf[e])) e += 1;
    if (e >= buf.length) return null;
    inner = buf.slice(p, e);
    p = e;
  }
  if (!buf.startsWith(close, p)) return null;
  p += close.length;
  const nl = buf.indexOf("\n", p);
  const tail = (nl < 0 ? buf.slice(p) : buf.slice(p, nl)).trim();
  if (tail !== "" && !tail.startsWith("%%")) return null;
  const label = cook(inner);
  if (label === null) return null;
  return { label: normalizeLabel(label), consumed: buf.slice(0, p).split("\n").length };
}

/** The lines and the first statement's index, past frontmatter and comments; null when
 *  there is no statement. */
function firstStatement(source: string): { lines: string[]; header: number } | null {
  const lines = (source ?? "").split("\n");
  const first = lines.findIndex((ln) => ln.trim() !== "");
  if (first < 0) return null;
  let start = 0;
  if (lines[first].trim() === "---") {
    const close = lines.findIndex((ln, i) => i > first && ln.trim() === "---");
    if (close < 0) return null;
    start = close + 1;
  }
  for (let i = start; i < lines.length; i++) {
    const t = lines[i].trim();
    if (t !== "" && !t.startsWith("%%")) return { lines, header: i };
  }
  return null;
}

/** Parse a mermaid mind map. Null when the text is not one or holds a line this reader
 *  cannot faithfully draw (Mermaid draws it instead); an empty mind map is a map with
 *  no nodes, which is not the same thing. */
export function readMindMap(source: string): MindMap | null {
  const fs = firstStatement(source);
  if (!fs) return null;
  const { lines, header } = fs;
  if (lines[header].trim().split(/\s+/)[0].toLowerCase() !== "mindmap") return null;

  const nodes: MindMapNode[] = [];
  const byId: Record<string, MindMapNode> = {};
  const roots: string[] = [];
  const stack: { indent: number; node: MindMapNode }[] = [];
  let base: number | null = null;
  let i = header + 1;
  while (i < lines.length) {
    const raw = lines[i];
    const text = raw.trim();
    if (text === "" || text.startsWith("%%")) {
      i += 1;
      continue;
    }
    if (text.startsWith("::icon(")) {
      if (nodes.length === 0) return null;
      const buf = lines.slice(i).join("\n");
      const e = buf.indexOf(")", "::icon(".length);
      if (e < 0) return null;
      i += buf.slice(0, e + 1).split("\n").length;
      continue;
    }
    if (text.startsWith(":::")) {
      if (nodes.length === 0 || text.slice(3).trim() === "") return null;
      i += 1;
      continue;
    }
    const indent = raw.length - raw.trimStart().length;
    if (base === null) base = indent;
    else if (indent <= base) return null;
    const stmt = nodeStatement(lines, i);
    if (stmt === null) return null;
    while (stack.length > 0 && stack[stack.length - 1].indent >= indent) stack.pop();
    const parent = stack.length > 0 ? stack[stack.length - 1].node : null;
    const marks = markSpans(stmt.label);
    const node: MindMapNode = {
      id: `n${i + 1}`,
      label: marks.map((m) => m.text).join(""),
      marks,
      depth: stack.length,
      line: i + 1,
      parent: parent ? parent.id : null,
      children: [],
    };
    if (parent) parent.children.push(node.id);
    else roots.push(node.id);
    nodes.push(node);
    byId[node.id] = node;
    stack.push({ indent, node });
    i += stmt.consumed;
  }
  return { nodes, roots, byId };
}

/** Why the mind map cannot be read, or null when it can. An empty map says so, and a
 *  map with lines the reader cannot draw says that — not "not a mind map". */
export function mindMapUnreadableReason(source: string): string | null {
  const fs = firstStatement(source);
  if (!fs || fs.lines[fs.header].trim().split(/\s+/)[0].toLowerCase() !== "mindmap") {
    return "not a mind map";
  }
  const map = readMindMap(source);
  if (map === null) return "the mind map has lines this reader cannot draw; Mermaid draws it instead";
  if (map.nodes.length === 0) return "the mind map has no branches";
  return null;
}

/** The branch and everything under it. */
export function subtreeIds(map: MindMap, id: string): Set<string> {
  const out = new Set<string>();
  const walk = (nid: string) => {
    const node = map.byId[nid];
    if (!node || out.has(nid)) return;
    out.add(nid);
    for (const child of node.children) walk(child);
  };
  walk(id);
  return out;
}

/** Nodes hidden because a branch above them is folded. The folded branch itself stays. */
export function hiddenByFolds(map: MindMap, folded: ReadonlySet<string>): Set<string> {
  const hidden = new Set<string>();
  const walk = (id: string, ancestorFolded: boolean) => {
    const node = map.byId[id];
    if (!node) return;
    if (ancestorFolded) hidden.add(id);
    const below = ancestorFolded || folded.has(id);
    for (const child of node.children) walk(child, below);
  };
  for (const root of map.roots) walk(root, false);
  return hidden;
}

/** Every node outside the selected branch. No selection dims nothing. */
export function dimmedBySelection(map: MindMap, selected: string | null): Set<string> {
  if (selected === null || !map.byId[selected]) return new Set();
  const lit = subtreeIds(map, selected);
  return new Set(map.nodes.filter((n) => !lit.has(n.id)).map((n) => n.id));
}
