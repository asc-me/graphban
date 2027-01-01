import * as React from "react";

import { BoardReader } from "@/features/canvas/BoardReader";
import { moveNote } from "@/lib/canvas";
import { cn } from "@/lib/cn";
import { useSpecStackIds } from "@/lib/queries";
import { DiagramBaselineRefusal } from "@/lib/diagram-baseline";
import { Markdown, parseSketch, serialiseSketch } from "@/lib/markdown";
import { addStackLink, boxIds } from "@/lib/diagram-edit";

/** A fenced diagram in a document body. Offsets cover the fence's inner text only,
 *  so a replacement leaves every other byte of the body as it was. */
export interface DiagramBlock {
  index: number;
  lang: "mermaid" | "sketch";
  text: string;
  innerStart: number;
  innerEnd: number;
}

const DIAGRAM_LANG = new Set(["mermaid", "sketch"]);

function fenceLang(line: string): string {
  return (line.slice(3).trim().split(/\s+/)[0] ?? "").toLowerCase();
}

/** Diagram fences in `body`, in order. Same fence rule as `Markdown`: a line that
 *  starts with ``` opens, and the next such line closes. An unclosed fence is not
 *  a block that can be opened. A ```ts fence is skipped, not offered as a diagram. */
export function diagramBlocks(body: string): DiagramBlock[] {
  const blocks: DiagramBlock[] = [];
  let i = 0;
  while (i < body.length) {
    const nl = body.indexOf("\n", i);
    const lineEnd = nl === -1 ? body.length : nl;
    const line = body.slice(i, lineEnd);
    if (!line.startsWith("```")) {
      i = nl === -1 ? body.length : nl + 1;
      continue;
    }
    if (nl === -1) break;
    const lang = fenceLang(line);
    const innerStart = nl + 1;
    let j = innerStart;
    let closerAt = -1;
    while (j <= body.length) {
      const nl2 = body.indexOf("\n", j);
      const stop = nl2 === -1 ? body.length : nl2;
      if (body.slice(j, stop).startsWith("```")) {
        closerAt = j;
        break;
      }
      if (nl2 === -1) break;
      j = nl2 + 1;
    }
    if (closerAt === -1) break;
    if (DIAGRAM_LANG.has(lang)) {
      const empty = closerAt <= innerStart;
      blocks.push({
        index: blocks.length,
        lang: lang as DiagramBlock["lang"],
        text: empty ? "" : body.slice(innerStart, closerAt - 1),
        innerStart,
        innerEnd: empty ? innerStart : closerAt - 1,
      });
    }
    const closerNl = body.indexOf("\n", closerAt);
    i = closerNl === -1 ? body.length : closerNl + 1;
  }
  return blocks;
}

/** Splice `text` into diagram `index`. An index that is not there returns `body`.
 *  An empty fence has innerEnd === innerStart, so the closer is the next character.
 *  A non-empty splice then needs a trailing newline, or the closer no longer starts
 *  a line, the fence is unclosed, and the editor drops the rest of the document. */
/** The diagram fences in document order. Prose edits leave this alone; a diagram edit does not. */
export function diagramFenceSignature(body: string): string {
  return diagramBlocks(body).map((block) => `${block.lang}\n${block.text}`).join("\n\n");
}

export function replaceDiagramText(body: string, index: number, text: string): string {
  const block = diagramBlocks(body)[index];
  if (!block) return body;
  const inserted = block.innerStart === block.innerEnd && text !== "" ? `${text}\n` : text;
  return body.slice(0, block.innerStart) + inserted + body.slice(block.innerEnd);
}

function openLabel(block: DiagramBlock, blocks: DiagramBlock[]): string {
  const same = blocks.filter((b) => b.lang === block.lang);
  const n = same.findIndex((b) => b.index === block.index) + 1;
  return same.length > 1 ? `Open ${block.lang} ${n}` : `Open ${block.lang}`;
}

function parseError(err: unknown): string {
  let detail = "";
  if (typeof err === "string") detail = err.trim();
  else if (err && typeof err === "object") {
    const o = err as { str?: unknown; message?: unknown };
    if (typeof o.str === "string") detail = o.str.trim();
    else if (typeof o.message === "string") detail = o.message.trim();
  }
  if (!detail) return "did not render: the diagram could not be parsed";
  if (/did not render/i.test(detail)) return detail;
  return `did not render: ${detail}`;
}

function DiagramParseError({ reason, source }: { reason: string; source: string }) {
  return (
    <figure data-testid="diagram-parse-error" className="rounded-lg border border-line-2 bg-surface-2 p-3">
      <figcaption className="mb-2 text-[13px] text-fg-2">{reason}</figcaption>
      <pre data-testid="diagram-error-source" className="overflow-x-auto font-mono text-[12px] text-muted">
        {source}
      </pre>
    </figure>
  );
}

/** Mermaid's shared renderer drops the parser's reason and shows the source alone.
 *  This pane is where the text is being edited, so the reason has to sit in the preview. */
function MermaidTextPreview({ text }: { text: string }) {
  const reactId = React.useId();
  const seq = React.useRef(0);
  const [svg, setSvg] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    let cancelled = false;
    const n = ++seq.current;
    const id = `gb-mmd-edit-${reactId.replace(/[^A-Za-z0-9_-]/g, "")}-${n}`;
    setSvg(null);
    setError(null);
    (async () => {
      try {
        const { default: mermaid } = await import("mermaid");
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict", deterministic: true });
        const { svg: out } = await mermaid.render(id, text);
        if (cancelled) return;
        if (!out.includes("<svg")) {
          setError("did not render: the diagram produced no drawing");
          return;
        }
        setSvg(out);
      } catch (err) {
        document.getElementById(id)?.remove();
        if (!cancelled) setError(parseError(err));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [text, reactId]);

  if (error) return <DiagramParseError reason={error} source={text} />;
  if (!svg) {
    return (
      <p data-testid="diagram-drawing" className="text-[13px] text-muted">
        Drawing diagram…
      </p>
    );
  }
  return (
    <div
      data-testid="mermaid-diagram"
      className="overflow-x-auto"
      // mermaid.render returns an SVG document. strict mode has refused HTML labels and click handlers.
      dangerouslySetInnerHTML={{ __html: svg }}
    />
  );
}

function DiagramPreview({
  lang,
  text,
  onSketchText,
}: {
  lang: DiagramBlock["lang"];
  text: string;
  /** Present when the sketch may be written: a note dragged on the board splices its
   *  new position into the text being edited (GRPH-3256). Absent: the reader alone. */
  onSketchText?: (text: string) => void;
}) {
  if (lang === "sketch") {
    const parsed = parseSketch(text);
    if (!parsed.ok) return <DiagramParseError reason={parsed.reason} source={text} />;
    if (onSketchText) {
      return (
        <BoardReader
          scene={parsed.scene}
          onMove={(id, x, y) => onSketchText(serialiseSketch(moveNote(parsed.scene, id, x, y)))}
        />
      );
    }
    return <Markdown source={"```sketch\n" + text + "\n```"} />;
  }
  return <MermaidTextPreview text={text} />;
}

/** Offers the project's Stack ids for one box. Writes a `%% stack` line only when a person
 *  picks both the box and the id: nothing is linked by name (GRPH-3460). */
function StackLinkPicker({ projectId, text, onText }: { projectId: string; text: string; onText: (t: string) => void }) {
  const { data } = useSpecStackIds(projectId);
  const [box, setBox] = React.useState("");
  const [link, setLink] = React.useState("");
  const ids = data?.ids ?? [];
  const boxes = boxIds(text);
  if (ids.length === 0 || boxes.length === 0) return null;
  return (
    <div data-testid="stack-link-picker" className="flex flex-none items-center gap-2 px-5 py-2 text-[12px] text-muted">
      <span>Link a box to the Stack map</span>
      <select aria-label="Box" value={box} onChange={(e) => setBox(e.target.value)} className="rounded border border-control bg-surface-2 px-1 py-0.5">
        <option value="">box…</option>
        {boxes.map((b) => <option key={b} value={b}>{b}</option>)}
      </select>
      <select aria-label="Stack id" value={link} onChange={(e) => setLink(e.target.value)} className="rounded border border-control bg-surface-2 px-1 py-0.5">
        <option value="">Stack id…</option>
        {ids.map((i) => <option key={i.id} value={i.link}>{i.label} ({i.id})</option>)}
      </select>
      <button
        type="button"
        disabled={!box || !link}
        data-testid="stack-link-add"
        onClick={() => { onText(addStackLink(text, box, link)); setBox(""); setLink(""); }}
        className="rounded-lg border border-control bg-surface-2 px-2 py-0.5 text-fg-2 disabled:opacity-50"
      >
        Add link
      </button>
    </div>
  );
}

function DiagramTextEditor({
  block,
  readOnly,
  inset,
  onText,
  onClose,
  diagramLocked,
  projectId,
}: {
  projectId?: string;
  block: DiagramBlock;
  readOnly?: boolean;
  inset?: boolean;
  onText: (text: string) => void;
  onClose: () => void;
  diagramLocked?: { prdId: string };
}) {
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="diagram-text-editor">
      {diagramLocked && (
        <div className={cn("flex-none", inset ? "" : "px-5")}>
          <DiagramBaselineRefusal prdId={diagramLocked.prdId} />
        </div>
      )}
      <div className={cn("flex flex-none items-center gap-2 py-2", inset ? "" : "border-b border-line px-5")}>
        <button
          type="button"
          onClick={onClose}
          data-testid="diagram-close"
          className="rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-fg-2 hover:border-control-hover"
        >
          Close diagram
        </button>
        <span className="text-[12px] text-muted">
          {block.lang} text beside its preview. The preview redraws as the text changes. Save still writes the whole document.
        </span>
      </div>
      {projectId && block.lang === "mermaid" && !readOnly && !diagramLocked && (
        <StackLinkPicker projectId={projectId} text={block.text} onText={onText} />
      )}
      <div className={cn("grid min-h-0 flex-1 grid-cols-2", inset && "min-h-[50vh]")}>
        <textarea
          value={block.text}
          readOnly={readOnly}
          aria-label="Diagram source"
          data-testid="diagram-source"
          spellCheck={false}
          onChange={(e) => onText(e.target.value)}
          className={cn(
            "min-h-0 resize-none border-r border-control bg-surface/40 p-5 font-mono text-body leading-relaxed text-fg-2 outline-none",
            readOnly && "cursor-default text-muted",
          )}
        />
        <div className="min-h-0 overflow-y-auto p-5" data-testid="diagram-preview" aria-label="Diagram preview">
          <DiagramPreview
            lang={block.lang}
            text={block.text}
            onSketchText={readOnly || diagramLocked ? undefined : onText}
          />
        </div>
      </div>
    </div>
  );
}

/** Opens one diagram fence from a document editor. While none is open, `children` is the
 *  editor the caller already had. An edit replaces that fence's text and nothing else;
 *  the caller saves the body the way it already does. */
export function DiagramTextSlot({
  body,
  onBody,
  readOnly,
  inset,
  diagramLocked,
  projectId,
  children,
}: {
  /** With a project, an open mermaid diagram offers that project's Stack ids (GRPH-3460). */
  projectId?: string;
  body: string;
  onBody: (body: string) => void;
  readOnly?: boolean;
  /** Set when the slot sits inside a padded, scrolling document rather than the PRD split. */
  inset?: boolean;
  /** An approved PRD: opening a diagram as text names the rebaseline action and does not write. */
  diagramLocked?: { prdId: string };
  children: React.ReactNode;
}) {
  const blocks = diagramBlocks(body);
  const [openIndex, setOpenIndex] = React.useState<number | null>(null);
  const open = openIndex != null ? blocks[openIndex] : undefined;

  React.useEffect(() => {
    if (openIndex != null && !diagramBlocks(body)[openIndex]) setOpenIndex(null);
  }, [body, openIndex]);

  return (
    <div className={cn("flex min-h-0 flex-1 flex-col", inset && "min-h-[60vh]")}>
      {blocks.length > 0 && (
        <div
          data-testid="diagram-open-bar"
          className={cn(
            "flex flex-none flex-wrap items-center gap-2",
            inset ? "mb-2" : "border-b border-line px-5 py-2",
          )}
        >
          <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Diagrams</span>
          {blocks.map((b) => (
            <button
              key={b.index}
              type="button"
              data-testid="open-diagram"
              data-diagram-index={b.index}
              data-diagram-lang={b.lang}
              onClick={() => setOpenIndex(b.index)}
              className={cn(
                "rounded-lg border px-2.5 py-1 text-[11.5px]",
                openIndex === b.index
                  ? "border-accent/30 bg-accent/10 text-accent"
                  : "border-control bg-surface-2 text-fg-2 hover:border-control-hover",
              )}
            >
              {openLabel(b, blocks)}
            </button>
          ))}
        </div>
      )}
      {open ? (
        <DiagramTextEditor
          block={open}
          readOnly={readOnly}
          inset={inset}
          diagramLocked={diagramLocked}
          projectId={projectId}
          onText={(text) => {
            if (readOnly || diagramLocked) return;
            onBody(replaceDiagramText(body, open.index, text));
          }}
          onClose={() => setOpenIndex(null)}
        />
      ) : (
        children
      )}
    </div>
  );
}
