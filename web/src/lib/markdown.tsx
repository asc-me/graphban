import * as React from "react";

/** Markdown renderer for PRD bodies, spec documents and item descriptions.
 *  Supports: # ## ### headings, - lists, 1. ordered lists, ``` code fences,
 *  ```mermaid diagrams, ```sketch scenes, `inline code`, **bold**, *italic*, --- rules,
 *  and paragraphs. HTML comments (`<!-- framing -->`) outside code fences are dropped,
 *  as a markdown renderer would. React escapes all text. */

const ORDERED = /^\s*\d+[.)]\s+/;
const BULLET = /^[-*]\s+/;
const CODE_FENCE =
  "my-3 overflow-x-auto rounded-lg border border-line-2 bg-surface-2 p-3 font-mono text-[12px] text-fg-2";

const SKETCH_KINDS = new Set(["rectangle", "ellipse", "diamond", "text", "freehand"]);

type SketchShape = {
  id: string;
  kind: string;
  x: number;
  y: number;
  w: number;
  h: number;
  label: string;
};

type SketchArrow = { from: string; to: string; label?: string };

type SketchScene = { shapes: SketchShape[]; arrows: SketchArrow[] };

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

/** A sketch fence is a scene, or null when the text is not one. Null stays the fence text. */
function parseSketch(source: string): SketchScene | null {
  let data: unknown;
  try {
    data = JSON.parse(source);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const rec = data as { shapes?: unknown; arrows?: unknown };
  if (!Array.isArray(rec.shapes)) return null;
  const shapes: SketchShape[] = [];
  for (const raw of rec.shapes) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    const s = raw as Record<string, unknown>;
    const x = num(s.x);
    const y = num(s.y);
    const w = num(s.w);
    const h = num(s.h);
    if (typeof s.id !== "string" || s.id === "") return null;
    if (typeof s.kind !== "string" || !SKETCH_KINDS.has(s.kind)) return null;
    if (x === null || y === null || w === null || h === null) return null;
    shapes.push({
      id: s.id,
      kind: s.kind,
      x,
      y,
      w,
      h,
      label: typeof s.label === "string" ? s.label : "",
    });
  }
  if (new Set(shapes.map((s) => s.id)).size !== shapes.length) return null;
  const ids = new Set(shapes.map((s) => s.id));
  if (!Array.isArray(rec.arrows)) return null;
  const arrows: SketchArrow[] = [];
  for (const raw of rec.arrows) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
    const a = raw as Record<string, unknown>;
    if (typeof a.from !== "string" || typeof a.to !== "string") return null;
    if (!ids.has(a.from) || !ids.has(a.to)) return null;
    arrows.push({
      from: a.from,
      to: a.to,
      label: typeof a.label === "string" ? a.label : undefined,
    });
  }
  return { shapes, arrows };
}

function fenceLang(open: string): string {
  return (open.slice(3).trim().split(/\s+/)[0] ?? "").toLowerCase();
}

function CodeFence({ text }: { text: string }) {
  return <pre className={CODE_FENCE}>{text}</pre>;
}

function SketchShapeMark({ shape }: { shape: SketchShape }) {
  const s = shape;
  const label =
    s.kind !== "text" && s.label ? (
      <text
        x={s.x + s.w / 2}
        y={s.kind === "freehand" ? s.y - 4 : s.y + s.h / 2}
        textAnchor="middle"
        dominantBaseline={s.kind === "freehand" ? "auto" : "middle"}
        fill="currentColor"
        fontSize={12}
      >
        {s.label}
      </text>
    ) : null;
  const stroke = { fill: "none" as const, stroke: "currentColor", strokeWidth: 1.5 };
  if (s.kind === "rectangle") {
    return (
      <g>
        <rect x={s.x} y={s.y} width={Math.max(s.w, 0)} height={Math.max(s.h, 0)} rx={2} {...stroke} />
        {label}
      </g>
    );
  }
  if (s.kind === "ellipse") {
    return (
      <g>
        <ellipse cx={s.x + s.w / 2} cy={s.y + s.h / 2} rx={Math.abs(s.w) / 2} ry={Math.abs(s.h) / 2} {...stroke} />
        {label}
      </g>
    );
  }
  if (s.kind === "diamond") {
    const cx = s.x + s.w / 2;
    const cy = s.y + s.h / 2;
    return (
      <g>
        <polygon points={`${cx},${s.y} ${s.x + s.w},${cy} ${cx},${s.y + s.h} ${s.x},${cy}`} {...stroke} />
        {label}
      </g>
    );
  }
  if (s.kind === "text") {
    return (
      <text x={s.x} y={s.y + Math.max(s.h, 14)} fill="currentColor" fontSize={13}>
        {s.label}
      </text>
    );
  }
  // The scene stores a box, not a point list, so the stroke runs through that box.
  const d = `M ${s.x} ${s.y + s.h * 0.75} C ${s.x + s.w * 0.3} ${s.y}, ${s.x + s.w * 0.6} ${s.y + s.h}, ${s.x + s.w} ${s.y + s.h * 0.25}`;
  return (
    <g>
      <path d={d} fill="none" stroke="currentColor" strokeWidth={1.5} strokeLinecap="round" />
      {label}
    </g>
  );
}

function SketchDiagram({ scene }: { scene: SketchScene }) {
  const markerId = `gb-arrow-${React.useId().replace(/[^A-Za-z0-9_-]/g, "")}`;
  const pad = 24;
  let minX = 0;
  let minY = 0;
  let maxX = 1;
  let maxY = 1;
  if (scene.shapes.length) {
    minX = Infinity;
    minY = Infinity;
    maxX = -Infinity;
    maxY = -Infinity;
    for (const s of scene.shapes) {
      minX = Math.min(minX, s.x);
      minY = Math.min(minY, s.y - 16);
      maxX = Math.max(maxX, s.x + s.w);
      maxY = Math.max(maxY, s.y + s.h);
    }
  }
  const byId = new Map(scene.shapes.map((s) => [s.id, s]));
  return (
    <svg
      data-testid="sketch-diagram"
      role="img"
      aria-label="Sketch"
      viewBox={`${minX - pad} ${minY - pad} ${maxX - minX + pad * 2} ${maxY - minY + pad * 2}`}
      className="my-3 h-auto w-full text-fg-2"
    >
      <defs>
        <marker id={markerId} markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
          <path d="M0,0 L8,4 L0,8 Z" fill="currentColor" />
        </marker>
      </defs>
      {scene.arrows.map((a, i) => {
        const from = byId.get(a.from);
        const to = byId.get(a.to);
        if (!from || !to) return null;
        const x1 = from.x + from.w / 2;
        const y1 = from.y + from.h / 2;
        const x2 = to.x + to.w / 2;
        const y2 = to.y + to.h / 2;
        return (
          <g key={`${a.from}-${a.to}-${i}`}>
            <line
              x1={x1}
              y1={y1}
              x2={x2}
              y2={y2}
              stroke="currentColor"
              strokeWidth={1.5}
              markerEnd={`url(#${markerId})`}
            />
            {a.label ? (
              <text x={(x1 + x2) / 2} y={(y1 + y2) / 2 - 6} textAnchor="middle" fill="currentColor" fontSize={12}>
                {a.label}
              </text>
            ) : null}
          </g>
        );
      })}
      {scene.shapes.map((s) => (
        <SketchShapeMark key={s.id} shape={s} />
      ))}
    </svg>
  );
}

function MermaidDiagram({ source }: { source: string }) {
  const reactId = React.useId();
  const seq = React.useRef(0);
  const [svg, setSvg] = React.useState<string | null>(null);
  const [failed, setFailed] = React.useState(false);

  React.useEffect(() => {
    let cancelled = false;
    const n = ++seq.current;
    const id = `gb-mmd-${reactId.replace(/[^A-Za-z0-9_-]/g, "")}-${n}`;
    setSvg(null);
    setFailed(false);
    (async () => {
      try {
        // A dynamic import keeps mermaid out of the main bundle until a fence is on the page.
        const { default: mermaid } = await import("mermaid");
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true });
        const { svg: out } = await mermaid.render(id, source);
        if (cancelled) return;
        if (!out.includes("<svg")) {
          setFailed(true);
          return;
        }
        setSvg(out);
      } catch {
        if (!cancelled) setFailed(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [source, reactId]);

  if (failed) return <CodeFence text={source} />;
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
      // mermaid.render returns an SVG document. strict mode has refused HTML labels and click handlers.
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
};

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
      const text = buf.join("\n");
      if (lang === "mermaid") {
        blocks.push(<MermaidDiagram key={key++} source={text} />);
        continue;
      }
      if (lang === "sketch") {
        const scene = parseSketch(text);
        blocks.push(scene ? <SketchDiagram key={key++} scene={scene} /> : <CodeFence key={key++} text={text} />);
        continue;
      }
      blocks.push(<CodeFence key={key++} text={text} />);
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
