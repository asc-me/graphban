/**
 * GRPH-3485: the type is set and changed on the task page, `performance` is one of the
 * four, and a type change the server refuses says why instead of snapping back silently.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import { NewItemDialog } from "@/features/tracker/NewItemDialog";
import type { Item } from "@/lib/types";

const project = {
  id: "core", name: "Core", accent: "#a78bfa", visibility: "private", description: "",
  share_global_memory: false, auto_extract: true, mcp_enabled: true, embed_model: "",
};

const updateItem = vi.fn();

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [project]),
    me: vi.fn(async () => ({ name: "Alex" })),
    prds: vi.fn(async () => []),
    items: vi.fn(async () => []),
    shards: vi.fn(async () => []),
    links: vi.fn(async () => []),
    line: vi.fn(async () => null),
    item: vi.fn(async () => ({ id: "CORE-51", description: "What this item is.", evidence: [] })),
    events: vi.fn(async () => ({ results: [] })),
    createItem: vi.fn(async () => ({ id: "CORE-52" })),
    updateItem: (...args: unknown[]) => updateItem(...args),
  },
}));
vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => null }));
vi.mock("@/features/code/LinkedCode", () => ({ LinkedCode: () => null }));
vi.mock("@/features/activity/TargetActivity", () => ({ TargetActivity: () => null }));

beforeEach(() => {
  updateItem.mockReset();
  updateItem.mockImplementation(async (id: string, body: object) => ({ id, ...body }));
});
afterEach(() => cleanup());

function wrap(node: React.ReactNode) {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <ProjectProvider>{node}</ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function panel(kind: Item["kind"]) {
  const item = {
    id: "CORE-51", title: "An item", status: "backlog", tags: [], touchpoints: [], kind,
    reporter: { name: "Agent", handle: "mcp" },
  } as unknown as Item;
  wrap(<ItemDetailPanel item={item} open onClose={() => {}} onStatus={() => {}} />);
}

describe("GRPH-3485 the type on the task page", () => {
  it("shows a task with no type as Not recorded and offers the four types", async () => {
    panel("");
    const select = (await screen.findByTestId("item-kind")) as HTMLSelectElement;
    expect(select.value).toBe("");
    expect(Array.from(select.options).map((o) => [o.value, o.textContent])).toEqual([
      ["", "Not recorded"], ["feature", "Feature"], ["fix", "Fix"],
      ["performance", "Performance"], ["chore", "Chore"],
    ]);
  });

  it("sets the type, changes it, and clears it back to not recorded", async () => {
    const user = userEvent.setup();
    panel("");
    const select = await screen.findByTestId("item-kind");
    await user.selectOptions(select, "performance");
    await waitFor(() => expect(updateItem).toHaveBeenLastCalledWith("CORE-51", { kind: "performance" }));
    await user.selectOptions(select, "chore");
    await waitFor(() => expect(updateItem).toHaveBeenLastCalledWith("CORE-51", { kind: "chore" }));
    await user.selectOptions(select, "");
    await waitFor(() => expect(updateItem).toHaveBeenLastCalledWith("CORE-51", { kind: "" }));
    expect(screen.queryByTestId("item-kind-refusal")).not.toBeInTheDocument();
  });

  it("shows the type the task already has", async () => {
    panel("performance");
    expect(((await screen.findByTestId("item-kind")) as HTMLSelectElement).value).toBe("performance");
  });

  it("says why when the server refuses the change, and clears it on the next change", async () => {
    const user = userEvent.setup();
    updateItem.mockRejectedValueOnce(
      new Error(JSON.stringify({ detail: "a fix needs a scope: it has neither prd_id nor line_id" })),
    );
    panel("feature");
    const select = await screen.findByTestId("item-kind");
    await user.selectOptions(select, "fix");
    expect(await screen.findByTestId("item-kind-refusal")).toHaveTextContent(
      "a fix needs a scope: it has neither prd_id nor line_id",
    );
    expect(screen.getByRole("alert")).toBe(screen.getByTestId("item-kind-refusal"));
    await user.selectOptions(select, "performance");
    await waitFor(() => expect(screen.queryByTestId("item-kind-refusal")).not.toBeInTheDocument());
  });
});

describe("GRPH-3485 performance in the new-task dialog", () => {
  it("offers Performance and files the task with it", async () => {
    const { api } = await import("@/lib/api");
    const user = userEvent.setup();
    wrap(<NewItemDialog />);
    await user.click(await screen.findByRole("button", { name: /New item/ }));
    await user.type(screen.getByPlaceholderText("Title"), "Faster list");
    await user.selectOptions(screen.getByLabelText("Kind"), "performance");
    await user.click(screen.getByRole("button", { name: "Create item" }));
    await waitFor(() => expect(api.createItem).toHaveBeenCalled());
    expect(vi.mocked(api.createItem).mock.calls[0][1]).toMatchObject({ kind: "performance" });
  });
});
