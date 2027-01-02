import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { api } from "@/lib/api";
import type { Item, ItemPiece } from "@/lib/types";

/** GRPH-2840: the item page shows a block's pieces as done, running or waiting. */

const BLOCK = 'Build it.\n\n```block\n{"pieces": []}\n```\n';
const row = {
  id: "AL-1", title: "A block", project_id: "core", status: "in_progress", tags: [], touchpoints: [], effort: 0,
  blocker: "", reporter: null, pr: null, claimed_by: null, fidelity: "low", reach: "repo", kind: "feature",
} as unknown as Item;
let description = BLOCK;
const piece = (o: Partial<ItemPiece>): ItemPiece => ({
  id: "P1", key: "AL-1/P1", job: "add the field", touchpoints: [], state: "waiting", tier: null, vendor: null,
  model: null, by: null, attempts: 0, tokens_in: null, tokens_out: null, tokens_reported: 0, commits: [],
  returned: null, outcome: null, ...o,
});

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", accent: "#a78bfa" }]),
    me: vi.fn(async () => ({ name: "A B" })),
    items: vi.fn(async () => [row]),
    item: vi.fn(async () => ({ ...row, description, evidence: [] })),
    itemPieces: vi.fn(),
    itemInstructions: vi.fn(async () => ({ item: "AL-1", attempts: [] })),
    shards: vi.fn(async () => []),
    links: vi.fn(async () => []),
    assistantProviders: vi.fn(async () => ({ providers: [] })),
    assistantThreads: vi.fn(async () => []),
  },
}));

function show() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <ProjectProvider>
          <ItemDetailPanel item={row} open onClose={() => {}} onStatus={() => {}} />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
  description = BLOCK;
});

it("shows each piece's state, tier, model, attempts and tokens", async () => {
  vi.mocked(api.itemPieces).mockResolvedValue({
    item: "AL-1", counts: { done: 1, running: 1, waiting: 2 },
    pieces: [
      piece({ state: "done", tier: "cheap", model: "haiku", by: "subagent", attempts: 2, tokens_in: 1000, tokens_out: 234, tokens_reported: 1 }),
      piece({ id: "P2", state: "running", tier: "cheap", model: "haiku", by: "subagent", attempts: 1 }),
      piece({ id: "P3", returned: "docs/x.md has to change", attempts: 1 }),
      piece({ id: "P4" }),
    ],
  });
  show();
  expect(await screen.findByTestId("piece-counts")).toHaveTextContent("1 done · 1 running · 2 waiting");
  const first = screen.getByTestId("piece-P1");
  expect(first).toHaveTextContent("done");
  expect(first).toHaveTextContent("tier cheap · haiku · 2 attempts · 1,234 tokens (1 of 2 attempts reported)");
  expect(screen.getByTestId("piece-P2")).toHaveTextContent("running");
  expect(screen.getByTestId("piece-P2")).toHaveTextContent("tokens not reported");
  expect(screen.getByTestId("piece-P3")).toHaveTextContent("Came back: docs/x.md has to change");
  expect(screen.getByTestId("piece-P4")).toHaveTextContent("waiting");
  expect(screen.getByTestId("piece-P4")).not.toHaveTextContent("tokens");
});

it("says a block whose record cannot be read has pieces nobody knows", async () => {
  vi.mocked(api.itemPieces).mockResolvedValue({ item: "AL-1", pieces: [], counts: { done: 0, running: 0, waiting: 0 } });
  show();
  expect(await screen.findByText(/block record cannot be read/)).toBeInTheDocument();
  expect(screen.queryByTestId("piece-counts")).toBeNull();
});

it("asks for no pieces on a plain item", async () => {
  description = "Just do it.";
  show();
  expect(await screen.findByText("Just do it.")).toBeInTheDocument();
  expect(screen.queryByTestId("item-pieces")).toBeNull();
  expect(api.itemPieces).not.toHaveBeenCalled();
});
