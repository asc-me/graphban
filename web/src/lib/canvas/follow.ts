/** Which drawn boxes a followed flow keeps bright, and where each step sits. */

import { representative } from "./collapse";
import { boxesInside, type CanvasDiagram, type CanvasFlow, type CanvasStep } from "./read";

/** Box and group ids a flow names in its steps. */
export function flowIds(flow: CanvasFlow): Set<string> {
  const ids = new Set<string>();
  for (const step of flow.steps) {
    ids.add(step.from);
    ids.add(step.to);
  }
  return ids;
}

/** True when this drawn box is in the flow, or a group that holds a box in it. */
export function drawnInFlow(
  diagram: CanvasDiagram,
  id: string,
  inFlow: ReadonlySet<string>,
): boolean {
  if (inFlow.has(id)) return true;
  if (!diagram.groups[id]) return false;
  return boxesInside(diagram, id).some((box) => inFlow.has(box));
}

/**
 * The closed group that stands for both ends of a step, or null when the ends
 * are drawn as themselves or sit in different groups.
 */
export function closedGroupOfStep(
  diagram: CanvasDiagram,
  step: CanvasStep,
  closed: ReadonlySet<string>,
): string | null {
  const from = representative(diagram, step.from, closed);
  const to = representative(diagram, step.to, closed);
  if (from !== to) return null;
  if (!closed.has(from) || !diagram.groups[from]) return null;
  return from;
}

/**
 * True when a step of the flow travels this drawn connection, in its direction.
 * Both ends sitting in the flow is not enough: two boxes in the flow can hold a
 * connection no step uses, and a step uses only the direction it writes.
 */
export function connectionInFlow(
  diagram: CanvasDiagram,
  flow: CanvasFlow,
  from: string,
  to: string,
  closed: ReadonlySet<string>,
): boolean {
  return flow.steps.some(
    (step) =>
      representative(diagram, step.from, closed) === from &&
      representative(diagram, step.to, closed) === to,
  );
}

/** Step numbers that land on this drawn box, in the order the flow writes them. */
export function numbersOnDrawn(
  diagram: CanvasDiagram,
  flow: CanvasFlow,
  drawnId: string,
  closed: ReadonlySet<string>,
): number[] {
  const numbers: number[] = [];
  for (const step of flow.steps) {
    const from = representative(diagram, step.from, closed);
    const to = representative(diagram, step.to, closed);
    if (from === drawnId || to === drawnId) numbers.push(step.number);
  }
  return numbers;
}
