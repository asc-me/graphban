import * as React from "react";

import {
  canvasUnchanged,
  closedGroupOfStep,
  compareCanvas,
  connectionInFlow,
  drawnInFlow,
  flowIds,
  groupsAround,
  labelRect,
  type LabelRect,
  layoutScene,
  numbersOnDrawn,
  outlineOf,
  pathMeetingShapes,
  readCanvasDiagram,
  representative,
  SHAPE_WORDS,
  visibleScene,
  type CanvasChange,
  type CanvasDiagram,
  type CanvasLayout,
  type CanvasShape,
  type ChangedBox,
  type ChangedConnection,
  type LaidBox,
} from "@/lib/canvas";
import { useGraphFind } from "@/lib/graph/useGraphFind";
import { NODE_TAB_INDEX, useGraphKeyboard } from "@/lib/graph/useGraphKeyboard";
import {
  IDENTITY,
  MAX_ZOOM,
  panToShow,
  useGraphViewport,
  zoomAbout,
  type Viewport,
} from "@/lib/graph/useGraphViewport";
import {
  citationHref,
  splitLabel,
  type CitationToken,
  type CitationVerdict,
} from "@/lib/markdown";
import {
  canvasAddBox,
  canvasAddGroup,
  canvasConnect,
  canvasMoveToGroup,
  canvasRemoveBox,
  canvasRenameBox,
  DATA_CLASSES,
  LINK_AUTH,
  LINK_TRANSIT,
  infraStoreBoxes,
  linkLabelOf,
  linkLabelText,
  readSecurityLabels,
  setBoundary,
  setDataClasses,
  setLinkLabel,
} from "@/lib/diagram-edit";

const ZOOM_STEP = 1.25;
/** The keys that move focus from box to box. With Shift the arrows slide the view instead. */
const ARROWS = new Set(["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"]);
const ENDS = new Set(["Home", "End"]);
const FIND_ROWS = 8;

function findIds(diagram: CanvasDiagram | null): string[] {
  if (!diagram) return [];
  return [...Object.keys(diagram.boxes), ...Object.keys(diagram.groups)];
}

function findText(diagram: CanvasDiagram | null, id: string): string {
  const box = diagram?.boxes[id];
  const group = diagram?.groups[id];
  return `${id} ${box?.label ?? group?.label ?? ""}`;
}

/** True when a label draws a citation as a link. */
function hasLink(label: string): boolean {
  return splitLabel(label).some((part) => part.token);
}

/** A spec's address with the page to come back to. The query goes before the section. */
export function specHrefWithBack(href: string, from: string): string {
  const at = href.indexOf("#");
  const path = at < 0 ? href : href.slice(0, at);
  const section = at < 0 ? "" : href.slice(at);
  const join = path.includes("?") ? "&" : "?";
  return `${path}${join}from=${encodeURIComponent(from)}${section}`;
}

/** Where the browser goes when a reader follows a spec citation. A seam so tests can watch it. */
export const leave = { to: (url: string) => window.location.assign(url) };

/**
 * A spec citation opens the spec, and the spec can send the reader back here. The
 * link's address stays the spec's own, so opening it in a new tab leaves this page
 * where it is. A plain click leaves this page, so it carries the way back.
 */
export function openSpec(event: React.MouseEvent, token: CitationToken): void {
  if (token.kind !== "prd" && token.kind !== "doc") return;
  if (event.defaultPrevented || event.button !== 0) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const here = `${window.location.pathname}${window.location.search}${window.location.hash}`;
  leave.to(specHrefWithBack(citationHref(token), here));
}

const SHOW_COLORS = ["#2563eb", "#059669", "#d97706", "#7c3aed", "#db2777", "#0f766e"];

function colorOf(key: string): string {
  let n = 0;
  for (let i = 0; i < key.length; i++) n = (n * 33 + key.charCodeAt(i)) >>> 0;
  return SHOW_COLORS[n % SHOW_COLORS.length];
}

/** A box label is drawn at 12 units; below this scale it is under 11 CSS pixels tall. */
const READABLE_SCALE = 11 / 12;
const FRAME_MIN_H = 180;
const FRAME_MAX_H = 640;
/** The drawing area never takes more than this share of the window's height. */
const FRAME_MAX_VH = 0.7;

/**
 * How the laid-out map sits in the measured drawing area. The viewBox has the area's own
 * shape, so one viewBox unit is `base` CSS pixels both ways and the whole map fits at the
 * identity view, centred by `padX`/`padY`.
 */
interface Framing {
  /** The drawing area, in CSS pixels. */
  cw: number;
  ch: number;
  /** The viewBox. */
  vw: number;
  vh: number;
  base: number;
  padX: number;
  padY: number;
  /** CSS pixels per layout unit that the canvas opens at. */
  scale: number;
}

interface Measured {
  w: number;
  h: number;
  windowH: number;
}

function frameOf(size: Measured, width: number, height: number, full: boolean): Framing | null {
  const cw = size.w;
  const limit = full ? size.h : Math.min(FRAME_MAX_H, Math.round(size.windowH * FRAME_MAX_VH));
  if (!cw || !limit) return null;
  const whole = Math.min(cw / width, limit / height);
  const scale = Math.max(READABLE_SCALE, Math.min(1, whole));
  const ch = full ? limit : Math.min(limit, Math.max(FRAME_MIN_H, Math.ceil(height * scale)));
  const base = Math.min(cw / width, ch / height);
  const vw = cw / base;
  const vh = ch / base;
  return { cw, ch, vw, vh, base, padX: (vw - width) / 2, padY: (vh - height) / 2, scale };
}

/**
 * The view the canvas opens with: the whole map when it is readable that way, and else the
 * map's start at a readable size.
 */
function openingView(
  frame: Framing,
  layout: CanvasLayout,
  direction: CanvasDiagram["direction"],
): Viewport {
  const { cw, ch, base, scale, padX, padY } = frame;
  if (layout.width * scale <= cw + 1 && layout.height * scale <= ch + 1) return IDENTITY;
  const horizontal = direction === "LR" || direction === "RL";
  const reversed = direction === "RL" || direction === "BT";
  const along = (box: LaidBox) => (horizontal ? box.x : box.y) * (reversed ? -1 : 1);
  const first = Object.values(layout.boxes).sort((a, b) => along(a) - along(b))[0];
  // Where the map's own left or top edge lands, in CSS pixels from the area's.
  const place = (extent: number, size: number, isFlow: boolean, centre: number) => {
    const room = extent - size * scale;
    if (room >= 0) return room / 2;
    if (isFlow) return reversed ? room : 0;
    // Across the flow, the first box is brought to the middle.
    return Math.max(room, Math.min(0, extent / 2 - centre * scale));
  };
  const left = place(cw, layout.width, horizontal, first ? first.x + first.w / 2 : 0);
  const top = place(ch, layout.height, !horizontal, first ? first.y + first.h / 2 : 0);
  return { k: scale / base, x: (left - scale * padX) / base, y: (top - scale * padY) / base };
}

/** The same picture on screen after the framing changed. */
function reframe(v: Viewport, from: Framing, to: Framing): Viewport {
  const ratio = from.base / to.base;
  const k = v.k * ratio;
  return {
    k,
    x: ratio * (v.x + v.k * from.padX) - k * to.padX,
    y: ratio * (v.y + v.k * from.padY) - k * to.padY,
  };
}

/**
 * Bring `boxes` into view at a readable size. A view that already shows them readably is
 * left alone. When they do not fit together, the last one is centred.
 */
function showReadably(v: Viewport, boxes: LaidBox[], frame: Framing): Viewport {
  const { base, padX, padY, vw, vh } = frame;
  const k = Math.max(v.k, READABLE_SCALE / base);
  const span = (list: LaidBox[]) => ({
    left: Math.min(...list.map((b) => b.x)) + padX,
    top: Math.min(...list.map((b) => b.y)) + padY,
    right: Math.max(...list.map((b) => b.x + b.w)) + padX,
    bottom: Math.max(...list.map((b) => b.y + b.h)) + padY,
  });
  let at = span(boxes);
  const seen =
    at.left * v.k + v.x >= 0 &&
    at.top * v.k + v.y >= 0 &&
    at.right * v.k + v.x <= vw &&
    at.bottom * v.k + v.y <= vh;
  if (seen && k === v.k) return v;
  if ((at.right - at.left) * k > vw || (at.bottom - at.top) * k > vh) at = span(boxes.slice(-1));
  return {
    k,
    x: vw / 2 - ((at.left + at.right) / 2) * k,
    y: vh / 2 - ((at.top + at.bottom) / 2) * k,
  };
}

function sameView(a: Viewport, b: Viewport): boolean {
  return a.k === b.k && a.x === b.x && a.y === b.y;
}

/** True when the viewport does not hold the whole laid-out map. */
function onlyPartVisible(
  viewport: Viewport,
  width: number,
  height: number,
  frame: Framing | null,
): boolean {
  const padX = frame?.padX ?? 0;
  const padY = frame?.padY ?? 0;
  const left = (0 - viewport.x) / viewport.k - padX;
  const top = (0 - viewport.y) / viewport.k - padY;
  const right = ((frame?.vw ?? width) - viewport.x) / viewport.k - padX;
  const bottom = ((frame?.vh ?? height) - viewport.y) / viewport.k - padY;
  const pad = 1;
  return left > pad || top > pad || right < width - pad || bottom < height - pad;
}

function boxChangeText(box: ChangedBox): string {
  if (box.kind === "new") return `${box.label} — New`;
  if (box.kind === "gone") return `${box.label} — Goes away`;
  return `${box.label} — changed`;
}

function connectionChangeText(edge: ChangedConnection): string {
  const line = edge.label ? `${edge.from} → ${edge.to} (${edge.label})` : `${edge.from} → ${edge.to}`;
  return edge.kind === "new" ? `${line} — New` : `${line} — Goes away`;
}

function ChangeLists({
  change,
  unread,
}: {
  change: CanvasChange | null;
  unread: boolean;
}) {
  const empty = change !== null && canvasUnchanged(change);
  return (
    <>
      <section
        data-testid="canvas-what-changes"
        aria-label="What changes"
        className="border-b border-line-2 px-3 py-2 text-sm"
      >
        <h2 className="font-semibold text-fg">What changes</h2>
        {unread ? (
          <p>The other version could not be read.</p>
        ) : empty ? (
          <p>No change</p>
        ) : (
          <ul>
            {change?.boxes.map((box) => (
              <li key={`box-${box.kind}-${box.id}`} data-change-box={box.id} data-change-kind={box.kind}>
                {boxChangeText(box)}
              </li>
            ))}
            {change?.connections.map((edge, i) => (
              <li
                key={`edge-${edge.kind}-${edge.from}-${edge.to}-${i}`}
                data-change-connection={`${edge.from}->${edge.to}`}
                data-change-kind={edge.kind}
              >
                {connectionChangeText(edge)}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section
        data-testid="canvas-compare"
        aria-label="Compare"
        className="border-b border-line-2 px-3 py-2 text-sm"
      >
        <h2 className="font-semibold text-fg">Compare</h2>
        {unread ? (
          <p>The other version could not be read.</p>
        ) : empty ? (
          <p>No changed boxes or connections</p>
        ) : (
          <ul aria-label="Changed boxes and connections">
            {change?.boxes.map((box) => (
              <li key={`cmp-box-${box.kind}-${box.id}`}>
                Box {box.id}
                {box.kind === "new" ? " — New" : box.kind === "gone" ? " — Goes away" : " — changed"}
              </li>
            ))}
            {change?.connections.map((edge, i) => (
              <li key={`cmp-edge-${edge.kind}-${edge.from}-${edge.to}-${i}`}>
                Connection {edge.from} → {edge.to}
                {edge.kind === "new" ? " — New" : " — Goes away"}
              </li>
            ))}
          </ul>
        )}
      </section>
    </>
  );
}

function OverviewMap({
  layout,
  viewport,
  frame,
}: {
  layout: CanvasLayout;
  viewport: Viewport;
  frame: Framing | null;
}) {
  const left = (0 - viewport.x) / viewport.k - (frame?.padX ?? 0);
  const top = (0 - viewport.y) / viewport.k - (frame?.padY ?? 0);
  const viewW = (frame?.vw ?? layout.width) / viewport.k;
  const viewH = (frame?.vh ?? layout.height) / viewport.k;
  return (
    <svg
      data-testid="canvas-overview"
      viewBox={`0 0 ${layout.width} ${layout.height}`}
      className="pointer-events-none absolute bottom-2 right-2 h-20 w-28 rounded border border-line-2 bg-surface/90"
      aria-label="Overview map"
    >
      {Object.values(layout.boxes).map((box) => (
        <rect
          key={box.id}
          x={box.x}
          y={box.y}
          width={box.w}
          height={box.h}
          className="fill-fg-2"
          opacity={0.45}
        />
      ))}
      <rect
        data-testid="canvas-overview-view"
        x={left}
        y={top}
        width={viewW}
        height={viewH}
        className="fill-accent/15 stroke-accent"
        strokeWidth={Math.max(2, layout.width / 80)}
      />
    </svg>
  );
}

function BoxLabel({
  label,
  x,
  y,
  citationVerdicts,
}: {
  label: string;
  x: number;
  y: number;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
}) {
  const parts = splitLabel(label);
  return (
    <text
      x={x}
      y={y}
      textAnchor="middle"
      dominantBaseline="middle"
      fontSize={12}
      className="fill-fg font-sans"
    >
      {parts.map((part, i) => {
        const token = part.token;
        if (!token) return <tspan key={i}>{part.text}</tspan>;
        const verdict = citationVerdicts?.[token.raw];
        const state = !verdict ? "unchecked" : verdict.resolved ? "resolved" : "unresolved";
        const reason = verdict?.reason?.trim() || "unresolved";
        return (
          <a
            key={i}
            href={citationHref(token)}
            onClick={(event) => openSpec(event, token)}
            data-citation={token.raw}
            data-citation-state={state}
            data-reason={state === "unresolved" ? reason : undefined}
          >
            <tspan>{token.raw}</tspan>
            {verdict?.label === "idea" ? <tspan data-testid="citation-idea-label"> Idea</tspan> : null}
            {state === "unresolved" ? (
              <tspan data-citation-mark="unresolved">{` — unresolved: ${reason}`}</tspan>
            ) : null}
          </a>
        );
      })}
    </text>
  );
}

/**
 * The box's painted shape. When the outline is not a rectangle, an unpainted rect keeps
 * the box's laid-out geometry readable (lane containment and overview read it), while the
 * outline inside it is what the reader sees.
 */
function BoxShape({
  shape,
  laid,
  className,
  strokeWidth,
  fill,
  fillOpacity,
}: {
  shape: CanvasShape;
  laid: LaidBox;
  className: string;
  strokeWidth: number;
  fill?: string;
  fillOpacity?: number;
}) {
  const outline = outlineOf(shape, laid);
  // A style, not the attribute: the fill class would win over an attribute.
  const paint = { className, strokeWidth, style: fill ? { fill } : undefined, fillOpacity };
  if (outline.tag === "rect") {
    return (
      <>
        <rect x={laid.x} y={laid.y} width={laid.w} height={laid.h} rx={outline.rx} {...paint} />
        {outline.inset ? (
          <>
            <line x1={laid.x + outline.inset} y1={laid.y} x2={laid.x + outline.inset} y2={laid.y + laid.h} className={className} />
            <line x1={laid.x + laid.w - outline.inset} y1={laid.y} x2={laid.x + laid.w - outline.inset} y2={laid.y + laid.h} className={className} />
          </>
        ) : null}
      </>
    );
  }
  return (
    <>
      <rect x={laid.x} y={laid.y} width={laid.w} height={laid.h} fill="none" stroke="none" />
      {outline.tag === "polygon" ? (
        <polygon points={outline.points} {...paint} />
      ) : outline.tag === "ellipse" ? (
        <ellipse cx={outline.cx} cy={outline.cy} rx={outline.rx} ry={outline.ry} {...paint} />
      ) : (
        <path d={outline.d} {...paint} />
      )}
    </>
  );
}

/** How strongly the Show filter colours an open group, and how faint a dimmed part is drawn. */
const TINT = 0.18;
const DIMMED = 0.28;

/** One layer of what is painted behind a label. No fill is the canvas panel itself. */
interface GroundLayer {
  rect: LabelRect;
  fill?: string;
  opacity: number;
}

export function DiagramCanvas({
  source,
  compareWith,
  citationVerdicts,
  header,
  onSource,
  locked,
  infraIds,
}: {
  source: string;
  compareWith?: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  header?: React.ReactNode;
  /** When set (and not locked) the canvas is editable: each control writes the new text. */
  onSource?: (next: string) => void;
  /** A locked version or the Stack map: no editing controls, and a write is refused. */
  locked?: boolean;
  /** Ids of the infrastructure entries of the project's Stack map: a box whose `%% stack`
   *  line names one by its bare id is a store. */
  infraIds?: ReadonlySet<string>;
}) {
  const editable = Boolean(onSource) && !locked;
  // The one place a canvas edit becomes a write. A locked surface refuses it outright.
  // The text this canvas wrote last: a source that is not it came from outside.
  const ownWrite = React.useRef<string | null>(null);
  const commit = (next: string) => {
    if (!onSource || locked || next === source) return;
    ownWrite.current = next;
    onSource(next);
  };
  const diagram = React.useMemo(() => readCanvasDiagram(source), [source]);
  const labels = React.useMemo(() => readSecurityLabels(source), [source]);
  const infraStores = React.useMemo(() => infraStoreBoxes(source, infraIds), [source, infraIds]);
  const other = React.useMemo(
    () => (compareWith === undefined ? null : readCanvasDiagram(compareWith)),
    [compareWith],
  );
  const change = React.useMemo(
    () => (diagram && other ? compareCanvas(other, diagram) : null),
    [diagram, other],
  );
  const comparing = compareWith !== undefined;
  const compareUnread = comparing && other === null;
  const [closed, setClosed] = React.useState<Set<string>>(() => new Set());
  const [flowName, setFlowName] = React.useState<string | null>(null);
  const [stepIndex, setStepIndex] = React.useState(0);
  const [selected, setSelected] = React.useState<string | null>(null);
  const [showBy, setShowBy] = React.useState<string>("");
  const [connectTo, setConnectTo] = React.useState("");
  const [moveTo, setMoveTo] = React.useState("");
  const [renameDraft, setRenameDraft] = React.useState("");
  const renameFocused = React.useRef(false);
  // The label the field showed when the person entered it: leaving without typing writes nothing.
  const renameEntered = React.useRef("");
  const [revealId, setRevealId] = React.useState<string | null>(null);
  const [full, setFull] = React.useState(false);
  const rootRef = React.useRef<HTMLDivElement | null>(null);
  const pointerInside = React.useRef(false);
  const ids = React.useMemo(() => findIds(diagram), [diagram]);
  // A document draws one canvas per diagram, so `/` goes to the canvas the reader is on:
  // the one that holds the pointer or the focus, or the one in full screen.
  const find = useGraphFind(ids, (id) => findText(diagram, id), {
    answers: () => {
      const root = rootRef.current;
      if (!root) return false;
      return (
        pointerInside.current ||
        root.contains(document.activeElement) ||
        document.fullscreenElement === root
      );
    },
  });

  React.useEffect(() => {
    const boxIds = new Set(diagram ? Object.keys(diagram.boxes) : []);
    const groupIdsNow = new Set(diagram ? Object.keys(diagram.groups) : []);
    setSelected((cur) => (cur && (boxIds.has(cur) || groupIdsNow.has(cur)) ? cur : null));
    setClosed((prev) => {
      let dropped = false;
      const next = new Set<string>();
      for (const id of prev) {
        if (groupIdsNow.has(id)) next.add(id);
        else dropped = true;
      }
      return dropped ? next : prev;
    });
    setFlowName((name) => {
      if (name && diagram?.flows.some((item) => item.name === name)) return name;
      setStepIndex(0);
      return null;
    });
    setRevealId((cur) => (cur && (boxIds.has(cur) || groupIdsNow.has(cur)) ? cur : null));
    // An edit made here keeps the reader's search and overlay. Any other text is another
    // picture, so they are cleared, as they were before the canvas could edit.
    if (source !== ownWrite.current) {
      setShowBy("");
      setRevealId(null);
      find.clear();
    }
  }, [source, diagram, find.clear]);

  React.useEffect(() => {
    if (!selected || !diagram?.boxes[selected]) {
      if (!renameFocused.current) setRenameDraft("");
      return;
    }
    if (!renameFocused.current) setRenameDraft(diagram.boxes[selected].label);
  }, [selected, diagram]);

  React.useEffect(() => {
    const onFull = () => setFull(document.fullscreenElement === rootRef.current);
    document.addEventListener("fullscreenchange", onFull);
    return () => document.removeEventListener("fullscreenchange", onFull);
  }, []);

  const scene = React.useMemo(
    () => (diagram ? visibleScene(diagram, closed) : null),
    [diagram, closed],
  );
  const layout = React.useMemo(
    () => (diagram && scene ? layoutScene(diagram, scene) : null),
    [diagram, scene],
  );
  const markerId = React.useId().replace(/:/g, "");
  const width = layout?.width ?? 320;
  const height = layout?.height ?? 180;
  // The drawing area, measured. Until it has a size the map is drawn at its own viewBox.
  const [area, setArea] = React.useState<HTMLDivElement | null>(null);
  const [size, setSize] = React.useState<Measured>({ w: 0, h: 0, windowH: 0 });
  React.useLayoutEffect(() => {
    if (!area) return;
    const measure = () => {
      const next = { w: area.clientWidth, h: area.clientHeight, windowH: window.innerHeight };
      setSize((cur) =>
        cur.w === next.w && cur.h === next.h && cur.windowH === next.windowH ? cur : next,
      );
    };
    measure();
    window.addEventListener("resize", measure);
    const watch = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    watch?.observe(area);
    return () => {
      window.removeEventListener("resize", measure);
      watch?.disconnect();
    };
  }, [area, full]);
  const frame = layout ? frameOf(size, width, height, full) : null;
  const viewW = frame?.vw ?? width;
  const viewH = frame?.vh ?? height;
  const maxZoom = frame ? Math.max(MAX_ZOOM, (4 * frame.scale) / frame.base) : MAX_ZOOM;
  const view = useGraphViewport(viewW, viewH, { panAnywhere: true, maxZoom });
  // A new text opens afresh, and so does a view the reader has not moved. A view they have
  // moved stays as it looks, and Fit stays Fit.
  const framed = React.useRef<{ frame: Framing; opened: Viewport; source: string } | null>(null);
  React.useLayoutEffect(() => {
    if (!frame || !layout || !diagram) return;
    const before = framed.current;
    const opened = openingView(frame, layout, diagram.direction);
    const fresh = !before || (source !== before.source && source !== ownWrite.current);
    view.setViewport((cur) => {
      if (fresh || sameView(cur, before.opened)) return opened;
      if (sameView(cur, IDENTITY)) return cur;
      return reframe(cur, before.frame, frame);
    });
    framed.current = { frame, opened, source };
  }, [layout, frame?.cw, frame?.ch]);
  const tabOrder = React.useMemo(() => (scene ? scene.boxes.map((box) => box.id) : []), [scene]);
  const toggle = React.useCallback((id: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);
  // The group Enter or Space just closed or opened. Its node is drawn again, so focus has
  // to be put back on it. A group toggled with the mouse never sets this.
  const refocus = React.useRef<string | null>(null);
  const kb = useGraphKeyboard({
    order: tabOrder,
    onSelect: (id) => {
      if (diagram?.groups[id]) {
        refocus.current = id;
        toggle(id);
      } else setSelected(id);
    },
    onClear: () => {
      setSelected(null);
      // Escape leaves the box. Focus goes back to the canvas with it, so no box keeps
      // focus that Enter would then pass over.
      view.svgRef.current?.focus({ preventScroll: true });
    },
    onExpand: () => {},
    setViewport: view.setViewport,
  });

  React.useEffect(() => {
    if (!revealId || !layout?.boxes[revealId]) return;
    const box = layout.boxes[revealId];
    if (frame) view.setViewport((current) => showReadably(current, [box], frame));
    else {
      view.fitTo([
        { x: box.x, y: box.y },
        { x: box.x + box.w, y: box.y + box.h },
      ]);
    }
    setRevealId(null);
  }, [revealId, layout, view.fitTo]);

  // A key that moves focus to a box outside the zoomed view slides the view to that box,
  // so the reader can see where focus went. Counted per key press: a click on a box
  // moves focus too, and must not move the view.
  const [moves, setMoves] = React.useState(0);
  React.useEffect(() => {
    const box = kb.focusId ? layout?.boxes[kb.focusId] : null;
    if (!moves || !box) return;
    const shown = { ...box, x: box.x + (frame?.padX ?? 0), y: box.y + (frame?.padY ?? 0) };
    view.setViewport((current) => panToShow(current, shown, viewW, viewH));
    // Only a key press runs this. The box and the layout are read as that press left them.
  }, [moves]);

  // Closing or opening a group from the keyboard remounts that group's node. Put focus back
  // on it so the next Enter still reaches the same group. Nothing else moves focus here:
  // a group toggled with the mouse leaves focus where the reader put it.
  React.useEffect(() => {
    const id = refocus.current;
    refocus.current = null;
    if (!id) return;
    const el = [...(view.svgRef.current?.querySelectorAll("[data-canvas-id]") ?? [])].find(
      (node) => node.getAttribute("data-canvas-id") === id,
    );
    if (el instanceof SVGElement) el.focus({ preventScroll: true });
  }, [closed, view.svgRef]);

  // Choosing a flow, or stepping through it, brings the current step to a readable size.
  React.useEffect(() => {
    const current = diagram?.flows.find((item) => item.name === flowName)?.steps[stepIndex];
    if (!current || !diagram || !layout || !frame) return;
    const ends = [current.from, current.to]
      .map((id) => layout.boxes[representative(diagram, id, closed) ?? ""])
      .filter((box): box is LaidBox => Boolean(box));
    if (ends.length) view.setViewport((v) => showReadably(v, ends, frame));
    // Only the reader's choice moves the view, not a later resize or edit.
  }, [flowName, stepIndex]);

  const neighbors = React.useMemo(() => {
    if (!selected || !scene) return null;
    const near = new Set<string>([selected]);
    for (const edge of scene.connections) {
      if (edge.from === selected) near.add(edge.to);
      if (edge.to === selected) near.add(edge.from);
    }
    return near;
  }, [selected, scene]);
  if (!diagram || !scene || !layout) return null;

  const flow = flowName ? diagram.flows.find((item) => item.name === flowName) ?? null : null;
  const inFlow = flow ? flowIds(flow) : null;
  const step = flow?.steps[stepIndex] ?? null;
  const insideGroup = step ? closedGroupOfStep(diagram, step, closed) : null;
  const dimmed = (id: string) =>
    Boolean((inFlow && !drawnInFlow(diagram, id, inFlow)) || (neighbors && !neighbors.has(id)));
  const showWord = (id: string): string | null => {
    if (showBy === "group") {
      const parent = scene.boxes.find((box) => box.id === id)?.parent;
      if (!parent) return "ungrouped";
      return diagram.groups[parent]?.label ?? parent;
    }
    if (showBy === "kind") {
      // A step's kind names the box it arrives at; a source reads a kind only when some
      // step arrives there too. A followed flow reads alone.
      for (const item of flow ? [flow] : diagram.flows) {
        for (const s of item.steps) {
          if (!s.kind) continue;
          if (representative(diagram, s.to, closed) === id) return s.kind;
        }
      }
    }
    return null;
  };
  const numbers = (id: string) => (flow ? numbersOnDrawn(diagram, flow, id, closed) : []);
  const currentEnds = step
    ? new Set([
        representative(diagram, step.from, closed),
        representative(diagram, step.to, closed),
      ])
    : null;

  const connectTargets = selected
    ? [...Object.keys(diagram.boxes), ...Object.keys(diagram.groups)].filter((id) => id !== selected)
    : [];
  const connectId = connectTargets.includes(connectTo) ? connectTo : (connectTargets[0] ?? "");
  const groupIds = Object.keys(diagram.groups).filter((id) => id !== selected);
  const moveId = groupIds.includes(moveTo) ? moveTo : "";

  const hits = ids.filter((id) => find.matches.has(id));
  const reveal = (id: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      for (const group of groupsAround(diagram, id)) next.delete(group);
      return next;
    });
    setSelected(id);
    setRevealId(id);
    find.clear();
  };
  // The viewBox is the layout's own size and the layout carries its own margin, so the whole
  // diagram fits at the view the canvas opens with. `fitTo` would pad it again and shrink it.
  const fitAll = view.reset;
  const zoomBy = (factor: number) => {
    view.setViewport((current) =>
      zoomAbout(current, factor, viewW / 2, viewH / 2, { max: maxZoom }),
    );
  };
  const toggleFull = () => {
    const root = rootRef.current;
    if (!root) return;
    if (document.fullscreenElement === root) {
      void document.exitFullscreen?.();
      return;
    }
    void root.requestFullscreen?.();
  };
  const showOverview = onlyPartVisible(view.viewport, width, height, frame);
  // SVG paints in document order. A path drawn after a label paints over it, so a later
  // connection strikes through an earlier label when each connection draws its own line,
  // background and text together. Every line is painted first; labels come after, as one layer.
  // A label's background is painted from the same layers as the ground it stands on: the
  // panel, then each open group in the order the frames are painted, cut to the part of the
  // label inside that group. A label across a group's border matches on both sides of it.
  const groundAt = (rect: LabelRect): GroundLayer[] => {
    let layers: GroundLayer[] = [{ rect, opacity: 1 }];
    for (const box of scene.boxes) {
      if (box.kind !== "group" || box.closed) continue;
      const laid = layout.boxes[box.id];
      if (!laid) continue;
      const x = Math.max(rect.x, laid.x);
      const y = Math.max(rect.y, laid.y);
      const w = Math.min(rect.x + rect.w, laid.x + laid.w) - x;
      const h = Math.min(rect.y + rect.h, laid.y + laid.h) - y;
      if (w <= 0 || h <= 0) continue;
      const word = showWord(box.id);
      const layer: GroundLayer = {
        rect: { x, y, w, h },
        fill: word ? colorOf(word) : "var(--color-surface)",
        opacity: (word ? TINT : 1) * (dimmed(box.id) ? DIMMED : 1),
      };
      // Compared with room for rounding: the width comes back from a subtraction.
      const hidesAll = layer.opacity === 1 && w > rect.w - 0.01 && h > rect.h - 0.01;
      layers = hidesAll ? [layer] : [...layers, layer];
    }
    return layers;
  };
  const drawnConnections = layout.connections.map((edge, i) => {
    const fromBox = diagram.boxes[edge.from];
    const toBox = diagram.boxes[edge.to];
    // The route ends at the boxes' rectangles; the drawn line ends at their shapes.
    const d = pathMeetingShapes(
      edge.d,
      fromBox ? { shape: fromBox.shape, box: layout.boxes[edge.from] } : null,
      toBox ? { shape: toBox.shape, box: layout.boxes[edge.to] } : null,
    );
    const faded = Boolean(flow && !connectionInFlow(diagram, flow, edge.from, edge.to, closed));
    // The number belongs to the connection in the step's direction only:
    // with a --> b and b --> a, the reverse line is not this step.
    const onStep = Boolean(
      step &&
        representative(diagram, step.from, closed) === edge.from &&
        representative(diagram, step.to, closed) === edge.to,
    );
    const labelBox = edge.label ? labelRect(edge, edge.labelW) : null;
    return { edge, i, d, faded, onStep, labelBox, ground: labelBox ? groundAt(labelBox) : [] };
  });

  return (
    <div
      ref={rootRef}
      data-testid="diagram-canvas"
      onPointerEnter={() => {
        pointerInside.current = true;
      }}
      onPointerLeave={() => {
        pointerInside.current = false;
      }}
      className={
        full
          ? "flex h-screen max-w-full min-w-0 flex-col overflow-hidden overflow-x-hidden bg-surface-2"
          : "my-3 max-w-full min-w-0 overflow-hidden overflow-x-hidden rounded-lg border border-line-2 bg-surface-2"
      }
    >
      {header}
      <div
        data-testid="canvas-find"
        className="flex flex-wrap items-center gap-2 border-b border-line-2 px-3 py-2 text-sm"
      >
        <input
          ref={find.inputRef}
          value={find.query}
          onChange={(event) => find.setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Escape") find.clear();
            if (event.key === "Enter" && hits[0]) {
              event.preventDefault();
              reveal(hits[0]);
            }
          }}
          placeholder="Find a box"
          aria-label="Find a box"
          className="min-w-0 flex-1 rounded border border-control bg-surface px-2 py-1 text-fg"
        />
        <button
          type="button"
          aria-label="Zoom out"
          className="rounded border border-control px-2 py-1"
          onClick={() => zoomBy(1 / ZOOM_STEP)}
        >
          −
        </button>
        <button
          type="button"
          aria-label="Zoom in"
          className="rounded border border-control px-2 py-1"
          onClick={() => zoomBy(ZOOM_STEP)}
        >
          +
        </button>
        <button type="button" className="rounded border border-control px-2 py-1" onClick={fitAll}>
          Fit
        </button>
        <button type="button" className="rounded border border-control px-2 py-1" onClick={toggleFull}>
          {full ? "Exit full screen" : "Full screen"}
        </button>
        <label className="flex items-center gap-2 text-muted">
          Show
          <select
            aria-label="Show"
            className="rounded border border-control bg-surface px-2 py-1 text-fg"
            value={showBy}
            onChange={(event) => setShowBy(event.target.value)}
          >
            <option value="">None</option>
            <option value="group">By group</option>
            <option value="kind">By kind</option>
          </select>
        </label>
      </div>
      {editable ? (
        <div
          data-testid="canvas-edit-bar"
          className="flex flex-wrap items-center gap-2 border-b border-line-2 px-3 py-2 text-sm"
        >
          <button
            type="button"
            data-testid="canvas-add-box"
            className="rounded border border-control px-2 py-1"
            onClick={() => commit(canvasAddBox(source))}
          >
            Add box
          </button>
          <button
            type="button"
            data-testid="canvas-add-group"
            className="rounded border border-control px-2 py-1"
            onClick={() => commit(canvasAddGroup(source, "New group"))}
          >
            Add group
          </button>
          <span className="text-muted">Select a box to rename, connect, move or remove it.</span>
        </div>
      ) : null}
      {selected ? (
        <section
          data-testid="canvas-inspector"
          aria-label="Selected box"
          className="border-b border-line-2 px-3 py-2 text-sm"
        >
          <h2 className="font-semibold text-fg">
            {diagram.boxes[selected]?.label ?? diagram.groups[selected]?.label ?? selected}
          </h2>
          <p className="text-muted">
            {diagram.groups[selected] ? "Group" : "Box"} {selected}
            {diagram.boxes[selected]?.group
              ? ` in ${diagram.groups[diagram.boxes[selected]!.group!]?.label ?? diagram.boxes[selected]!.group}`
              : ""}
          </p>
          <ul aria-label="Connections">
            {(scene.connections.filter((edge) => edge.from === selected || edge.to === selected)).map(
              (edge, i) => {
                const opposite = scene.connections.some((o) => o.from === edge.to && o.to === edge.from);
                const marked = linkLabelOf(labels, edge.from, edge.to, opposite);
                const words = linkLabelText(marked);
                return (
                <li key={`${edge.from}->${edge.to}-${i}`}>
                  {edge.from} → {edge.to}
                  {edge.label ? ` (${edge.label})` : ""}
                  {words ? ` ${words}` : ""}
                  {editable ? (
                    <span className="ml-2 inline-flex flex-wrap items-center gap-1">
                      <select
                        aria-label={`Auth ${edge.from} to ${edge.to}`}
                        data-testid={`canvas-link-auth-${edge.from}-${edge.to}`}
                        value={marked?.auth ?? ""}
                        onChange={(event) => {
                          const auth = event.target.value || undefined;
                          commit(setLinkLabel(source, edge.from, edge.to, {
                            auth,
                            transit: marked?.transit,
                          }, opposite));
                        }}
                        className="rounded border border-control bg-surface px-1 py-0.5 text-fg"
                      >
                        <option value="">auth…</option>
                        {LINK_AUTH.map((value) => (
                          <option key={value} value={value}>{value}</option>
                        ))}
                      </select>
                      <select
                        aria-label={`Transit ${edge.from} to ${edge.to}`}
                        data-testid={`canvas-link-transit-${edge.from}-${edge.to}`}
                        value={marked?.transit ?? ""}
                        onChange={(event) => {
                          const transit = event.target.value || undefined;
                          commit(setLinkLabel(source, edge.from, edge.to, {
                            auth: marked?.auth,
                            transit,
                          }, opposite));
                        }}
                        className="rounded border border-control bg-surface px-1 py-0.5 text-fg"
                      >
                        <option value="">transit…</option>
                        {LINK_TRANSIT.map((value) => (
                          <option key={value} value={value}>{value}</option>
                        ))}
                      </select>
                    </span>
                  ) : null}
                </li>
                );
              },
            )}
          </ul>
          {editable && diagram.groups[selected] ? (
            <label className="mt-2 flex items-center gap-2">
              <input
                type="checkbox"
                data-testid="canvas-boundary"
                checked={labels.boundaries.has(selected)}
                onChange={(event) => commit(setBoundary(source, selected, event.target.checked))}
              />
              Trust boundary
            </label>
          ) : null}
          {editable && diagram.boxes[selected]
            && (diagram.boxes[selected]!.shape === "cylinder" || labels.data[selected] || infraStores.has(selected)) ? (
            <fieldset data-testid="canvas-data-classes" className="mt-2 flex flex-wrap gap-2">
              <legend className="text-muted">Data classes</legend>
              {DATA_CLASSES.map((name) => {
                const held = labels.data[selected] ?? [];
                return (
                  <label key={name} className="flex items-center gap-1">
                    <input
                      type="checkbox"
                      checked={held.includes(name)}
                      onChange={(event) => {
                        const next = event.target.checked
                          ? [...held, name]
                          : held.filter((item) => item !== name);
                        commit(setDataClasses(source, selected, next));
                      }}
                    />
                    {name}
                  </label>
                );
              })}
            </fieldset>
          ) : null}
          {editable && diagram.boxes[selected] ? (
            <div data-testid="canvas-box-edit" className="mt-2 flex flex-wrap items-center gap-2">
              <input
                aria-label={`Rename ${selected}`}
                data-testid="canvas-rename"
                value={renameDraft}
                onChange={(event) => setRenameDraft(event.target.value)}
                onFocus={() => {
                  renameFocused.current = true;
                  renameEntered.current = renameDraft;
                }}
                onBlur={() => {
                  renameFocused.current = false;
                  if (renameDraft === renameEntered.current) return;
                  commit(canvasRenameBox(source, selected, renameDraft));
                }}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    (event.target as HTMLInputElement).blur();
                  }
                }}
                className="rounded border border-control bg-surface px-2 py-1 text-fg"
              />
              <select
                aria-label="Connect to"
                data-testid="canvas-connect-to"
                value={connectId}
                onChange={(event) => setConnectTo(event.target.value)}
                className="rounded border border-control bg-surface px-2 py-1 text-fg"
              >
                {connectTargets.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
              <button
                type="button"
                data-testid="canvas-connect"
                className="rounded border border-control px-2 py-1"
                onClick={() => commit(canvasConnect(source, selected, connectId))}
              >
                Connect
              </button>
              <select
                aria-label="Move to group"
                data-testid="canvas-move-to"
                value={moveId}
                onChange={(event) => {
                  setMoveTo(event.target.value);
                  if (event.target.value) commit(canvasMoveToGroup(source, selected, event.target.value));
                }}
                className="rounded border border-control bg-surface px-2 py-1 text-fg"
              >
                <option value="">Move to group…</option>
                {groupIds.map((id) => (
                  <option key={id} value={id}>
                    {diagram.groups[id].label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                data-testid="canvas-remove"
                className="rounded border border-control px-2 py-1"
                onClick={() => {
                  commit(canvasRemoveBox(source, selected));
                  setSelected(null);
                }}
              >
                Remove
              </button>
            </div>
          ) : null}
        </section>
      ) : null}
      {find.active ? (
        <div
          role="listbox"
          aria-label="Matching boxes"
          className="border-b border-line-2 bg-surface px-3 py-1 text-sm"
        >
          {hits.length === 0 ? (
            <p className="py-1 text-muted">No box matches that.</p>
          ) : (
            hits.slice(0, FIND_ROWS).map((id) => (
              <button
                key={id}
                type="button"
                role="option"
                className="block w-full rounded border border-control px-2 py-1 text-left"
                onClick={() => reveal(id)}
              >
                {diagram.boxes[id]?.label ?? diagram.groups[id]?.label ?? id}
              </button>
            ))
          )}
        </div>
      ) : null}
      {comparing ? <ChangeLists change={change} unread={compareUnread} /> : null}
      {diagram.flows.length > 0 ? (
        <div data-testid="canvas-flow" className="flex flex-wrap items-center gap-2 border-b border-line-2 px-3 py-2 text-sm">
          <label className="flex items-center gap-2 text-muted">
            Follow a flow
            <select
              aria-label="Follow a flow"
              className="rounded border border-control bg-surface px-2 py-1 text-fg"
              value={flowName ?? ""}
              onChange={(event) => {
                const next = event.target.value;
                setFlowName(next || null);
                setStepIndex(0);
              }}
            >
              <option value="">None</option>
              {diagram.flows.map((item) => (
                <option key={item.name} value={item.name}>
                  {item.name}
                </option>
              ))}
            </select>
          </label>
          {flow && step ? (
            <>
              <button
                type="button"
                className="rounded border border-control px-2 py-1"
                disabled={stepIndex <= 0}
                onClick={() => setStepIndex((n) => Math.max(0, n - 1))}
              >
                Previous step
              </button>
              <button
                type="button"
                className="rounded border border-control px-2 py-1"
                disabled={stepIndex >= flow.steps.length - 1}
                onClick={() => setStepIndex((n) => Math.min(flow.steps.length - 1, n + 1))}
              >
                Next step
              </button>
              <p data-testid="canvas-flow-step" className="text-fg">
                {step.number}. {step.text}
                {insideGroup
                  ? ` — inside ${diagram.groups[insideGroup]?.label ?? insideGroup}`
                  : ""}
              </p>
            </>
          ) : null}
        </div>
      ) : null}
      <div ref={setArea} className="relative min-h-0 min-w-0 max-w-full flex-1 overflow-hidden">
      <svg
        ref={view.svgRef}
        viewBox={`0 0 ${viewW} ${viewH}`}
        width="100%"
        style={frame && !full ? { height: frame.ch } : undefined}
        role="application"
        tabIndex={0}
        aria-label="Diagram canvas"
        className={
          full
            ? "block h-full w-full max-w-full touch-none"
            : "block h-[min(420px,70vh)] w-full max-w-full touch-none"
        }
        {...view.svgHandlers}
        onKeyDown={(event) => {
          // Enter and Space act on the box that holds focus. With focus on the canvas itself
          // no box holds it, so the box the arrows last reached is not opened behind the reader.
          const opens = event.key === "Enter" || event.key === " ";
          if (opens && event.target === event.currentTarget) return;
          kb.onKeyDown(event);
          if (ENDS.has(event.key) || (ARROWS.has(event.key) && !event.shiftKey)) {
            setMoves((n) => n + 1);
          }
        }}
      >
        <g transform={view.transform}>
          <g transform={frame ? `translate(${frame.padX},${frame.padY})` : undefined}>
          {scene.boxes
            .filter((box) => box.kind === "group" && !box.closed)
            .map((box) => {
              const laid = layout.boxes[box.id];
              if (!laid) return null;
              const faded = dimmed(box.id);
              const word = showWord(box.id);
              return (
                <g
                  key={`frame-${box.id}`}
                  ref={kb.registerNode(box.id)}
                  tabIndex={NODE_TAB_INDEX}
                  role="button"
                  aria-label={`${box.label}, group, open`}
                  aria-expanded={true}
                  onFocus={() => kb.setFocusId(box.id)}
                  data-canvas-id={box.id}
                  data-canvas-group={box.id}
                  data-lane={box.lane ? box.id : undefined}
                  data-boundary={labels.boundaries.has(box.id) ? "true" : undefined}
                  data-closed="false"
                  data-dimmed={faded ? "true" : undefined}
                  data-selected={selected === box.id ? "true" : undefined}
                  data-focused={kb.focusId === box.id ? "true" : undefined}
                  opacity={faded ? DIMMED : 1}
                  onClick={editable ? (event) => {
                    event.stopPropagation();
                    setSelected(box.id);
                  } : undefined}
                >
                  <rect
                    x={laid.x}
                    y={laid.y}
                    width={laid.w}
                    height={laid.h}
                    rx={8}
                    className="fill-surface stroke-diagram-outline"
                    // A style, not the attribute: the fill class would win over an attribute.
                    style={word ? { fill: colorOf(word) } : undefined}
                    fillOpacity={word ? TINT : undefined}
                    strokeDasharray={labels.boundaries.has(box.id) ? "6 4" : undefined}
                    strokeWidth={labels.boundaries.has(box.id) ? 2 : undefined}
                  />
                  <text
                    x={laid.x + 10}
                    y={laid.y + 14}
                    className="fill-muted font-sans"
                    fontSize={11}
                    style={{ cursor: "pointer" }}
                    onClick={(event) => {
                      event.stopPropagation();
                      toggle(box.id);
                    }}
                  >
                    {box.label}
                  </text>
                  {labels.boundaries.has(box.id) ? (
                    <text
                      x={laid.x + 10}
                      y={laid.y + (word ? 42 : 28)}
                      fontSize={10}
                      className="fill-fg font-sans"
                      data-boundary-word=""
                    >
                      boundary
                    </text>
                  ) : null}
                  {word ? (
                    <text
                      x={laid.x + 10}
                      y={laid.y + 28}
                      fontSize={10}
                      className="fill-fg font-sans"
                      data-show-word={word}
                    >
                      {word}
                    </text>
                  ) : null}
                </g>
              );
            })}
          <g data-canvas-wires="">
            {drawnConnections.map(({ edge, i, d, faded }) => (
              <path
                // Two connections can join the same two boxes, so the place in the list is the key.
                key={`wire-${i}:${edge.from}->${edge.to}`}
                d={d}
                fill="none"
                className="stroke-fg-2"
                strokeWidth={1.5}
                markerEnd={`url(#${markerId})`}
                opacity={faded ? DIMMED : undefined}
              />
            ))}
          </g>
          <g data-canvas-labels="">
            {drawnConnections.map(({ edge, i, faded, onStep, labelBox, ground }) => {
              const opposite = scene.connections.some((o) => o.from === edge.to && o.to === edge.from);
              const marked = linkLabelOf(labels, edge.from, edge.to, opposite);
              const words = linkLabelText(marked);
              return (
              <g
                key={`${i}:${edge.from}->${edge.to}`}
                data-canvas-connection=""
                data-from={edge.from}
                data-to={edge.to}
                data-joined={edge.joined}
                data-link-auth={marked?.auth}
                data-link-transit={marked?.transit}
                data-dimmed={faded ? "true" : undefined}
                data-flow-step={onStep ? String(step!.number) : undefined}
                opacity={faded ? DIMMED : 1}
              >
                {edge.label && labelBox ? (
                  <>
                    {ground.map((layer, k) => (
                      <rect
                        key={k}
                        x={layer.rect.x}
                        y={layer.rect.y}
                        width={layer.rect.w}
                        height={layer.rect.h}
                        // Soft edges would mix the layers into a colour that is in neither.
                        shapeRendering="crispEdges"
                        className="fill-surface-2"
                        style={layer.fill ? { fill: layer.fill } : undefined}
                        fillOpacity={layer.opacity === 1 ? undefined : layer.opacity}
                        data-label-background={k === 0 ? "" : undefined}
                        data-label-tint={k > 0 ? "" : undefined}
                      />
                    ))}
                    <text
                      x={edge.labelX}
                      y={edge.labelY}
                      // The layout adds up letter widths, so letters are drawn at those widths.
                      // Without geometricPrecision, Chromium on Linux rounds each one at this size.
                      textRendering="geometricPrecision"
                      style={{ fontKerning: "none", fontVariantLigatures: "none" }}
                      textAnchor={edge.labelAnchor}
                      fontSize={10}
                      className="fill-muted font-sans"
                    >
                      {edge.label}
                    </text>
                  </>
                ) : null}
                {words ? (
                  <text
                    x={edge.labelX}
                    y={edge.labelY + (edge.label ? 12 : 0)}
                    textAnchor={edge.labelAnchor}
                    fontSize={10}
                    className="fill-fg font-sans"
                    data-security-label=""
                  >
                    {words}
                  </text>
                ) : null}
                {onStep ? (
                  <text
                    x={edge.labelX}
                    y={edge.labelY - 12}
                    textAnchor="middle"
                    fontSize={11}
                    className="fill-accent font-sans"
                    data-flow-number={step!.number}
                  >
                    {step!.number}
                  </text>
                ) : null}
              </g>
              );
            })}
          </g>
          {scene.boxes
            .filter((box) => box.kind === "box" || box.closed)
            .map((box) => {
              const laid = layout.boxes[box.id];
              if (!laid) return null;
              const closedGroup = box.kind === "group" && box.closed;
              const shape: CanvasShape = closedGroup ? "rectangle" : diagram.boxes[box.id]?.shape ?? "rectangle";
              const faded = dimmed(box.id);
              const word = showWord(box.id);
              const highlighted = closedGroup && insideGroup === box.id;
              const stepNumbers = numbers(box.id);
              const onCurrent = Boolean(currentEnds?.has(box.id));
              // A button's children are hidden from assistive technology, so a box whose
              // label holds a link is a group: the link inside it stays a link.
              const holdsLink = hasLink(box.label);
              return (
                <g
                  key={box.id}
                  ref={kb.registerNode(box.id)}
                  tabIndex={NODE_TAB_INDEX}
                  role={holdsLink ? "group" : "button"}
                  aria-roledescription={holdsLink && !closedGroup ? "box" : undefined}
                  aria-label={
                    closedGroup
                      ? `${box.label}, group, closed`
                      : shape === "rectangle"
                        ? box.label
                        : `${box.label}, ${SHAPE_WORDS[shape]}`
                  }
                  aria-expanded={closedGroup && !holdsLink ? false : undefined}
                  // Focus on the box, or on a link inside it, makes it the box the keys act on.
                  onFocus={() => kb.setFocusId(box.id)}
                  data-canvas-id={box.id}
                  data-canvas-box={box.kind === "box" ? box.id : undefined}
                  data-shape={box.kind === "box" ? shape : undefined}
                  data-canvas-group={closedGroup ? box.id : undefined}
                  data-lane={closedGroup && box.lane ? box.id : undefined}
                  data-boundary={closedGroup && labels.boundaries.has(box.id) ? "true" : undefined}
                  data-data-classes={
                    box.kind === "box" && (labels.data[box.id] || shape === "cylinder" || infraStores.has(box.id))
                      ? (labels.data[box.id] ?? []).join(",")
                      : undefined
                  }
                  data-closed={closedGroup ? "true" : undefined}
                  data-box-count={closedGroup ? box.count : undefined}
                  data-dimmed={faded ? "true" : undefined}
                  data-flow-highlight={highlighted ? "true" : undefined}
                  data-flow-numbers={stepNumbers.length ? stepNumbers.join(",") : undefined}
                  data-current-step={onCurrent ? "true" : undefined}
                  data-selected={selected === box.id ? "true" : undefined}
                  data-focused={kb.focusId === box.id ? "true" : undefined}
                  opacity={faded ? DIMMED : 1}
                  style={{ cursor: "pointer" }}
                  onClick={(event) => {
                    event.stopPropagation();
                    if (closedGroup) toggle(box.id);
                    else setSelected(box.id);
                  }}
                >
                  <BoxShape
                    shape={shape}
                    laid={laid}
                    className={
                      highlighted || onCurrent || closedGroup || selected === box.id
                        ? "fill-surface-2 stroke-accent"
                        : "fill-surface stroke-diagram-outline"
                    }
                    strokeWidth={highlighted || onCurrent || selected === box.id ? 2.5 : 1}
                    fill={word ? colorOf(word) : undefined}
                    fillOpacity={word ? 0.22 : undefined}
                  />
                  <BoxLabel
                    label={box.label}
                    x={laid.x + laid.w / 2}
                    y={laid.y + laid.h / 2 - (closedGroup ? 8 : 0)}
                    citationVerdicts={citationVerdicts}
                  />
                  {closedGroup ? (
                    <text
                      x={laid.x + laid.w / 2}
                      y={laid.y + laid.h / 2 + 12}
                      textAnchor="middle"
                      fontSize={11}
                      className="fill-muted font-sans"
                    >
                      {box.count} {box.count === 1 ? "box" : "boxes"}
                    </text>
                  ) : null}
                  {closedGroup && labels.boundaries.has(box.id) ? (
                    <text
                      x={laid.x + laid.w / 2}
                      y={laid.y + laid.h / 2 + 24}
                      textAnchor="middle"
                      fontSize={10}
                      className="fill-fg font-sans"
                      data-boundary-word=""
                    >
                      boundary
                    </text>
                  ) : null}
                  {box.kind === "box" && labels.data[box.id]?.length ? (
                    <text
                      x={laid.x + laid.w / 2}
                      y={laid.y + laid.h - 8}
                      textAnchor="middle"
                      fontSize={10}
                      className="fill-fg font-sans"
                      data-data-word=""
                    >
                      {labels.data[box.id].join(", ")}
                    </text>
                  ) : null}
                  {word ? (
                    <text
                      x={laid.x + laid.w / 2}
                      y={laid.y + laid.h - 8}
                      textAnchor="middle"
                      fontSize={10}
                      className="fill-fg font-sans"
                      data-show-word={word}
                    >
                      {word}
                    </text>
                  ) : null}
                  {stepNumbers.length ? (
                    <text
                      x={laid.x + 8}
                      y={laid.y + 12}
                      fontSize={11}
                      className="fill-accent font-sans"
                      data-flow-number={stepNumbers.join(",")}
                    >
                      {stepNumbers.join(" ")}
                    </text>
                  ) : null}
                </g>
              );
            })}
          </g>
        </g>
        <defs>
          <marker id={markerId} markerWidth="8" markerHeight="8" refX="6" refY="4" orient="auto">
            <path d="M0,0 L8,4 L0,8 z" className="fill-fg-2" />
          </marker>
        </defs>
      </svg>
      {showOverview ? <OverviewMap layout={layout} viewport={view.viewport} frame={frame} /> : null}
      </div>
    </div>
  );
}
