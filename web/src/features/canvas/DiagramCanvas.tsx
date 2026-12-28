import * as React from "react";

import {
  closedGroupOfStep,
  drawnInFlow,
  flowIds,
  layoutScene,
  numbersOnDrawn,
  readCanvasDiagram,
  representative,
  visibleScene,
} from "@/lib/canvas";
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
  const [flowName, setFlowName] = React.useState<string | null>(null);
  const [stepIndex, setStepIndex] = React.useState(0);
  React.useEffect(() => {
    setClosed(new Set());
    setFlowName(null);
    setStepIndex(0);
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

  const flow = flowName ? diagram.flows.find((item) => item.name === flowName) ?? null : null;
  const inFlow = flow ? flowIds(flow) : null;
  const step = flow?.steps[stepIndex] ?? null;
  const insideGroup = step ? closedGroupOfStep(diagram, step, closed) : null;
  const dimmed = (id: string) => Boolean(inFlow && !drawnInFlow(diagram, id, inFlow));
  const numbers = (id: string) => (flow ? numbersOnDrawn(diagram, flow, id, closed) : []);
  const currentEnds = step
    ? new Set([
        representative(diagram, step.from, closed),
        representative(diagram, step.to, closed),
      ])
    : null;

  return (
    <div data-testid="diagram-canvas" className="my-3 overflow-hidden rounded-lg border border-line-2 bg-surface-2">
      {header}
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
              const faded = dimmed(box.id);
              return (
                <g
                  key={`frame-${box.id}`}
                  data-canvas-group={box.id}
                  data-closed="false"
                  data-dimmed={faded ? "true" : undefined}
                  opacity={faded ? 0.28 : 1}
                >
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
          {layout.connections.map((edge, i) => {
            const faded = Boolean(inFlow && (dimmed(edge.from) || dimmed(edge.to)));
            const onStep = Boolean(
              step &&
                ((representative(diagram, step.from, closed) === edge.from &&
                  representative(diagram, step.to, closed) === edge.to) ||
                  (representative(diagram, step.from, closed) === edge.to &&
                    representative(diagram, step.to, closed) === edge.from)),
            );
            return (
            <g
              // Two connections can join the same two boxes, so the place in the list is the key.
              key={`${i}:${edge.from}->${edge.to}`}
              data-canvas-connection=""
              data-from={edge.from}
              data-to={edge.to}
              data-joined={edge.joined}
              data-dimmed={faded ? "true" : undefined}
              data-flow-step={onStep ? String(step!.number) : undefined}
              opacity={faded ? 0.28 : 1}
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
          {scene.boxes
            .filter((box) => box.kind === "box" || box.closed)
            .map((box) => {
              const laid = layout.boxes[box.id];
              if (!laid) return null;
              const closedGroup = box.kind === "group" && box.closed;
              const faded = dimmed(box.id);
              const highlighted = closedGroup && insideGroup === box.id;
              const stepNumbers = numbers(box.id);
              const onCurrent = Boolean(currentEnds?.has(box.id));
              return (
                <g
                  key={box.id}
                  data-canvas-box={box.kind === "box" ? box.id : undefined}
                  data-canvas-group={closedGroup ? box.id : undefined}
                  data-closed={closedGroup ? "true" : undefined}
                  data-box-count={closedGroup ? box.count : undefined}
                  data-dimmed={faded ? "true" : undefined}
                  data-flow-highlight={highlighted ? "true" : undefined}
                  data-flow-numbers={stepNumbers.length ? stepNumbers.join(",") : undefined}
                  data-current-step={onCurrent ? "true" : undefined}
                  opacity={faded ? 0.28 : 1}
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
                    className={
                      highlighted || onCurrent || closedGroup
                        ? "fill-surface-2 stroke-accent"
                        : "fill-surface stroke-line-2"
                    }
                    strokeWidth={highlighted || onCurrent ? 2.5 : 1}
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
        <defs>
          <marker id={markerId} markerWidth="8" markerHeight="8" refX="6" refY="4" orient="auto">
            <path d="M0,0 L8,4 L0,8 z" className="fill-fg-2" />
          </marker>
        </defs>
      </svg>
    </div>
  );
}
