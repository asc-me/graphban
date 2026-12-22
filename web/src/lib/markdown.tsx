import * as React from "react";

/** Markdown renderer for PRD bodies, spec documents and item descriptions.
 *  Supports: # ## ### headings, - lists, 1. ordered lists, ``` code fences,
 *  ```mermaid diagrams, ```sketch scenes, `inline code`, **bold**, *italic*, --- rules,
 *  and paragraphs. HTML comments (`<!-- framing -->`) outside code fences are dropped,
 *  as a markdown renderer would.
 *  A ```sketch fence is a freeform scene — shapes and arrows — drawn as SVG this module
 *  generates. The scene text is what is stored; raw SVG is not editable by those fields and
 *  is not safe to render as-is. A scene that does not parse is the source plus the reason,
 *  never a blank drawing. A ```mermaid fence is drawn by mermaid in strict security
 *  mode, and only when a fence is on the page. One that does not parse, is empty,
 *  or whose renderer fails to load shows its source and the reason — never a blank
 *  diagram. React escapes text. */

const ORDERED = /^\s*\d+[.)]\s+/;
const BULLET = /^[-*]\s+/;
const CODE_FENCE =
  "my-3 overflow-x-auto rounded-lg border border-line-2 bg-surface-2 p-3 font-mono text-[12px] text-fg-2";

/** Drop `<!-- … -->` comments (single- or multi-line) everywhere except inside ``` fences.
 *  A line left empty by the removal becomes blank, so it separates blocks like any blank line. */
export function stripComments(source: string): string {
  const out: string[] = [];
  let seg: string[] = [];
  const flush = () => {
    if (seg.length) out.push(seg.join("\n").replace(/<!--[\s\S]*?-->/g, ""));
    seg = [];
  };
  let fenced = false;
  for (const line of source.split("\n")) {
    if (line.startsWith("```")) {
      if (!fenced) flush();
      fenced = !fenced;
      out.push(line);
      continue;
    }
    if (fenced) out.push(line);
    else seg.push(line);
  }
  flush();
  return out.join("\n");
}

export const SHAPE_KINDS = ["rectangle", "ellipse", "diamond", "text", "freehand"] as const;
export type ShapeKind = (typeof SHAPE_KINDS)[number];

const SHAPE_KIND_SET: ReadonlySet<string> = new Set(SHAPE_KINDS);

export type SketchStyle =
  | null
  | boolean
  | number
  | string
  | SketchStyle[]
  | { [key: string]: SketchStyle };

export interface SketchShape {
  id: string;
  kind: ShapeKind;
  x: number;
  y: number;
  w: number;
  h: number;
  label: string;
  style: SketchStyle;
}

export interface SketchArrow {
  from: string;
  to: string;
  label?: string;
}

export interface SketchScene {
  shapes: SketchShape[];
  arrows: SketchArrow[];
}

export type SketchParse = { ok: true; scene: SketchScene } | { ok: false; reason: string };

function isShapeKind(value: unknown): value is ShapeKind {
  return typeof value === "string" && SHAPE_KIND_SET.has(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function finiteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function fail(detail: string): SketchParse {
  return { ok: false, reason: `did not render: ${detail}` };
}

function endpoint(which: "from" | "to", value: unknown, ids: ReadonlySet<string>): string | null {
  if (typeof value === "string" && ids.has(value)) return null;
  const shown = typeof value === "string" ? `"${value}"` : String(value);
  return `arrow ${which} ${shown} is not a shape id`;
}

/** Parse a sketch fence body. `reason` is the line a reader sees when it cannot be drawn. */
export function parseSketch(source: string): SketchParse {
  if (source.trim() === "") return fail("the sketch is empty");
  let value: unknown;
  try {
    value = JSON.parse(source);
  } catch {
    return fail("the sketch is not valid JSON");
  }
  if (!isRecord(value)) return fail("the sketch is not a scene object");
  if (!("shapes" in value) || !Array.isArray(value.shapes)) return fail("missing shapes");
  if (!("arrows" in value) || !Array.isArray(value.arrows)) return fail("missing arrows");

  const shapes: SketchShape[] = [];
  const ids = new Set<string>();
  for (const raw of value.shapes) {
    if (!isRecord(raw)) return fail("a shape is not an object");
    if (typeof raw.id !== "string" || raw.id === "") return fail("a shape is missing id");
    if (!isShapeKind(raw.kind)) {
      return fail(`shape "${raw.id}" has unknown kind "${String(raw.kind)}"`);
    }
    if (!finiteNumber(raw.x) || !finiteNumber(raw.y) || !finiteNumber(raw.w) || !finiteNumber(raw.h)) {
      return fail(`shape "${raw.id}" has a non-numeric x, y, w or h`);
    }
    if (typeof raw.label !== "string") return fail(`shape "${raw.id}" is missing label`);
    if (!("style" in raw)) return fail(`shape "${raw.id}" is missing style`);
    if (ids.has(raw.id)) return fail(`duplicate shape id "${raw.id}"`);
    ids.add(raw.id);
    shapes.push({
      id: raw.id,
      kind: raw.kind,
      x: raw.x,
      y: raw.y,
      w: raw.w,
      h: raw.h,
      label: raw.label,
      style: raw.style as SketchStyle,
    });
  }

  const arrows: SketchArrow[] = [];
  for (const raw of value.arrows) {
    if (!isRecord(raw)) return fail("an arrow is not an object");
    const fromProblem = endpoint("from", raw.from, ids);
    if (fromProblem) return fail(fromProblem);
    const toProblem = endpoint("to", raw.to, ids);
    if (toProblem) return fail(toProblem);
    if ("label" in raw && raw.label !== undefined) {
      if (typeof raw.label !== "string") return fail("an arrow label is not text");
      arrows.push({ from: raw.from as string, to: raw.to as string, label: raw.label });
    } else {
      arrows.push({ from: raw.from as string, to: raw.to as string });
    }
  }
  return { ok: true, scene: { shapes, arrows } };
}

/** Canonical scene text. Key order is the format, so a parsed scene serialises identically. */
export function serialiseSketch(scene: SketchScene): string {
  const shapes = scene.shapes.map((s) => ({
    id: s.id,
    kind: s.kind,
    x: s.x,
    y: s.y,
    w: s.w,
    h: s.h,
    label: s.label,
    style: s.style,
  }));
  const arrows = scene.arrows.map((a) =>
    a.label === undefined ? { from: a.from, to: a.to } : { from: a.from, to: a.to, label: a.label },
  );
  return JSON.stringify({ shapes, arrows }, null, 2);
}

function inline(text: string, keyBase: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const re = /(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let i = 0;
  while ((m = re.exec(text))) {
    if (m.index > last) nodes.push(text.slice(last, m.index));
    const tok = m[0];
    const key = `${keyBase}-${i++}`;
    if (tok.startsWith("**")) nodes.push(<strong key={key}>{tok.slice(2, -2)}</strong>);
    else if (tok.startsWith("`"))
      nodes.push(
        <code key={key} className="rounded bg-surface-4 px-1 py-0.5 font-mono text-[12px] text-accent">
          {tok.slice(1, -1)}
        </code>,
      );
    else nodes.push(<em key={key}>{tok.slice(1, -1)}</em>);
    last = m.index + tok.length;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

function centerOf(shape: SketchShape): { x: number; y: number } {
  return { x: shape.x + shape.w / 2, y: shape.y + shape.h / 2 };
}

/** Where the segment from this shape's center toward `toward` crosses its box. */
function borderToward(shape: SketchShape, toward: { x: number; y: number }): { x: number; y: number } {
  const c = centerOf(shape);
  const vx = toward.x - c.x;
  const vy = toward.y - c.y;
  if (vx === 0 && vy === 0) return c;
  const hx = Math.abs(shape.w) / 2;
  const hy = Math.abs(shape.h) / 2;
  const sx = vx === 0 ? Number.POSITIVE_INFINITY : hx / Math.abs(vx);
  const sy = vy === 0 ? Number.POSITIVE_INFINITY : hy / Math.abs(vy);
  const t = Math.min(sx, sy);
  return { x: c.x + vx * t, y: c.y + vy * t };
}

function ShapeGlyph({ shape }: { shape: SketchShape }) {
  const { x, y, w, h, kind, label } = shape;
  const labelNode =
    label === "" ? null : (
      <text
        x={x + w / 2}
        y={y + h / 2}
        textAnchor="middle"
        dominantBaseline="middle"
        fontSize={12}
        className="fill-fg font-sans"
      >
        {label}
      </text>
    );
  const ink = "fill-surface-3 stroke-fg-2";
  if (kind === "ellipse") {
    return (
      <g data-kind={kind} data-shape-id={shape.id}>
        <ellipse
          cx={x + w / 2}
          cy={y + h / 2}
          rx={Math.abs(w) / 2}
          ry={Math.abs(h) / 2}
          className={ink}
          strokeWidth={1.5}
        />
        {labelNode}
      </g>
    );
  }
  if (kind === "diamond") {
    const cx = x + w / 2;
    const cy = y + h / 2;
    const points = `${cx},${y} ${x + w},${cy} ${cx},${y + h} ${x},${cy}`;
    return (
      <g data-kind={kind} data-shape-id={shape.id}>
        <polygon points={points} className={ink} strokeWidth={1.5} />
        {labelNode}
      </g>
    );
  }
  if (kind === "text") {
    return (
      <g data-kind={kind} data-shape-id={shape.id}>
        {labelNode}
      </g>
    );
  }
  if (kind === "freehand") {
    const d = [
      `M ${x + w * 0.08} ${y + h * 0.72}`,
      `Q ${x + w * 0.28} ${y + h * 0.12}, ${x + w * 0.52} ${y + h * 0.58}`,
      `T ${x + w * 0.92} ${y + h * 0.28}`,
    ].join(" ");
    return (
      <g data-kind={kind} data-shape-id={shape.id}>
        <path d={d} fill="none" className="stroke-fg-2" strokeWidth={1.5} />
        {labelNode}
      </g>
    );
  }
  return (
    <g data-kind={kind} data-shape-id={shape.id}>
      <rect x={x} y={y} width={w} height={h} className={ink} strokeWidth={1.5} />
      {labelNode}
    </g>
  );
}

function SketchDrawing({ scene }: { scene: SketchScene }) {
  const pad = 16;
  let minX = 0;
  let minY = 0;
  let maxX = 32;
  let maxY = 32;
  if (scene.shapes.length) {
    minX = Infinity;
    minY = Infinity;
    maxX = -Infinity;
    maxY = -Infinity;
    for (const s of scene.shapes) {
      minX = Math.min(minX, s.x, s.x + s.w);
      minY = Math.min(minY, s.y, s.y + s.h);
      maxX = Math.max(maxX, s.x, s.x + s.w);
      maxY = Math.max(maxY, s.y, s.y + s.h);
    }
  }
  const vbX = minX - pad;
  const vbY = minY - pad;
  const vbW = Math.max(1, maxX - minX + pad * 2);
  const vbH = Math.max(1, maxY - minY + pad * 2);
  const markerId = `sketch-arrow-${React.useId().replace(/:/g, "")}`;
  const byId = new Map(scene.shapes.map((s) => [s.id, s]));
  const caption = scene.shapes.map((s) => s.label || s.kind).join(", ") || "empty sketch";

  return (
    <figure data-testid="sketch-drawing" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <svg
        data-testid="sketch-diagram"
        role="img"
        aria-label={`Sketch: ${caption}`}
        viewBox={`${vbX} ${vbY} ${vbW} ${vbH}`}
        style={{ aspectRatio: `${vbW} / ${vbH}`, width: "100%", height: "auto" }}
      >
        <defs>
          <marker
            id={markerId}
            markerWidth="8"
            markerHeight="8"
            refX="7"
            refY="4"
            orient="auto"
            markerUnits="userSpaceOnUse"
          >
            <path d="M 0 0 L 8 4 L 0 8 z" className="fill-fg-2" />
          </marker>
        </defs>
        {scene.shapes.map((s) => (
          <ShapeGlyph key={s.id} shape={s} />
        ))}
        {scene.arrows.map((a, i) => {
          const from = byId.get(a.from);
          const to = byId.get(a.to);
          if (!from || !to) return null;
          const start = borderToward(from, centerOf(to));
          const end = borderToward(to, centerOf(from));
          const mx = (start.x + end.x) / 2;
          const my = (start.y + end.y) / 2;
          return (
            <g key={`${a.from}-${a.to}-${i}`} data-testid="sketch-arrow">
              <line
                x1={start.x}
                y1={start.y}
                x2={end.x}
                y2={end.y}
                className="stroke-fg-2"
                strokeWidth={1.5}
                markerEnd={`url(#${markerId})`}
              />
              {a.label ? (
                <text x={mx} y={my - 6} textAnchor="middle" fontSize={11} className="fill-muted font-sans">
                  {a.label}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>
    </figure>
  );
}

function SketchUnrendered({ source, reason }: { source: string; reason: string }) {
  return (
    <figure data-testid="sketch-unrendered" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <figcaption data-testid="sketch-reason" className="mb-2 text-[13px] text-fg-2">
        {reason}
      </figcaption>
      <pre data-testid="sketch-source" className="overflow-x-auto font-mono text-[12px] text-muted">
        {source}
      </pre>
    </figure>
  );
}

function fenceLang(open: string): string {
  return (open.slice(3).trim().split(/\s+/)[0] ?? "").toLowerCase();
}

function CodeFence({ text }: { text: string }) {
  return <pre className={CODE_FENCE}>{text}</pre>;
}

function MermaidUnrendered({ source, reason }: { source: string; reason: string }) {
  return (
    <figure data-testid="mermaid-unrendered" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      <figcaption data-testid="mermaid-reason" className="mb-2 text-[13px] text-fg-2">
        {reason}
      </figcaption>
      <pre data-testid="mermaid-source" className="overflow-x-auto font-mono text-[12px] text-muted">
        {source}
      </pre>
    </figure>
  );
}

function MermaidDiagram({ source }: { source: string }) {
  const reactId = React.useId();
  const seq = React.useRef(0);
  const [svg, setSvg] = React.useState<string | null>(null);
  const [failure, setFailure] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (source.trim() === "") return;
    let cancelled = false;
    const n = ++seq.current;
    const id = `gb-mmd-${reactId.replace(/[^A-Za-z0-9_-]/g, "")}-${n}`;
    setSvg(null);
    setFailure(null);
    (async () => {
      let mermaid: typeof import("mermaid").default;
      try {
        // A dynamic import keeps mermaid out of the main bundle until a fence is on the page.
        ({ default: mermaid } = await import("mermaid"));
      } catch {
        if (!cancelled) setFailure("did not render: the diagram renderer failed to load");
        return;
      }
      if (cancelled) return;
      if (!mermaid || typeof mermaid.render !== "function") {
        setFailure("did not render: the diagram renderer failed to load");
        return;
      }
      try {
        // strict: no HTML labels, no click callbacks, no script. Diagram text cannot turn this off.
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true });
        const { svg: out } = await mermaid.render(id, source);
        if (cancelled) return;
        if (!out.includes("<svg")) {
          setFailure("did not render: the diagram renderer returned no drawing");
          return;
        }
        setSvg(out);
      } catch (err) {
        if (cancelled) return;
        const message = err instanceof Error && err.message ? err.message : String(err);
        setFailure(`did not render: ${message}`);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [source, reactId]);

  if (source.trim() === "") {
    return <MermaidUnrendered source={source} reason="did not render: the diagram is empty" />;
  }
  if (failure) return <MermaidUnrendered source={source} reason={failure} />;
  if (!svg) {
    return (
      <p data-testid="mermaid-pending" className="my-3 text-[13px] text-muted">
        Drawing diagram…
      </p>
    );
  }
  return (
    <div
      data-testid="mermaid-diagram"
      className="my-3 overflow-x-auto"
      // mermaid.render returns an SVG document. strict mode has refused HTML labels, click handlers and script.
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

export function Markdown({ source }: { source: string }) {
  const lines = stripComments(source).split("\n");
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let key = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (line.startsWith("```")) {
      const lang = fenceLang(line);
      const buf: string[] = [];
      i++;
      while (i < lines.length && !lines[i].startsWith("```")) buf.push(lines[i++]);
      i++; // closing fence
      const body = buf.join("\n");
      if (lang === "mermaid") {
        blocks.push(<MermaidDiagram key={key++} source={body} />);
        continue;
      }
      if (lang === "sketch") {
        const parsed = parseSketch(body);
        blocks.push(
          parsed.ok ? (
            <SketchDrawing key={key++} scene={parsed.scene} />
          ) : (
            <SketchUnrendered key={key++} source={body} reason={parsed.reason} />
          ),
        );
        continue;
      }
      blocks.push(<CodeFence key={key++} text={body} />);
      continue;
    }

    const h = /^(#{1,3})\s+(.*)$/.exec(line);
    if (h) {
      const level = h[1].length;
      const cls =
        level === 1
          ? "mt-4 mb-2 text-[19px] font-bold tracking-tight"
          : level === 2
            ? "mt-4 mb-1.5 text-[15px] font-semibold text-fg"
            : "mt-3 mb-1 text-[13px] font-semibold text-muted-2";
      const content = inline(h[2], `h${key}`);
      blocks.push(React.createElement(`h${level}`, { key: key++, className: cls }, content));
      i++;
      continue;
    }

    if (line.trim() === "---") {
      blocks.push(<hr key={key++} className="my-4 border-line-2" />);
      i++;
      continue;
    }

    if (ORDERED.test(line)) {
      const items: string[] = [];
      const start = Number(/\d+/.exec(line)![0]);
      while (i < lines.length && ORDERED.test(lines[i])) {
        items.push(lines[i].replace(ORDERED, ""));
        i++;
      }
      blocks.push(
        <ol
          key={key++}
          start={start === 1 ? undefined : start}
          className="my-2 list-decimal space-y-1 pl-5 text-[13px] text-fg-2"
        >
          {items.map((it, idx) => (
            <li key={idx}>{inline(it, `ol${key}-${idx}`)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    if (BULLET.test(line)) {
      const items: string[] = [];
      while (i < lines.length && BULLET.test(lines[i])) {
        items.push(lines[i].replace(BULLET, ""));
        i++;
      }
      blocks.push(
        <ul key={key++} className="my-2 list-disc space-y-1 pl-5 text-[13px] text-fg-2">
          {items.map((it, idx) => (
            <li key={idx}>{inline(it, `li${key}-${idx}`)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    if (line.trim() === "") {
      i++;
      continue;
    }

    // Paragraph: gather consecutive plain lines.
    const buf: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^(#{1,3}\s|[-*]\s|```)/.test(lines[i]) &&
      !ORDERED.test(lines[i])
    ) {
      buf.push(lines[i++]);
    }
    blocks.push(
      <p key={key++} className="my-2 text-[13px] leading-relaxed text-fg-2">
        {inline(buf.join(" "), `p${key}`)}
      </p>,
    );
  }

  return <div>{blocks}</div>;
}
