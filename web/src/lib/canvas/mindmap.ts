/** GRPH-3255 — a mind map read as branches that fold; selecting one dims the rest.
 *  Reading only: the text stays the source, edited as text or in chat. The parser
 *  mirrors `diagram_edit.read_mindmap` on the server, so a branch the reader names is
 *  the branch `start_flow` seeds from. */

export interface MindMapNode {
  /** `n<line>` — the line the node is written on, 1-based in the fence. */
  id: string;
  label: string;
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

// A node is its words, optionally wrapped in a shape, optionally after an id:
// `root((mindmap))`, `id1[Square]`, `))Bang((`, or plain `Origins`. A space before the
// wrapper is not an id — `Research (on effectiveness)` is one plain node.
const NODE = /^(?:[A-Za-z_][\w-]*)?(\(\(.*\)\)|\)\).*\(\(|\{\{.*\}\}|\[.*\]|\(.*\)|\).*\()$/;

function labelOf(text: string): string {
  const m = NODE.exec(text);
  let t = text;
  if (m) {
    const wrapped = m[1];
    t = ["((", "))", "{{"].includes(wrapped.slice(0, 2))
      ? wrapped.slice(2, -2)
      : wrapped.slice(1, -1);
  }
  t = t.trim();
  if (t.length >= 2 && t.startsWith('"') && t.endsWith('"')) t = t.slice(1, -1);
  return t.replace(/\s*<br\s*\/?>\s*/gi, " ").trim();
}

/** Parse a mermaid mind map. Null when the text is not one; an empty mind map is a
 *  map with no nodes, which is not the same thing. */
export function readMindMap(source: string): MindMap | null {
  const lines = (source ?? "").split("\n");
  const first = lines.findIndex((ln) => ln.trim() !== "");
  if (first < 0) return null;
  let start = 0;
  if (lines[first].trim() === "---") {
    const close = lines.findIndex((ln, i) => i > first && ln.trim() === "---");
    if (close < 0) return null;
    start = close + 1;
  }
  let header = -1;
  for (let i = start; i < lines.length; i++) {
    const t = lines[i].trim();
    if (t !== "" && !t.startsWith("%%")) {
      header = i;
      break;
    }
  }
  if (header < 0 || lines[header].trim().split(/\s+/)[0].toLowerCase() !== "mindmap") return null;

  const nodes: MindMapNode[] = [];
  const byId: Record<string, MindMapNode> = {};
  const roots: string[] = [];
  const stack: { indent: number; node: MindMapNode }[] = [];
  for (let i = header + 1; i < lines.length; i++) {
    const raw = lines[i];
    const text = raw.trim();
    if (text === "" || text.startsWith("%%")) continue;
    const indent = raw.length - raw.trimStart().length;
    while (stack.length > 0 && stack[stack.length - 1].indent >= indent) stack.pop();
    const parent = stack.length > 0 ? stack[stack.length - 1].node : null;
    const node: MindMapNode = {
      id: `n${i + 1}`,
      label: labelOf(text),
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
  }
  return { nodes, roots, byId };
}

/** Why the mind map cannot be read, or null when it can. An empty map says so. */
export function mindMapUnreadableReason(source: string): string | null {
  const map = readMindMap(source);
  if (map === null) return "not a mind map";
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
