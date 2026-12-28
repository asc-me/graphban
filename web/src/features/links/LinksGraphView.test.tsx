import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import type { GraphLink, Item } from "@/lib/types";

/**
 * GRPH-2149: the Links page sat on "Loading graph…" for 10–20 s laying out ~2,000 items, done
 * included, then drew every id's label at once. These pin the three halves of the fix: open
 * work by default, a visible first pass while the layout runs, and labels gated on zoom.
 */

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [
      { id: "core", name: "Core", tag: "GRPH", accent: "#c6f24e", description: "" },
    ]),
    config: vi.fn(async () => ({ hosted_mode: false })),
    links: vi.fn(),
    items: vi.fn(),
  },
}));

// The real force layout over 1,500 nodes is the slow thing under test, not the thing to run in
// jsdom. Record what it is asked to lay out and place nodes trivially.
const layoutCalls: string[][] = [];
vi.mock("@/lib/graph/layout", async (orig) => {
  const real = await orig<typeof import("@/lib/graph/layout")>();
  return {
    ...real,
    runLayout: vi.fn((ids: string[]) => {
      layoutCalls.push(ids);
      return Object.fromEntries(ids.map((id, i) => [id, { x: 40 + (i % 40) * 20, y: 40 + Math.floor(i / 40) * 12 }]));
    }),
  };
});

import { api } from "@/lib/api";
import { LinksGraphView } from "./LinksGraphView";

const mocked = api as unknown as { links: ReturnType<typeof vi.fn>; items: ReturnType<typeof vi.fn> };

function item(id: string, status: Item["status"]): Item {
  return { id, status } as Item;
}

function link(id: number, a: string, b: string): GraphLink {
  return { id, a, b, type: "dependency", confidence: 1, reason: "r" };
}

/**
 * Open versus done is a count, not a wall clock (GRPH-1536). Layout is mocked;
 * the view still mounts a button per id, and a 1,500-node chain exceeded
 * vitest's 5s budget on the loaded frontend job (run 51001425008) while the
 * same test finished in 381ms alone. A short chain still proves done ids stay
 * out of the layout until Include done. Do not grow it back into a paint of
 * every done item, and do not raise the timeout to hide that.
 */
const OPEN = 4;
const DONE = 3;

function project() {
  const total = OPEN + DONE;
  const items: Item[] = [];
  for (let i = 1; i <= total; i++) items.push(item(`GRPH-${i}`, i <= OPEN ? "in_progress" : "done"));
  const links: GraphLink[] = [];
  for (let i = 1; i < total; i++) links.push(link(i, `GRPH-${i}`, `GRPH-${i + 1}`));
  return { items, links };
}

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <LinksGraphView />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** The graph once it has `n` nodes — before the project resolves it renders empty. */
const graph = (n: number) =>
  screen.findByRole("application", { name: new RegExp(`links graph: ${n} nodes`, "i") }, { timeout: 3000 });

beforeEach(() => {
  layoutCalls.length = 0;
  mocked.links.mockReset();
  mocked.items.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("open work by default (GRPH-2149)", () => {
  it("lays out only the open nodes, and Include done restores the rest", async () => {
    const { items, links } = project();
    mocked.links.mockResolvedValue(links);
    mocked.items.mockResolvedValue(items);
    show();

    await graph(OPEN);
    // Every layout run so far was over open work only — done never reached the layout.
    expect(layoutCalls.length).toBeGreaterThan(0);
    expect(layoutCalls.every((ids) => ids.length === OPEN)).toBe(true);
    expect(layoutCalls.at(-1)!.every((id) => Number(id.slice(5)) <= OPEN)).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: /include done/i }));
    await graph(OPEN + DONE);
    const restored = layoutCalls.at(-1)!;
    expect(restored).toHaveLength(OPEN + DONE);
    expect(restored.some((id) => Number(id.slice(5)) > OPEN)).toBe(true);
  });
});

describe("loading names its progress (GRPH-2149)", () => {
  it("shows step 1 while the links are fetched, never the bare text", async () => {
    mocked.links.mockReturnValue(new Promise(() => {}));
    mocked.items.mockResolvedValue([]);
    show();

    const bar = await screen.findByRole("progressbar", { name: /fetching links/i });
    expect(bar).toHaveAttribute("aria-valuetext", "Step 1 of 2: Fetching links");
    expect(screen.queryByText("Loading graph…")).not.toBeInTheDocument();
  });

  it("draws a first pass of every node while the worker lays out", async () => {
    // A worker that never answers: the layout stays pending for the life of the test.
    vi.stubGlobal(
      "Worker",
      class {
        onmessage: unknown = null;
        postMessage() {}
        terminate() {}
      },
    );
    mocked.links.mockResolvedValue([link(1, "GRPH-1", "GRPH-2"), link(2, "GRPH-2", "GRPH-3")]);
    mocked.items.mockResolvedValue([item("GRPH-1", "next"), item("GRPH-2", "next"), item("GRPH-3", "review")]);
    show();

    expect(await screen.findByRole("progressbar", { name: /laying out 3 nodes/i })).toBeInTheDocument();
    const svg = await graph(3);
    expect(within(svg).getAllByRole("button", { name: /^item GRPH-/ })).toHaveLength(3);
    expect(layoutCalls).toHaveLength(0);
  });
});

describe("labels wait for zoom (GRPH-2149)", () => {
  it("hides labels below the threshold, shows one on hover, and all once zoomed in", async () => {
    mocked.links.mockResolvedValue([link(1, "GRPH-1", "GRPH-2"), link(2, "GRPH-2", "GRPH-3")]);
    mocked.items.mockResolvedValue([item("GRPH-1", "next"), item("GRPH-2", "next"), item("GRPH-3", "next")]);
    show();

    const svg = await graph(3);
    const labels = () => svg.querySelectorAll("text");
    expect(labels()).toHaveLength(0);

    const node = within(svg).getByRole("button", { name: /^item GRPH-2/ });
    fireEvent.mouseEnter(node);
    expect([...labels()].map((t) => t.textContent)).toEqual(["GRPH-2"]);
    fireEvent.mouseLeave(node);
    expect(labels()).toHaveLength(0);

    // 1 → 1.25 → 1.5625 is still under the threshold; the third press crosses it.
    const zoomIn = screen.getByRole("button", { name: "Zoom in" });
    act(() => {
      fireEvent.click(zoomIn);
      fireEvent.click(zoomIn);
    });
    expect(labels()).toHaveLength(0);
    fireEvent.click(zoomIn);
    expect(labels()).toHaveLength(3);

    // Fit frames the nodes, and the legend names the status colour in use.
    fireEvent.click(screen.getByRole("button", { name: "Fit" }));
    expect(screen.getByLabelText("Node legend")).toHaveTextContent("Next");
  });
});

/** Where a node's focus ring sits in the view, after the graph's own pan and zoom. */
function placed(node: Element, svg: HTMLElement) {
  const [, , width, height] = svg.getAttribute("viewBox")!.split(" ").map(Number);
  const [vx, vy, k] = svg.querySelector("g")!.getAttribute("transform")!.match(/-?[\d.]+(?:e-?\d+)?/g)!.map(Number);
  const [nx, ny] = node.getAttribute("transform")!.match(/-?[\d.]+(?:e-?\d+)?/g)!.map(Number);
  // NODE_R in LinksGraphView: the ring the view is asked to keep on screen.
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

describe("an arrow press keeps the focused node on screen (GRPH-3286)", () => {
  async function shown() {
    mocked.links.mockResolvedValue([link(1, "GRPH-1", "GRPH-2"), link(2, "GRPH-2", "GRPH-3"), link(3, "GRPH-3", "GRPH-4")]);
    mocked.items.mockResolvedValue([
      item("GRPH-1", "next"),
      item("GRPH-2", "next"),
      item("GRPH-3", "next"),
      item("GRPH-4", "next"),
    ]);
    show();
    const svg = await graph(4);
    await within(svg).findByRole("button", { name: /^item GRPH-1/ });
    return svg;
  }

  it("slides the zoomed view onto a node an arrow, Home or End press focuses", async () => {
    const svg = await shown();
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    const nodes = () => within(svg).getAllByRole("button");
    expect(nodes().some((node) => !onScreen(placed(node, svg)))).toBe(true);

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
    const outside = within(svg).getAllByRole("button").find((node) => !onScreen(placed(node, svg)));
    expect(outside).toBeTruthy();
    await user.click(outside!);
    expect(document.activeElement).toBe(outside);
    expect(transform()).toBe(zoomed);
  });
});
