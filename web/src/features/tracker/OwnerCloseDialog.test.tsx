import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { OwnerCloseDialog } from "@/features/tracker/OwnerCloseDialog";
import { api } from "@/lib/api";
import type { Item } from "@/lib/types";

const projectId = "agentledger";

const closing = {
  id: "GRPH-2567",
  title: "closing 2596",
  status: "in_progress",
  project_id: projectId,
} as unknown as Item;

const items = [
  closing,
  { id: "GRPH-2596", title: "the replacement", status: "done", project_id: projectId },
  { id: "GRPH-12596", title: "also has those digits", status: "done", project_id: projectId },
  { id: "GRPH-100", title: "still open", status: "next", project_id: projectId },
] as unknown as Item[];

const prds = [{ id: "GRPH-P75", title: "Successor spec", status: "approved" }];

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <OwnerCloseDialog item={closing} open onClose={() => {}} />
    </QueryClientProvider>,
  );
}

describe("OwnerCloseDialog target field", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api, "item").mockResolvedValue({ ...closing, evidence: [] } as never);
    vi.spyOn(api, "items").mockResolvedValue(items);
    vi.spyOn(api, "prds").mockResolvedValue(prds as never);
  });

  it("types 2596, picks GRPH-2596, and submits that key", async () => {
    const user = userEvent.setup();
    const spy = vi.spyOn(api, "resolveItem").mockResolvedValue(closing);
    mount();
    await user.click(screen.getByRole("radio", { name: "Superseded" }));
    const field = screen.getByRole("combobox", { name: "Superseded by" });
    await user.type(field, "2596");
    const match = await screen.findByRole("option", { name: /GRPH-2596/ });
    expect(match).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("listbox", { name: "Items and PRDs" })).toBeTruthy();
    expect(screen.queryByRole("option", { name: /GRPH-2567/ })).not.toBeInTheDocument();
    const neighbor = screen.getByRole("option", { name: /GRPH-12596/ });
    await user.keyboard("{ArrowDown}");
    expect(neighbor).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{ArrowUp}");
    expect(match).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(field).toHaveValue("GRPH-2596");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("what replaced it, in one line"), "replaced by the new item");
    await user.click(screen.getByRole("button", { name: "Close as superseded" }));
    await waitFor(() =>
      expect(spy).toHaveBeenCalledWith("GRPH-2567", {
        kind: "superseded",
        of: "GRPH-2596",
        reason: "replaced by the new item",
      }),
    );
  });

  it("closes the list on Escape and leaves the dialog open", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(screen.getByRole("radio", { name: "Superseded" }));
    await user.type(screen.getByRole("combobox", { name: "Superseded by" }), "2596");
    expect(await screen.findByRole("listbox")).toBeTruthy();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("shows an unfinished duplicate and does not pick it", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(screen.getByRole("radio", { name: "Duplicate" }));
    const field = screen.getByRole("combobox", { name: "Duplicate of" });
    await user.type(field, "100");
    const openItem = await screen.findByRole("option", { name: /GRPH-100/ });
    expect(openItem).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("option", { name: /GRPH-P75/ })).not.toBeInTheDocument();
    await user.keyboard("{Enter}");
    expect(field).toHaveValue("100");
  });

  it("lists a PRD for superseded and fills its key", async () => {
    const user = userEvent.setup();
    mount();
    await user.click(screen.getByRole("radio", { name: "Superseded" }));
    const field = screen.getByRole("combobox", { name: "Superseded by" });
    await user.type(field, "P75");
    const prd = await screen.findByRole("option", { name: /GRPH-P75/ });
    await user.click(prd);
    expect(field).toHaveValue("GRPH-P75");
  });

  it("says the item list failed instead of claiming nothing matches", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "items").mockRejectedValue(new Error("down"));
    mount();
    await user.click(screen.getByRole("radio", { name: "Superseded" }));
    await user.type(screen.getByRole("combobox", { name: "Superseded by" }), "2596");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load items.");
    expect(screen.queryByText(/Nothing matches/)).not.toBeInTheDocument();
  });
});
