/**
 * GRPH-2157 — the item drawer says what the item is before its history, and the Fleet
 * roster leads with who is here now rather than who was here a month ago.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { rosterOrder } from "@/features/fleet/FleetView";
import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import type { FleetAgent, Item } from "@/lib/types";

const EVENTS = Array.from({ length: 10 }, (_, i) => ({
  id: `ev-${i}`, action: i === 0 ? "release_item" : "heartbeat", actor_id: "GRPH-A1",
  actor_label: "agent", ts: new Date(Date.now() - i * 60_000).toISOString(), meta: {},
}));

vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ activeId: "core", projects: [{ id: "core" }], active: { id: "core" } }),
}));
vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  const none = () => ({ data: undefined });
  return {
    ...actual,
    useShards: none,
    useLinks: none,
    useItems: none,
    useItem: () => ({ data: { id: "CORE-51", description: "What this item is." } }),
    useUpdateItem: () => ({ mutate: () => {} }),
    useEvents: () => ({ data: { results: EVENTS }, isLoading: false, isError: false }),
  };
});
vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => null }));
vi.mock("@/features/code/LinkedCode", () => ({ LinkedCode: () => null }));

afterEach(() => cleanup());

function renderDrawer() {
  const item = {
    id: "CORE-51", title: "An item", status: "next", tags: [], touchpoints: [],
    reporter: { name: "Agent", handle: "mcp" },
  } as unknown as Item;
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ItemDetailPanel item={item} open onClose={() => {}} onStatus={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("GRPH-2157 item drawer order", () => {
  it("puts the description before the activity log", () => {
    renderDrawer();
    const desc = screen.getByTestId("item-description-section");
    const activity = screen.getByTestId("target-activity");
    expect(desc.compareDocumentPosition(activity) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("shows 3 events and a 'show N more' control that reveals the rest", async () => {
    renderDrawer();
    expect(screen.getAllByTestId("target-activity-row")).toHaveLength(3);
    const more = screen.getByTestId("target-activity-more");
    expect(more).toHaveTextContent("Show 7 more");
    await userEvent.setup().click(more);
    expect(screen.getAllByTestId("target-activity-row")).toHaveLength(10);
    expect(screen.queryByTestId("target-activity-more")).not.toBeInTheDocument();
  });

  it("labels the reporter in the header, above the description", () => {
    renderDrawer();
    const rep = screen.getByTestId("item-reporter");
    expect(rep).toHaveTextContent("Reported by");
    expect(rep).toHaveTextContent("Agent");
    const desc = screen.getByTestId("item-description-section");
    expect(rep.compareDocumentPosition(desc) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("GRPH-2157 roster order", () => {
  const agent = (id: string, state: string, daysAgo: number | null) => ({
    id, key: id, state,
    last_seen_at: daysAgo === null ? null : new Date(Date.now() - daysAgo * 86_400_000).toISOString(),
  }) as unknown as FleetAgent;

  it("lists the online agent first, then offline by most recently seen", () => {
    const out = rosterOrder([
      agent("OLD", "offline", 61),
      agent("RECENT", "offline", 9),
      agent("LIVE", "working", 0),
    ]);
    expect(out.map((a) => a.id)).toEqual(["LIVE", "RECENT", "OLD"]);
  });

  it("keeps server order among online agents and puts never-seen offline last", () => {
    const out = rosterOrder([
      agent("NEVER", "offline", null),
      agent("B", "idle", 0),
      agent("GONE", "offline", 2),
      agent("A", "working", 0),
    ]);
    expect(out.map((a) => a.id)).toEqual(["B", "A", "GONE", "NEVER"]);
  });
});
