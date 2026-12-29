/** GRPH-3255 — a mind map read as branches that fold; selecting one dims the rest.
 *  Reading only: the text stays the source, edited as text or in chat. The parser
 *  mirrors `diagram_edit.read_mindmap` on the server, so a branch the reader names is
 *  the branch `start_flow` seeds from. */

/** A run of a label's words drawn in one style (GRPH-3332). The reader draws these as
 *  React elements, never by inserting the source as HTML. The styles past bold and
 *  italic are set only where the label asks for them. */
export interface MindMapMark {
  text: string;
  bold: boolean;
  italic: boolean;
  /** A backtick span. */
  mono?: true;
  /** `<u>` or `<ins>`. */
  underline?: true;
  /** `<s>`, `<strike>` or `<del>`. */
  strike?: true;
  sub?: true;
  sup?: true;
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
// A shape's text, quoted or markdown, may span lines. The label's words and styles are
// read the way mermaid draws them (`markSpans`, GRPH-3332). A line this reader cannot
// read faithfully makes the whole map null: Mermaid draws it instead, never wrong
// branches.
const ID_STOP = new Set(["(", "[", ")", "]", "{", "}"]);
const OPENERS: ReadonlyArray<readonly [string, string]> = [
  ["((", "))"], ["))", "(("], ["{{", "}}"], ["(-", ")"],
  ["(", ")"], [")", "("], ["[", "]"],
];
const TEXT_STOP = new Set([")", "]", "(", "}"]);

// Mermaid 13 draws every mind map label as markdown (`markdownAlwaysOn`), so the label
// reader below is a port of its own: `cook` (shared/src/parser), `labelSource`,
// `markdownLines`, `inline`, `emphasisAt`, `tidy` and `finish` (core/src/text), read
// from the chunk in web/node_modules/mermaid and checked against what mermaid draws
// (`mindmap.mermaid.test.ts` renders every shared fixture with the real library).
// Mirrored line for line by `_mindmap_marks` in backend/app/services/diagram_edit.py:
// change both together.

// Mermaid's entity names (core/src/text/entities.ts). It knows no others: `&eacute;` is
// drawn as written. The LEGACY ones are also read without their `;`, as HTML does.
const NAMED: Record<string, string> = {
  amp: "&", lt: "<", gt: ">", quot: '"', nbsp: "\u00a0", shy: "\u00ad", copy: "©",
  reg: "®", deg: "°", plusmn: "±", times: "×", divide: "÷", middot: "·", sect: "§",
  para: "¶", pound: "£", yen: "¥", cent: "¢", laquo: "«", raquo: "»",
  apos: "'", trade: "™", bull: "•", hellip: "…", ndash: "–", mdash: "—",
  lsquo: "\u2018", rsquo: "\u2019", ldquo: "\u201c", rdquo: "\u201d", euro: "€",
  larr: "←", rarr: "→", uarr: "↑", darr: "↓", harr: "↔", rArr: "⇒", lArr: "⇐",
  hArr: "⇔", ne: "≠", le: "≤", ge: "≥", infin: "∞", check: "✓", hearts: "♥",
  colon: ":", semi: ";", vert: "|", verbar: "|", lpar: "(", rpar: ")", lsqb: "[",
  rsqb: "]", lcub: "{", rcub: "}", num: "#", excl: "!", quest: "?", commat: "@",
  equals: "=", plus: "+", comma: ",", period: ".", sol: "/", bsol: "\\", grave: "`",
  lowbar: "_", percnt: "%", dollar: "$", ast: "*",
};
const LEGACY = new Set([
  "amp", "lt", "gt", "quot", "nbsp", "shy", "copy", "reg", "deg", "plusmn", "times",
  "divide", "middot", "sect", "para", "pound", "yen", "cent", "laquo", "raquo",
]);
const RE_ENTITY = /&(?:#(\d+)|#[xX]([\da-fA-F]+)|([A-Za-z][A-Za-z\d]*))(;?)/y;

/** The entity written at `at` as [its character, the source length it takes], or null.
 *  Mermaid's `entityAt`. */
function entityAt(source: string, at: number): [string, number] | null {
  RE_ENTITY.lastIndex = at;
  const m = RE_ENTITY.exec(source);
  if (!m) return null;
  const [all, dec, hex, name, semi] = m;
  if (name !== undefined) {
    if (semi !== "" && Object.prototype.hasOwnProperty.call(NAMED, name)) return [NAMED[name], all.length];
    for (let n = name.length; n > 1; n--) {
      const legacy = name.slice(0, n);
      if (LEGACY.has(legacy)) return [NAMED[legacy], n + 1];
    }
    return null;
  }
  const code = dec !== undefined ? Number.parseInt(dec, 10) : Number.parseInt(hex, 16);
  const ok = code > 0 && code <= 0x10ffff && (code < 0xd800 || code > 0xdfff);
  return [String.fromCodePoint(ok ? code : 0xfffd), all.length];
}

/** Mermaid's `cook`: `#name;` becomes `&name;` where mermaid knows the name, and
 *  `#35;` becomes `&#35;`. The entity is decoded later, as text: `#42;x#42;` draws
 *  `*x*`, not an italic x. */
function entityRefs(text: string): string {
  return text.replace(/#(\w+);/g, (all: string, name: string) => {
    if (/^\d+$/.test(name)) return `&#${name};`;
    return entityAt(`&${name};`, 0) ? `&${name};` : all;
  });
}

/** Mermaid's `labelSource`: a written `\n` is a line break (not inside `$$…$$`), blank
 *  lines go, and so do the breaks and blanks at the end. A bare `"`…`"` is its inside. */
function labelSource(label: string, markdownString: boolean): string {
  const quoted = markdownString ? undefined : /^"`([^`]*)`"$/.exec(label.trim())?.[1];
  let text = (quoted ?? label)
    .replace(/\$\$[\s\S]*?\$\$|\\n/gi, (m) => (m.length > 2 ? m : "<br>"))
    .replace(/\n\s*\n/g, "\n");
  for (;;) {
    let end = text.length;
    while (end > 0 && text[end - 1] <= " ") end -= 1;
    text = text.slice(0, end);
    const br = /<br\s*\/?>$/i.exec(text);
    if (!br) return text;
    text = text.slice(0, br.index);
  }
}

const BULLETS = ["\u2022 ", "\u25e6 "];

/** Mermaid's `markdownLines`: the written lines, without their common indent and
 *  without blank ones; a `- ` or `* ` line is a bullet, a deeper one a nested bullet. */
function markdownLines(text: string): { source: string; bullet: string | null }[] {
  const source = text.replace(/<br\s*\/?>|\r\n?/gi, "\n").split("\n");
  let common = Infinity;
  for (const line of source) {
    if (line.trim() !== "") common = Math.min(common, line.length - line.trimStart().length);
  }
  const out: { source: string; bullet: string | null }[] = [];
  let top: number | undefined;
  for (const raw of source) {
    if (raw.trim() === "") continue;
    const line = raw.slice(common);
    const m = /^([ \t]*)[-*] +(?=\S)/.exec(line);
    if (!m) {
      out.push({ source: line, bullet: null });
      continue;
    }
    const indent = m[1].length;
    const nested = top !== undefined && indent > top;
    if (!nested) top = indent;
    out.push({ source: line.slice(m[0].length), bullet: BULLETS[nested ? 1 : 0] });
  }
  return out;
}

const BOLD = 1;
const ITALIC = 2;
const MONO = 4;
const SUB = 8;
const SUP = 16;
const UNDERLINE = 32;
const STRIKE = 64;
// The tags mermaid reads as styling (core/src/text/formatting-tag.ts). A `<br>` it did
// not take as a line break (`</br>`, `<br class="x">`) is read and draws nothing.
const TAG_STYLE: Record<string, number> = {
  b: BOLD, strong: BOLD, i: ITALIC, em: ITALIC, sub: SUB, sup: SUP,
  u: UNDERLINE, ins: UNDERLINE, s: STRIKE, strike: STRIKE, del: STRIKE,
};
const RE_TAG = /<(\/?)(br|b|strong|i|em|sub|sup|u|ins|s|strike|del)(?:\s[^<>]*)?\/?>/iy;
// A link or an image. Mermaid draws a link the reader has no way to follow and shortens
// an image's source, so a label holding one is left for Mermaid to draw.
const RE_NOT_READ = /<(?:a(?=[\s>])|img(?=[\s/>]))/iy;
const RE_ESCAPABLE = /[!-/:-@[-`{-~]/;

type Piece = { text: string; style: number };

/** Mermaid's `tagEnd`: whether the `<a` or `<img` at `at` is a tag — a `>` closes it
 *  before another `<` opens, quotes skipped. `x <a b` is words, not a tag. */
function tagCloses(source: string, at: number, bodyStart: number): boolean {
  if (at >= source.lastIndexOf(">")) return false;
  let quote = "";
  for (let i = bodyStart; i < source.length; i++) {
    const ch = source[i];
    if (quote) {
      if (ch === quote) quote = "";
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === ">") {
      return true;
    } else if (ch === "<") {
      return false;
    }
  }
  return false;
}

/** Mermaid's `emphasisAt`: how many characters at `i` are a mark, or 0. A mark opens
 *  before a non-space when a closer follows, and closes after a non-space, so
 *  `2 * 3 * 4` is not one. A `_` between word characters is part of the word. */
function emphasisLen(source: string, i: number, ch: string, marked: number): number {
  const double = source[i + 1] === ch;
  const len = double ? 2 : 1;
  const prev = source[i - 1] ?? " ";
  const next = source[i + len] ?? " ";
  const opening = (marked & (double ? BOLD : ITALIC)) === 0;
  const can = opening
    ? next.trim() !== "" && source.includes(double ? ch + ch : ch, i + len + 1)
    : prev.trim() !== "";
  const intraWord = ch === "_" && /\w/.test(prev) && /\w/.test(next);
  return can && !intraWord ? len : 0;
}

/** Mermaid's `inline` for one written line: the words in styled pieces, or null where
 *  the line holds a link or an image. `**` and `__` toggle bold and `*` and `_` italic
 *  for the rest of the line; a tag counts up and down in `tags`, which carries on to
 *  the next line; a backslash before punctuation, an entity and a backtick span are
 *  text, never marks. The walk is on the string as written: lowercasing it first would
 *  shift every index after an İ. */
function inlinePieces(source: string, tags: Record<number, number>): Piece[] | null {
  const out: Piece[] = [];
  let text = "";
  let style = 0;
  let marked = 0;
  const flush = () => {
    if (text === "") return;
    out.push({ text, style });
    text = "";
  };
  const restyle = () => {
    let next = marked;
    for (const bit of Object.keys(tags)) if (tags[+bit] > 0) next |= +bit;
    if (next === style) return;
    flush();
    style = next;
  };
  restyle();
  for (let i = 0; i < source.length; ) {
    const ch = source[i];
    if (ch === "<") {
      RE_TAG.lastIndex = i;
      const m = RE_TAG.exec(source);
      if (m) {
        const bit = TAG_STYLE[m[2].toLowerCase()];
        if (bit !== undefined) tags[bit] = Math.max(0, (tags[bit] ?? 0) + (m[1] === "/" ? -1 : 1));
        restyle();
        i += m[0].length;
        continue;
      }
      RE_NOT_READ.lastIndex = i;
      const tag = RE_NOT_READ.exec(source);
      if (tag && tagCloses(source, i, i + tag[0].length)) return null;
    } else if (ch === "&") {
      const entity = entityAt(source, i);
      if (entity) {
        text += entity[0];
        i += entity[1];
        continue;
      }
    } else if (ch === "\\" && RE_ESCAPABLE.test(source[i + 1] ?? "")) {
      text += source[i + 1];
      i += 2;
      continue;
    } else if (ch === "`") {
      const end = source.indexOf("`", i + 1);
      if (end > i + 1) {
        flush();
        out.push({ text: source.slice(i + 1, end), style: style | MONO });
        i = end + 1;
        continue;
      }
    } else if (ch === "*" || ch === "_") {
      const len = emphasisLen(source, i, ch, marked);
      if (len > 0) {
        marked ^= len === 2 ? BOLD : ITALIC;
        restyle();
        i += len;
        continue;
      }
    }
    text += ch;
    i += 1;
  }
  flush();
  return out;
}

// What mermaid's SVG writer leaves out of a text: the characters XML cannot hold.
const RE_NOT_DRAWN = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]/gu;

/** Mermaid's `tidy` then `finish` for one line that did not wrap: runs of spaces are
 *  one space, none at a piece's start after a space, none at the line's ends; soft
 *  hyphens and the characters XML cannot hold are not drawn. */
function drawnLine(pieces: Piece[], bullet: string | null): Piece[] {
  const tidy: Piece[] = [];
  let space = true;
  for (const piece of pieces) {
    let t = piece.text.replace(/[ \t]+/g, " ");
    if (space) t = t.replace(/^ /, "");
    if (t === "") continue;
    space = t.endsWith(" ");
    tidy.push({ text: t, style: piece.style });
  }
  if (tidy.length > 0) tidy[tidy.length - 1].text = tidy[tidy.length - 1].text.replace(/ $/, "");
  const kept = tidy.filter((p) => p.text !== "");
  if (bullet !== null) kept.unshift({ text: bullet, style: 0 });
  const merged = mergePieces(kept);
  if (merged.length > 0) {
    merged[0].text = merged[0].text.trimStart();
    merged[merged.length - 1].text = merged[merged.length - 1].text.trimEnd();
  }
  return merged
    .map((p) => ({ text: p.text.replace(/\u00ad/g, "").replace(RE_NOT_DRAWN, ""), style: p.style }))
    .filter((p) => p.text !== "");
}

function mergePieces(pieces: Piece[]): Piece[] {
  const merged: Piece[] = [];
  for (const piece of pieces) {
    const last = merged[merged.length - 1];
    if (last && last.style === piece.style) last.text += piece.text;
    else merged.push({ ...piece });
  }
  return merged;
}

/** A label as mermaid draws it: the words in styled spans, the marks themselves gone.
 *  `**`/`__`/`<b>`/`<strong>` are bold and `*`/`_`/`<i>`/`<em>` italic, alone or
 *  overlapping; `<u>`, `<s>`, `<sub>`, `<sup>` and a backtick span are read too. An
 *  entity, a backslash-escaped mark and any other tag are text. The label's lines
 *  (`<br>`, a written `\n`, a new line in a quoted label) are joined by a space; a mark
 *  never runs past its line. Null when the label holds a link or an image, which only
 *  Mermaid draws. `markdownString` says the label was written as "`…`". The reader
 *  draws the spans as React elements, so no source ever reaches the page as HTML. */
export function markSpans(label: string, markdownString = false): MindMapMark[] | null {
  const text = labelSource(entityRefs(label), markdownString);
  if (text.includes("](")) return null;
  const tags: Record<number, number> = {};
  const words: Piece[] = [];
  for (const line of markdownLines(text)) {
    const pieces = inlinePieces(line.source, tags);
    if (pieces === null) return null;
    const drawn = drawnLine(pieces, line.bullet);
    if (drawn.length === 0) continue;
    if (words.length > 0) words.push({ text: " ", style: 0 });
    // Inside both <sub> and <sup>, mermaid draws raised.
    for (const p of drawn) words.push({ text: p.text, style: p.style & SUP ? p.style & ~SUB : p.style });
  }
  return mergePieces(words).map((p) => {
    const mark: MindMapMark = {
      text: p.text,
      bold: (p.style & BOLD) !== 0,
      italic: (p.style & ITALIC) !== 0,
    };
    if (p.style & MONO) mark.mono = true;
    if (p.style & UNDERLINE) mark.underline = true;
    if (p.style & STRIKE) mark.strike = true;
    if (p.style & SUB) mark.sub = true;
    if (p.style & SUP) mark.sup = true;
    return mark;
  });
}

/** One node statement at `start`: its label as written, whether that was a markdown
 *  string, and the lines it spans; null when the lines are not a node this reader can
 *  faithfully read. */
function nodeStatement(
  lines: string[], start: number,
): { label: string; markdownString: boolean; consumed: number } | null {
  const first = lines[start].trim();
  let j = 0;
  while (j < first.length && !ID_STOP.has(first[j])) j += 1;
  const rest = first.slice(j);
  if (rest === "") {
    // Mermaid's lexer takes spaces and tabs off a bare line, nothing else.
    const label = lines[start].replace(/^[ \t]+|[ \t]+$/g, "");
    return { label, markdownString: false, consumed: 1 };
  }
  const opener = OPENERS.find(([o]) => rest.startsWith(o));
  if (!opener) return null;
  const [open, close] = opener;
  // `j` is an index on the trimmed line; the buffer keeps the original indent.
  const indent = lines[start].length - lines[start].trimStart().length;
  const buf = lines.slice(start).join("\n");
  let p = indent + j + open.length;
  let inner: string;
  let md = false;
  if (buf[p] === '"') {
    md = buf[p + 1] === "`";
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
  return { label: inner, markdownString: md, consumed: buf.slice(0, p).split("\n").length };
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
    const marks = markSpans(stmt.label, stmt.markdownString);
    if (marks === null) return null;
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
