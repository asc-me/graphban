/** The seven diagram types (GRPH-3272, PRD-156 "Making one"). The type is a `%% type:` tag in
 *  the diagram's own text; which drawings a type fits mirrors the server's `_TYPE_DRAWINGS`. */

export interface DiagramTypeInfo {
  value: string;
  label: string;
  /** The first line of a new diagram of this type. */
  starter: string;
}

export const HOW_IT_WORKS: DiagramTypeInfo[] = [
  { value: "user-flow", label: "User flow", starter: "flowchart TD\n  A[Start] --> B[Done]" },
  { value: "auth-flow", label: "Auth flow", starter: "sequenceDiagram\n  User->>Server: Sign in" },
  { value: "logic-flow", label: "Logic flow", starter: "flowchart TD\n  A[Start] --> B[Done]" },
  { value: "architecture", label: "Architecture", starter: "flowchart TD\n  A[Client] --> B[Server]" },
  { value: "data-model", label: "Data model", starter: "erDiagram\n  USER ||--o{ ORDER : places" },
];
export const THINKING: DiagramTypeInfo[] = [
  { value: "mind-map", label: "Mind map", starter: "mindmap\n  root((Topic))" },
  { value: "freeform", label: "Freeform", starter: "flowchart TD\n  A[Idea] --> B[Next]" },
];
export const DIAGRAM_TYPES: DiagramTypeInfo[] = [...HOW_IT_WORKS, ...THINKING];

const FITS: Record<string, string[]> = {
  "user-flow": ["flowchart", "journey"],
  "auth-flow": ["sequence", "flowchart", "state"],
  "logic-flow": ["flowchart", "state", "sequence"],
  architecture: ["flowchart", "architecture", "c4"],
  "data-model": ["er", "class"],
  "mind-map": ["mindmap"],
};

const TAG_LINE = /^\s*%%\s*type:\s*\S+\s*$/;
const KNOWN = new Set(DIAGRAM_TYPES.map((t) => t.value));

/** Index of the drawing's first line: skip blanks, comments, and a `---` settings block. */
function headerIndex(lines: string[]): number {
  let i = 0;
  while (i < lines.length && !lines[i].trim()) i += 1;
  if (i < lines.length && lines[i].trim() === "---") {
    i += 1;
    while (i < lines.length && lines[i].trim() !== "---") i += 1;
    i += 1;
  }
  while (i < lines.length) {
    const text = lines[i].trim();
    if (text && !text.startsWith("%%")) return i;
    i += 1;
  }
  return -1;
}

/** The drawing family of a block's text: its first line that is not blank, a comment, or
 *  inside a settings block. First words match the server (`graph;` is `graph`). */
export function drawingFamily(text: string, lang: string = "mermaid"): string {
  if (lang === "sketch") return "sketch";
  const lines = text.split("\n");
  const at = headerIndex(lines);
  const line = at < 0 ? "" : lines[at];
  const w = ((line.trim().split(/\s+/)[0] ?? "").replace(/[:;]+$/, "")).toLowerCase();
  if (w === "flowchart" || w === "graph") return "flowchart";
  if (w === "journey") return "journey";
  if (w === "sequencediagram") return "sequence";
  if (w.startsWith("statediagram")) return "state";
  if (w === "erdiagram") return "er";
  if (w.startsWith("classdiagram")) return "class";
  if (w.startsWith("architecture")) return "architecture";
  if (w.startsWith("c4")) return "c4";
  if (w === "mindmap") return "mindmap";
  return w;
}

/** Why `type` cannot be chosen for this drawing, or "" when it can. Freeform fits anything
 *  except a mind map, which the server always lists as mind-map. */
export function typeRefusal(type: string, family: string): string {
  const label = DIAGRAM_TYPES.find((t) => t.value === type)?.label ?? type;
  if (family === "mindmap") {
    if (type === "mind-map") return "";
    return `${label} cannot be drawn as a mindmap diagram; a mind map is always Mind map.`;
  }
  if (type === "freeform") return "";
  const ok = FITS[type] ?? [];
  if (family === "sketch") return `${label} needs a typed drawing; a sketch is always Freeform.`;
  if (ok.includes(family)) return "";
  return `${label} cannot be drawn as ${/^[aeiou]/.test(family) ? "an" : "a"} ${family || "this"} diagram; it needs ${ok.join(", ")}.`;
}

/** The type tag a block's text carries; no tag reads as freeform. */
export function tagOf(text: string): string {
  const m = text.match(/^\s*%%\s*type:\s*(\S+)\s*$/m);
  return m ? m[1] : "freeform";
}

/** The type the Diagrams tab lists this block under (server `_listed_type`): a mind map is
 *  mind-map whatever its tag, a sketch is freeform, and an unknown tag is freeform. */
export function listedType(text: string, lang: string = "mermaid"): string {
  const family = drawingFamily(text, lang);
  if (family === "mindmap") return "mind-map";
  if (family === "sketch") return "freeform";
  const tag = tagOf(text);
  return KNOWN.has(tag) ? tag : "freeform";
}

/** `text` with its type tag set to `type`: an existing tag line is replaced, else one is added
 *  after the drawing's first line. Nothing else changes. */
export function withTag(text: string, type: string): string {
  const lines = text.split("\n");
  const at = lines.findIndex((l) => TAG_LINE.test(l));
  if (at >= 0) {
    lines[at] = lines[at].replace(/type:\s*\S+/, `type: ${type}`);
    return lines.join("\n");
  }
  const first = headerIndex(lines);
  lines.splice(first < 0 ? 0 : first + 1, 0, `  %% type: ${type}`);
  return lines.join("\n");
}

/** The text of a brand-new diagram of `type`: its starter drawing, tagged. */
export function newDiagramBody(type: string, title: string): string {
  const info = DIAGRAM_TYPES.find((t) => t.value === type) ?? DIAGRAM_TYPES[DIAGRAM_TYPES.length - 1];
  return `# ${title}\n\n\`\`\`mermaid\n${withTag(info.starter, info.value)}\n\`\`\`\n`;
}

export function slugOf(title: string): string {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "") || "diagram";
}
