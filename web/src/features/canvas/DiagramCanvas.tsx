import * as React from "react";

import { layoutScene, readCanvasDiagram, visibleScene } from "@/lib/canvas";
import { useGraphViewport } from "@/lib/graph/useGraphViewport";
import {
  citationHref,
  splitLabel,
  type CitationVerdict,
} from "@/lib/markdown";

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
        if (!part.token) return <tspan key={i}>{part.text}</tspan>;
        const verdict = citationVerdicts?.[part.token.raw];
        const state = !verdict ? "unchecked" : verdict.resolved ? "resolved" : "unresolved";
        const reason = verdict?.reason?.trim() || "unresolved";
        return (
          <a
            key={i}
            href={citationHref(part.token)}
            data-citation={part.token.raw}
            data-citation-state={state}
            data-reason={state === "unresolved" ? reason : undefined}
          >
            <tspan>{part.token.raw}</tspan>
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

export function DiagramCanvas({
  source,
  citationVerdicts,
  header,
}: {
  source: string;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  header?: React.ReactNode;
}) {
  const diagram = React.useMemo(() => readCanvasDiagram(source), [source]);
  const [closed, setClosed] = React.useState<Set<string>>(() => new Set());
  React.useEffect(() => {
    setClosed(new Set());
  }, [source]);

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
  const view = useGraphViewport(width, height, { panAnywhere: true });

  if (!diagram || !scene || !layout) return null;

  const toggle = (id: string) => {
    setClosed((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <div data-testid="diagram-canvas" className="my-3 overflow-hidden rounded-lg border border-line-2 bg-surface-2">
      {header}
      <svg
        ref={view.svgRef}
        viewBox={`0 0 ${width} ${height}`}
        width="100%"
        role="img"
        aria-label="Diagram canvas"
        className="block h-[min(420px,70vh)] w-full touch-none"
        {...view.svgHandlers}
      >
        <g transform={view.transform}>
          {scene.boxes
            .filter((box) => box.kind === "group" && !box.closed)
            .map((box) => {
              const laid = layout.boxes[box.id];
              if (!laid) return null;
              return (
                <g key={`frame-${box.id}`} data-canvas-group={box.id} data-closed="false">
                  <rect
                    x={laid.x}
                    y={laid.y}
                    width={laid.w}
                    height={laid.h}
                    rx={8}
                    className="fill-surface stroke-line-2"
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
                </g>
              );
            })}
          {layout.connections.map((edge, i) => (
            <g
              // Two connections can join the same two boxes, so the place in the list is the key.
              key={`${i}:${edge.from}->${edge.to}`}
              data-canvas-connection=""
              data-from={edge.from}
              data-to={edge.to}
              data-joined={edge.joined}
            >
              <path
                d={edge.d}
                fill="none"
                className="stroke-fg-2"
                strokeWidth={1.5}
                markerEnd={`url(#${markerId})`}
              />
              {edge.label ? (
                <text
                  x={edge.labelX}
                  y={edge.labelY}
                  textAnchor={edge.labelAnchor}
                  fontSize={10}
                  className="fill-muted font-sans"
                >
                  {edge.label}
                </text>
              ) : null}
            </g>
          ))}
          {scene.boxes
            .filter((box) => box.kind === "box" || box.closed)
            .map((box) => {
              const laid = layout.boxes[box.id];
              if (!laid) return null;
              const closedGroup = box.kind === "group" && box.closed;
              return (
                <g
                  key={box.id}
                  data-canvas-box={box.kind === "box" ? box.id : undefined}
                  data-canvas-group={closedGroup ? box.id : undefined}
                  data-closed={closedGroup ? "true" : undefined}
                  data-box-count={closedGroup ? box.count : undefined}
                  style={{ cursor: closedGroup ? "pointer" : "default" }}
                  onClick={
                    closedGroup
                      ? (event) => {
                          event.stopPropagation();
                          toggle(box.id);
                        }
                      : undefined
                  }
                >
                  <rect
                    x={laid.x}
                    y={laid.y}
                    width={laid.w}
                    height={laid.h}
                    rx={6}
                    className={closedGroup ? "fill-surface-2 stroke-accent" : "fill-surface stroke-line-2"}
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
                </g>
              );
            })}
        </g>
        <defs>
          <marker id={markerId} markerWidth="8" markerHeight="8" refX="6" refY="4" orient="auto">
            <path d="M0,0 L8,4 L0,8 z" className="fill-fg-2" />
          </marker>
        </defs>
      </svg>
    </div>
  );
}
