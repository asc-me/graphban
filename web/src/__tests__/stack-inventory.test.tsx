import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { InventoryLink } from "@/features/stack/InventoryLink";
import { api } from "@/lib/api";
import type { StackInventory } from "@/lib/types";

vi.mock("@/lib/api", () => ({
  api: {
    stackInventory: vi.fn(),
    downloadStackInventory: vi.fn(),
  },
}));

const kept: StackInventory = {
  project_id: "core",
  kept: true,
  head_sha: "bbbbbbbbbbbbbbbb",
  scan_id: "cs_abc",
  scanned_sha: "aaaaaaaaaaaaaaaa",
  scanned_at: "2026-12-27T10:15:00+00:00",
  components: 42,
  no_licence: 3,
  stale: false,
  stale_reasons: [],
  download_url: "/api/platform/stack/inventory/cs_abc?project_id=core",
};

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("InventoryLink (GRPH-3186)", () => {
  beforeEach(() => {
    vi.mocked(api.stackInventory).mockReset();
    vi.mocked(api.downloadStackInventory).mockReset();
    URL.createObjectURL = vi.fn(() => "blob:x");
    URL.revokeObjectURL = vi.fn();
  });

  it("shows the commit, time and totals beside the link, and no stale mark when fresh", async () => {
    vi.mocked(api.stackInventory).mockResolvedValue(kept);
    wrap(<InventoryLink projectId="core" />);
    const meta = await screen.findByTestId("stack-inventory-meta");
    expect(meta).toHaveTextContent("aaaaaaaaaaaa");
    expect(meta).toHaveTextContent("2026-12-27 10:15");
    expect(meta).toHaveTextContent("42 components");
    expect(meta).toHaveTextContent("3 with no licence");
    expect(screen.queryByTestId("stack-inventory-stale")).toBeNull();
  });

  it("marks a stale inventory and still downloads it with the reader's credential", async () => {
    vi.mocked(api.stackInventory).mockResolvedValue({
      ...kept,
      stale: true,
      stale_reasons: ["a later run did not complete (incomplete at bbbb)"],
    });
    vi.mocked(api.downloadStackInventory).mockResolvedValue('{"components":[]}');
    wrap(<InventoryLink projectId="core" />);
    expect(await screen.findByTestId("stack-inventory-stale")).toHaveTextContent(
      "a later run did not complete",
    );
    await userEvent.click(screen.getByTestId("stack-inventory-download"));
    await waitFor(() =>
      expect(api.downloadStackInventory).toHaveBeenCalledWith("core", "cs_abc"),
    );
    expect(URL.createObjectURL).toHaveBeenCalled();
    expect(screen.queryByTestId("stack-inventory-error")).toBeNull();
  });

  it("says no longer kept when the link was replaced, and shows a failed download", async () => {
    vi.mocked(api.stackInventory).mockResolvedValue(kept);
    vi.mocked(api.downloadStackInventory).mockRejectedValue(
      Object.assign(new Error("inventory no longer kept"), { status: 410 }),
    );
    wrap(<InventoryLink projectId="core" />);
    await userEvent.click(await screen.findByTestId("stack-inventory-download"));
    expect(await screen.findByTestId("stack-inventory-error")).toHaveTextContent(
      "inventory no longer kept",
    );
  });

  it("says none is kept when no complete run was recorded", async () => {
    vi.mocked(api.stackInventory).mockResolvedValue({
      project_id: "core",
      kept: false,
      head_sha: null,
    });
    wrap(<InventoryLink projectId="core" />);
    expect(await screen.findByTestId("stack-inventory-none")).toBeInTheDocument();
    expect(screen.queryByTestId("stack-inventory-download")).toBeNull();
  });
});
