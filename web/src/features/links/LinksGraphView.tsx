import * as React from "react";

import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { useProjectCtx } from "@/features/ProjectContext";
import { cn } from "@/lib/cn";
import type { Pos } from "@/lib/graph/layout";
import { degrees, withinHops } from "@/lib/graph/metrics";
import { useGraphFind } from "@/lib/graph/useGraphFind";
import { NODE_TAB_INDEX, useGraphKeyboard } from "@/lib/graph/useGraphKeyboard";
import { useGraphLayout } from "@/lib/graph/useGraphLayout";
import { useGraphPins } from "@/lib/graph/useGraphPins";
import { panToShow, useGraphViewport, zoomAbout } from "@/lib/graph/useGraphViewport";
import { FETCH_FAILED, PlannerError } from "@/components/planner/PlannerStates";
import { STATUS_META, STATUS_ORDER } from "@/lib/meta";
import { useItems, useLinks } from "@/lib/queries";
import type { LinkType, Status } from "@/lib/types";

const LINK_META: Record<LinkType, { label: string; color: string }> = {
  dependency: { label: "Dependency", color: "#c6f24e" },
  code: { label: "Code", color: "#7ca2ff" },
  semantic: { label: "Semantic", color: "#a78bfa" },
  tag: { label: "Tag", color: "#e0b34a" },
};
const LINK_TYPES = Object.keys(LINK_META) as LinkType[];

const W = 900;
const H = 560;
/** The focus ring drawn on a node. The view frames this, so the ring stays on screen. */
const NODE_R = 12;
/** The keys that move focus from node to node. With Shift the arrows slide the view instead. */
const ARROWS = new Set(["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"]);
const ENDS = new Set(["Home", "End"]);
/**
 * Below this zoom a node's name is drawn only on hover, focus, selection or a find hit
 * (GRPH-2149). The shared LABEL_ZOOM (0.8) sits under the default scale of 1, so every one of
 * a couple of thousand ids was drawn at once and overlapped into a solid mass.
 */
export const LINKS_LABEL_ZOOM = 1.6;
/** One press of − / + . */
const ZOOM_STEP = 1.25;
const REQUEST_COLOR = "#4fd6c4";
/** An endpoint whose status the viewer cannot read (another project, a request) is drawn neutral. */
const UNKNOWN_COLOR = "#6e7681";

/**
 * A deterministic first-pass placement (a sunflower spiral about the frame's centre) for every
 * node the layout has not placed yet. It is what the page draws while the worker runs, so a
 * large graph shows its nodes at once and then settles, instead of a bare "Loading graph…".
 */
export function seedPositions(ids: string[], width: number, height: number): Record<string, Pos> {
  const out: Record<string, Pos> = {};
  const n = Math.max(1, ids.length);
  const r = Math.min(width, height) / 2 - 24;
  const golden = Math.PI * (3 - Math.sqrt(5));
  ids.forEach((id, i) => {
    const d = r * Math.sqrt((i + 0.5) / n);
    out[id] = { x: width / 2 + d * Math.cos(i * golden), y: height / 2 + d * Math.sin(i * golden) };
  });
  return out;
}

/** "Step k of 2" — names what the page is waiting on rather than a bare spinner line. */
function LoadingStep({ step, label }: { step: 1 | 2; label: string }) {
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={2}
      aria-valuenow={step}
      aria-valuetext={`Step ${step} of 2: ${label}`}
      className="pointer-events-none flex flex-col items-center gap-2 p-8 text-center text-[13px] text-muted"
    >
      <div className="font-mono text-[10px] uppercase tracking-wide text-faint">Step {step} of 2</div>
      <div>{label}</div>
      <div className="h-1 w-40 overflow-hidden rounded-full bg-surface-3">
        <div className="h-full rounded-full bg-[#c6f24e]" style={{ width: `${step * 50}%` }} />
      </div>
    </div>
  );
}

export function LinksGraphView() {
  const { activeId } = useProjectCtx();
  const linksQ = useLinks(activeId);
  const allLinks = React.useMemo(() => linksQ.data ?? [], [linksQ.data]);
  // Item statuses decide what "open" means. A failed items read is not fatal: the links still
  // carry `b_status`, and an endpoint with no known status is treated as open.
  const itemsQ = useItems(activeId);
  const isLoading = linksQ.isLoading || (itemsQ.isLoading && !itemsQ.isError);
  // An empty canvas is how this view draws "no links". On a failure it drew the same
  // empty canvas with no way to tell (PRD-47 S1).
  const failed = linksQ.isError && linksQ.data === undefined;
  const [enabled, setEnabled] = React.useState<Record<LinkType, boolean>>({
    dependency: true, code: true, semantic: true, tag: true,
  });
  const [sel, setSel] = React.useState<{ kind: "node"; id: string } | { kind: "link"; id: number } | null>(null);
  const [hoverId, setHoverId] = React.useState<string | null>(null);
  const [depth, setDepth] = React.useState(1);
  // Open work by default, as the Tracker's Current view hides done (GRPH-2149). Laying out
  // every done item is most of the wait on a mature project and most of the hairball.
  const [includeDone, setIncludeDone] = React.useState(false);

  const statusOf = React.useMemo(() => {
    const m = new Map<string, Status>();
    allLinks.forEach((l) => {
      if (l.b_status) m.set(l.b, l.b_status);
    });
    (itemsQ.data ?? []).forEach((it) => m.set(it.id, it.status));
    return m;
  }, [allLinks, itemsQ.data]);

  const allIds = React.useMemo(() => {
    const s = new Set<string>();
    allLinks.forEach((l) => {
      s.add(l.a);
      s.add(l.b);
    });
    return s;
  }, [allLinks]);
  const doneCount = React.useMemo(
    () => [...allIds].filter((id) => statusOf.get(id) === "done").length,
    [allIds, statusOf],
  );

  // The scoped set: with done hidden, a link survives only when both its ends are open.
  const links = React.useMemo(
    () =>
      includeDone
        ? allLinks
        : allLinks.filter((l) => statusOf.get(l.a) !== "done" && statusOf.get(l.b) !== "done"),
    [allLinks, includeDone, statusOf],
  );

  // `links` is the unfiltered set and drives layout; `shown` only decides what is drawn, so a
  // type chip redraws the same map with fewer lines instead of rearranging it (AC-3).
  const shown = links.filter((l) => enabled[l.type]);
  const isFiltered = LINK_TYPES.some((t) => !enabled[t]);

  // Every open endpoint stays a node even when all its links lead to done work.
  const ids = React.useMemo(
    () => [...allIds].filter((id) => includeDone || statusOf.get(id) !== "done").sort(),
    [allIds, includeDone, statusOf],
  );

  const layoutEdges = React.useMemo(() => links.map((l) => ({ a: l.a, b: l.b })), [links]);

  const view = useGraphViewport(W, H);
  const pinsApi = useGraphPins(view.toWorld);
  const { pos: laidOut, pending, relayout } = useGraphLayout(ids, layoutEdges, {
    width: W,
    height: H,
    pinned: pinsApi.pins,
  });
  // A dragged node sits where the user put it; everything else where the layout put it, and a
  // node the layout has not reached yet sits on the first-pass spiral until it does.
  const pos = React.useMemo(() => {
    const missing = ids.filter((id) => !laidOut[id]);
    const seed = missing.length ? seedPositions(missing, W, H) : {};
    return { ...seed, ...laidOut, ...pinsApi.pins };
  }, [ids, laidOut, pinsApi.pins]);
  const firstPass = pending && ids.some((id) => !laidOut[id]);

  const find = useGraphFind(ids, (id) => id);

  const nodeKind = (id: string) => (id.startsWith("R-") ? "request" : "item");
  const nodeColor = (id: string) => {
    if (nodeKind(id) === "request") return REQUEST_COLOR;
    const st = statusOf.get(id);
    return st ? STATUS_META[st].color : UNKNOWN_COLOR;
  };
  const legend = React.useMemo(() => {
    const present = new Set<Status>();
    ids.forEach((id) => {
      const st = statusOf.get(id);
      if (st) present.add(st);
    });
    return STATUS_ORDER.filter((st) => present.has(st));
  }, [ids, statusOf]);
  const hasRequests = ids.some((id) => nodeKind(id) === "request");

  // Highlight set: everything within `depth` rings of the selection (BFS, so expand keeps
  // working past ring one). Selecting a LINK still lights just its two endpoints.
  const drawnEdges = React.useMemo(() => shown.map((l) => ({ a: l.a, b: l.b })), [shown]);
  const hl = React.useMemo(() => {
    if (!sel) return null;
    const nodes = new Set<string>();
    const edgeIds = new Set<number>();
    if (sel.kind === "node") {
      withinHops(ids, drawnEdges, sel.id, depth).forEach((id) => nodes.add(id));
      shown.forEach((l) => {
        // Both ends must be in reach, or the outer ring trails half-edges into dimmed nodes.
        if (nodes.has(l.a) && nodes.has(l.b)) edgeIds.add(l.id);
      });
    } else {
      const l = links.find((x) => x.id === sel.id);
      if (l) {
        edgeIds.add(l.id);
        nodes.add(l.a);
        nodes.add(l.b);
      }
    }
    return { nodes, edgeIds };
  }, [sel, depth, ids, drawnEdges, shown, links]);

  const hovered = React.useMemo(
    () => (hoverId ? withinHops(ids, drawnEdges, hoverId, 1) : null),
    [hoverId, ids, drawnEdges],
  );

  const degree = React.useMemo(() => degrees(ids, layoutEdges), [ids, layoutEdges]);
  const tabOrder = React.useMemo(
    () => [...ids].sort((a, b) => degree[b] - degree[a] || (a < b ? -1 : a > b ? 1 : 0)),
    [ids, degree],
  );
  const selectNode = React.useCallback((id: string) => {
    setSel({ kind: "node", id });
    setDepth(1);
  }, []);
  const kb = useGraphKeyboard({
    order: tabOrder,
    onSelect: selectNode,
    onClear: () => setSel(null),
    onExpand: () => setDepth((d) => Math.min(4, d + 1)),
    setViewport: view.setViewport,
  });
  // A key that moves focus to a node outside the zoomed view slides the view to that
  // node, so the reader can see where focus went. Counted per key press: a click on a
  // node moves focus too, and must not move the view.
  const [moves, setMoves] = React.useState(0);
  React.useEffect(() => {
    const p = kb.focusId ? pos[kb.focusId] : null;
    if (!moves || !p) return;
    view.setViewport((current) =>
      panToShow(current, { x: p.x - NODE_R, y: p.y - NODE_R, w: NODE_R * 2, h: NODE_R * 2 }, W, H),
    );
    // Only a key press runs this. The node and the layout are read as that press left them.
  }, [moves]);

  // Find feeds the same dim path as selection rather than adding a second visual language.
  const lit = React.useMemo(
    () => (find.active ? find.matches : (hovered ?? hl?.nodes ?? null)),
    [find.active, find.matches, hovered, hl],
  );

  // Ease onto the hits once per query, not on every keystroke's re-render.
  const fitRef = React.useRef(view.fitTo);
  fitRef.current = view.fitTo;
  const posRef = React.useRef(pos);
  posRef.current = pos;
  const matchKey = find.active ? [...find.matches].sort().join(",") : "";
  React.useEffect(() => {
    if (!matchKey) return;
    const points = matchKey.split(",").map((id) => posRef.current[id]).filter(Boolean);
    if (points.length) fitRef.current(points);
  }, [matchKey]);

  const selLink = sel?.kind === "link" ? links.find((l) => l.id === sel.id) : null;
  const selNodeLinks = sel?.kind === "node" ? shown.filter((l) => l.a === sel.id || l.b === sel.id) : [];

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PlaceHeader
        viewName="Links"
        purpose="Typed relationships between items and requests. Click a node or edge to inspect."
        action={
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="relative mr-1">
              <input
                ref={find.inputRef}
                value={find.query}
                onChange={(e) => find.setQuery(e.target.value)}
                onKeyDown={(e) => e.key === "Escape" && find.clear()}
                placeholder="Find  /"
                aria-label="Find a node"
                className="w-[168px] rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-fg placeholder:text-faint focus:border-control-hover focus:outline-none"
              />
              {find.active && (
                <span className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 font-mono text-[10px] text-faint">
                  {find.matches.size}
                </span>
              )}
            </div>
          <button
            onClick={() => setIncludeDone((v) => !v)}
            aria-pressed={includeDone}
            title={includeDone ? "Hide done items" : "Also lay out done items"}
            className={cn(
              "mr-1 rounded-lg border px-2.5 py-1 text-[11.5px] transition-colors",
              includeDone ? "border-control-hover bg-surface-3 text-fg" : "border-control bg-surface-2 text-muted hover:text-fg",
            )}
          >
            Include done{doneCount ? ` (${doneCount})` : ""}
          </button>
          {(view.viewport.k !== 1 || view.viewport.x !== 0 || view.viewport.y !== 0) && (
            <button
              onClick={view.reset}
              title="Reset the view (or double-click the background)"
              className="mr-1 rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted transition-colors hover:border-control-hover hover:text-fg"
            >
              Reset view
            </button>
          )}
          {pinsApi.pinCount > 0 && (
            <button
              onClick={pinsApi.clearPins}
              title="Release every pinned node"
              className="mr-1 rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted transition-colors hover:border-control-hover hover:text-fg"
            >
              Unpin {pinsApi.pinCount}
            </button>
          )}
          {isFiltered && (
            // Only offered under a filter: with every type on, the layout already reflects
            // exactly what is drawn and re-laying out would move nodes for no reason.
            <button
              onClick={() => relayout(shown.map((l) => ({ a: l.a, b: l.b })))}
              disabled={pending}
              title="Recompute positions from the visible links only"
              className="mr-1 inline-flex items-center gap-1.5 rounded-lg border border-control bg-surface-2 px-2.5 py-1 text-[11.5px] text-muted transition-colors hover:border-control-hover hover:text-fg disabled:opacity-50"
            >
              {pending ? "Laying out…" : "Re-layout to visible"}
            </button>
          )}
          {LINK_TYPES.map((t) => (
            <button
              key={t}
              onClick={() => setEnabled((e) => ({ ...e, [t]: !e[t] }))}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11.5px] transition-colors",
                enabled[t] ? "border-control-hover bg-surface-3 text-fg" : "border-control bg-surface-2 text-faint",
              )}
            >
              <span className="h-2 w-2 rounded-full" style={{ background: LINK_META[t].color, opacity: enabled[t] ? 1 : 0.35 }} />
              {LINK_META[t].label}
            </button>
          ))}
          </div>
        }
      />

      <div className="relative min-h-0 flex-1 overflow-hidden">
        {failed ? (
          <PlannerError message={FETCH_FAILED} onRetry={() => void linksQ.refetch()} />
        ) : isLoading ? (
          <LoadingStep step={1} label="Fetching links" />
        ) : (
          <svg
            ref={view.svgRef}
            viewBox={`0 0 ${W} ${H}`}
            className={cn(
              "h-full w-full touch-none focus:outline-none",
              view.panning ? "cursor-grabbing" : "cursor-grab",
            )}
            role="application"
            tabIndex={0}
            aria-label={
              `Links graph: ${ids.length} nodes, ${shown.length} of ${links.length} links shown. ` +
              `Arrow keys move between nodes, Enter selects, Shift+Enter widens by one ring, ` +
              `Shift+arrows pan, Escape clears.`
            }
            onClick={() => setSel(null)}
            {...view.svgHandlers}
            onKeyDown={(event) => {
              kb.onKeyDown(event);
              if (ENDS.has(event.key) || (ARROWS.has(event.key) && !event.shiftKey)) {
                setMoves((n) => n + 1);
              }
            }}
          >
            <g
              transform={view.transform}
              style={{ transition: view.panning ? undefined : "transform 220ms ease" }}
            >
            {shown.map((l) => {
              const active = !hl || hl.edgeIds.has(l.id);
              const a = pos[l.a];
              const b = pos[l.b];
              if (!a || !b) return null;
              return (
                <line
                  key={l.id}
                  x1={a.x} y1={a.y} x2={b.x} y2={b.y}
                  stroke={LINK_META[l.type].color}
                  strokeWidth={sel?.kind === "link" && sel.id === l.id ? 3 : 2}
                  strokeOpacity={active ? 0.7 : 0.12}
                  className="cursor-pointer"
                  onClick={(e) => {
                    e.stopPropagation();
                    setSel({ kind: "link", id: l.id });
                  }}
                />
              );
            })}
            {ids.map((id) => {
              const p = pos[id];
              if (!p) return null;
              const active = !lit || lit.has(id);
              const kind = nodeKind(id);
              const color = nodeColor(id);
              const pinned = pinsApi.isPinned(id);
              const focused = kb.focusId === id;
              const isHover = hoverId === id;
              const selectedHere = sel?.kind === "node" && sel.id === id;
              const showLabel =
                view.viewport.k >= LINKS_LABEL_ZOOM ||
                selectedHere ||
                focused ||
                isHover ||
                find.matches.has(id);
              return (
                <g
                  key={id}
                  transform={`translate(${p.x},${p.y})`}
                  className={cn("focus:outline-none", pinned ? "cursor-grab" : "cursor-pointer")}
                  opacity={active ? 1 : 0.25}
                  role="button"
                  ref={kb.registerNode(id)}
                  tabIndex={NODE_TAB_INDEX}
                  aria-label={
                    `${kind} ${id}` +
                    (statusOf.get(id) ? `, ${STATUS_META[statusOf.get(id)!].label.toLowerCase()}` : "") +
                    `, ${degree[id] ?? 0} connections` +
                    (pinned ? ", pinned" : "")
                  }
                  aria-pressed={selectedHere}
                  onFocus={() => kb.setFocusId(id)}
                  onMouseEnter={() => setHoverId(id)}
                  onMouseLeave={() => setHoverId((h) => (h === id ? null : h))}
                  {...pinsApi.nodeHandlers(id)}
                  onClick={(e) => {
                    e.stopPropagation();
                    // A drag ends with a click on the same node; do not also select it.
                    if (pinsApi.consumedDrag()) return;
                    if (e.shiftKey && selectedHere) setDepth((d) => Math.min(4, d + 1));
                    else selectNode(id);
                  }}
                >
                  <circle r={isHover ? 10 : 8} fill={color} stroke="#0a0c0e" strokeWidth={2} />
                  {pinned && (
                    <circle r={11} fill="none" stroke="#8b949e" strokeWidth={1} opacity={0.55} />
                  )}
                  {/* One focus vocabulary: keyboard focus and selection wear the same ring. */}
                  {(selectedHere || focused) && (
                    <circle
                      r={12}
                      fill="none"
                      stroke={color}
                      strokeWidth={1.5}
                      opacity={focused ? 0.9 : 0.5}
                    />
                  )}
                  {showLabel && (
                    <text
                      x={12}
                      y={4}
                      fontSize={11}
                      fontFamily="IBM Plex Mono, monospace"
                      fill="#8b949e"
                      style={{ pointerEvents: "none" }}
                    >
                      {id}
                    </text>
                  )}
                </g>
              );
            })}
            </g>
          </svg>
        )}

        {!failed && !isLoading && (
          <>
            {firstPass && (
              <div className="pointer-events-none absolute left-1/2 top-3 -translate-x-1/2 rounded-lg border border-line bg-surface-3/90">
                <LoadingStep step={2} label={`Laying out ${ids.length} nodes`} />
              </div>
            )}
            {ids.length > 0 && (
              <div className="absolute right-4 top-3 flex flex-col items-end gap-2">
                <div className="flex items-center gap-1 rounded-lg border border-control bg-surface-2/95 p-0.5 text-[11.5px] text-muted">
                  <button
                    aria-label="Zoom out"
                    onClick={() => view.setViewport((v) => zoomAbout(v, 1 / ZOOM_STEP, W / 2, H / 2))}
                    className="rounded px-2 py-0.5 hover:text-fg"
                  >
                    −
                  </button>
                  <span aria-label="Zoom level" className="w-10 text-center font-mono text-[10.5px] text-faint">
                    {Math.round(view.viewport.k * 100)}%
                  </span>
                  <button
                    aria-label="Zoom in"
                    onClick={() => view.setViewport((v) => zoomAbout(v, ZOOM_STEP, W / 2, H / 2))}
                    className="rounded px-2 py-0.5 hover:text-fg"
                  >
                    +
                  </button>
                  <button
                    onClick={() => view.fitTo(ids.map((id) => pos[id]).filter(Boolean))}
                    title="Frame every node (double-click the background resets the view)"
                    className="rounded px-2 py-0.5 hover:text-fg"
                  >
                    Fit
                  </button>
                </div>
                <div
                  aria-label="Node legend"
                  className="flex flex-col gap-1 rounded-lg border border-line bg-surface-2/90 px-2.5 py-2 text-[10.5px] text-muted"
                >
                  {legend.map((st) => (
                    <span key={st} className="inline-flex items-center gap-1.5">
                      <span className="h-2 w-2 rounded-full" style={{ background: STATUS_META[st].color }} />
                      {STATUS_META[st].label}
                    </span>
                  ))}
                  {hasRequests && (
                    <span className="inline-flex items-center gap-1.5">
                      <span className="h-2 w-2 rounded-full" style={{ background: REQUEST_COLOR }} />
                      Request
                    </span>
                  )}
                </div>
              </div>
            )}
          </>
        )}

        {(selLink || (sel?.kind === "node")) && (
          <div className="absolute bottom-4 left-4 w-[320px] animate-fade rounded-[13px] border border-line-hover bg-surface-3/95 p-4 shadow-[0_20px_48px_rgba(0,0,0,0.5)]">
            {selLink ? (
              <>
                <div className="mb-1 flex items-center gap-2 font-mono text-[10px] uppercase tracking-wide" style={{ color: LINK_META[selLink.type].color }}>
                  <span className="h-1.5 w-1.5 rounded-full" style={{ background: LINK_META[selLink.type].color }} />
                  {LINK_META[selLink.type].label} · {Math.round(selLink.confidence * 100)}%
                </div>
                <div className="mb-1.5 font-mono text-[12px] text-fg-2">{selLink.a} ↔ {selLink.b}</div>
                <p className="text-body leading-relaxed text-muted">{selLink.reason}</p>
              </>
            ) : (
              <>
                <div className="mb-1 font-mono text-small text-faint">{(sel as { id: string }).id}</div>
                <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
                  {selNodeLinks.length} connection{selNodeLinks.length === 1 ? "" : "s"}
                </div>
                <div className="space-y-1.5">
                  {selNodeLinks.map((l) => (
                    <div key={l.id} className="flex items-center gap-2 text-[12px]">
                      <span className="h-1.5 w-1.5 flex-none rounded-full" style={{ background: LINK_META[l.type].color }} />
                      <span className="font-mono text-[10px] text-faint">
                        {l.a === (sel as { id: string }).id ? l.b : l.a}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-muted">{l.reason}</span>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
