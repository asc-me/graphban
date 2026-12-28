import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { CodeEdge, CodeMap, CodeNode } from "@/lib/types";

/**
 * GRPH-3286. The code graph's SVG branch uses `useGraphKeyboard` and moves focus with
 * `preventScroll`, so an arrow can leave the focused node outside the zoomed view.
 *
 * A non-empty map is drawn on the canvas (`DETAIL_BUDGET` is 0), which follows the
 * listbox on its own camera. This test lifts the budget so the SVG branch — the one
 * with the `<g transform>` the defect names — actually mounts, and reads that transform
 * after the key. A source check cannot see a `setMoves` the handler no longer calls.
 */

const node = (path: string): CodeNode => ({
  id: path, path, kind: "file", name: path, lang: "py", summary: "", fresh: true,
});

const edge = (src: string, dst: string): CodeEdge => ({ src, dst, type: "imports" });

const MAP: CodeMap = {
  nodes: [node("a.py"), node("b.py"), node("far.py")],
  edges: [edge("a.py", "b.py")],
  node_count: 3,
  edge_count: 1,
  outbound: [],
};

vi.mock("@/lib/graph/galaxy", async (orig) => {
  const real = await orig<typeof import("@/lib/graph/galaxy")>();
  return { ...real, DETAIL_BUDGET: 800 };
});

vi.mock("@/lib/graph/layout", async (orig) => {
  const real = await orig<typeof import("@/lib/graph/layout")>();
  return {
    ...real,
    runLayout: (ids: string[]) =>
      Object.fromEntries(ids.map((id, i) => [id, { x: 80 + i * 120, y: 280 }])),
  };
});

vi.mock("@/features/ProjectContext", async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  useProjectCtx: () => ({ activeId: "prj_1", setActiveId: vi.fn() }),
}));

vi.mock("@/lib/queries", async (orig) => ({
  ...(await orig<Record<string, unknown>>()),
  useCodeMap: () => ({ data: MAP, isLoading: false, isError: false, refetch: vi.fn() }),
  useCodeAnalysis: () => ({ data: null, isLoading: false }),
  useFleetPresence: () => ({ data: null, isLoading: false }),
}));

beforeEach(() => {
  Element.prototype.scrollTo = Element.prototype.scrollTo ?? (() => {});
});

/** Where a node's hit disc sits in the view, after the graph's own pan and zoom. */
function placed(nodeEl: Element, svg: HTMLElement) {
  const [, , width, height] = svg.getAttribute("viewBox")!.split(" ").map(Number);
  const [vx, vy, k] = svg.querySelector("g")!.getAttribute("transform")!.match(/-?[\d.]+(?:e-?\d+)?/g)!.map(Number);
  const [nx, ny] = nodeEl.getAttribute("transform")!.match(/-?[\d.]+(?:e-?\d+)?/g)!.map(Number);
  // NODE_R in CodeGraphView: the disc the view is asked to keep on screen.
  const r = 12 * k;
  const cx = nx * k + vx;
  const cy = ny * k + vy;
  return { left: cx - r, top: cy - r, right: cx + r, bottom: cy + r, width, height };
}

function onScreen(at: ReturnType<typeof placed>) {
  return at.left >= -0.5 && at.top >= -0.5 && at.right <= at.width + 0.5 && at.bottom <= at.height + 0.5;
}

function press(key: string) {
  fireEvent.keyDown(document.activeElement ?? document.body, { key });
}

async function shown() {
  const { CodeGraphView } = await import("@/features/code/CodeGraphView");
  render(<CodeGraphView />);
  const svg = await screen.findByRole("application", { name: /^Code graph: 3 nodes/ });
  await within(svg).findByRole("button", { name: /^File a\.py/ });
  return svg;
}

describe("an arrow press keeps the focused node on screen (GRPH-3286)", () => {
  it("slides the zoomed view onto a node an arrow, Home or End press focuses", async () => {
    const svg = await shown();
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    const nodes = () => within(svg).getAllByRole("button");
    expect(nodes().some((nodeEl) => !onScreen(placed(nodeEl, svg)))).toBe(true);

    act(() => svg.focus());
    for (const key of ["End", "Home"]) {
      press(key);
      expect(onScreen(placed(document.activeElement!, svg))).toBe(true);
    }
    for (let i = 0; i < nodes().length; i++) {
      press("ArrowRight");
      expect(onScreen(placed(document.activeElement!, svg))).toBe(true);
    }
  });

  it("leaves the view alone when the node is already in it, and so does a click", async () => {
    const user = userEvent.setup();
    const svg = await shown();
    const transform = () => svg.querySelector("g")!.getAttribute("transform");
    const fit = transform();
    act(() => svg.focus());
    for (let i = 0; i < within(svg).getAllByRole("button").length; i++) press("ArrowRight");
    expect(transform()).toBe(fit);

    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    const zoomed = transform();
    const outside = within(svg).getAllByRole("button").find((nodeEl) => !onScreen(placed(nodeEl, svg)));
    expect(outside).toBeTruthy();
    await user.click(outside!);
    expect(document.activeElement).toBe(outside);
    expect(transform()).toBe(zoomed);
  });
});
