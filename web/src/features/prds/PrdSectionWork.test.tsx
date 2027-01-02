import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** GRPH-3684: what was built for each section, and Acceptance from Read. */

const mocks = vi.hoisted(() => ({ coverage: vi.fn(), items: vi.fn(), closeReport: vi.fn() }));

vi.mock("@/lib/api", () => ({
  api: {
    specPrd: vi.fn(async () => { throw new Error("down"); }),
    prdRequests: vi.fn(async () => { throw new Error("down"); }),
    prdVersions: vi.fn(async () => { throw new Error("down"); }),
    prdRenumbers: vi.fn(async () => { throw new Error("down"); }),
    specLibrary: vi.fn(async () => { throw new Error("down"); }),
    myMemberships: vi.fn(async () => { throw new Error("down"); }),
    prdCoverage: mocks.coverage,
    items: mocks.items,
    closeReport: mocks.closeReport,
    prd: vi.fn(async () => ({ id: "P1", title: "A PRD", status: "closed", project_id: "pr" })),
    prdEvidence: vi.fn(async () => { throw new Error("down"); }),
    auditCoverage: vi.fn(async () => { throw new Error("down"); }),
    prdCompleteness: vi.fn(async () => { throw new Error("down"); }),
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
  },
}));

const { PrdReadView } = await import("@/features/prds/PrdReadView");
const { PrdAcceptanceView } = await import("@/features/prds/AcceptancePanel");

const sec = (o: object) => ({ section: "", implementable: true, item_count: 0, done: 0, resolved: 0, item_ids: [], ...o });
const body = "# T\n\n## Problem\n\nwhy\n\n## Build\n\nhow\n\n## Ship\n\nlast";

function show(status: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PrdReadView prd={{ id: "P1", status, project_id: "pr" } as never} body={body} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  mocks.coverage.mockResolvedValue({
    sections: [
      sec({ section: "Problem", implementable: false }),
      sec({ section: "Build", item_count: 5, done: 3, item_ids: ["I1"] }),
      sec({ section: "Ship" }),
    ],
  });
  mocks.items.mockResolvedValue([{ id: "I1", title: "Do it", status: "done", project_id: "pr" }]);
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe("chips", () => {
  it("shows done of total, no items yet, and nothing on framing", async () => {
    show("approved");
    const chips = await screen.findAllByTestId("prd-section-chip");
    expect(chips.map((c) => c.textContent)).toEqual(["3 of 5 done", "no items yet"]);
    expect(chips.map((c) => c.dataset.section)).toEqual(["Build", "Ship"]);
  });

  it("shows none before approval", async () => {
    show("draft");
    await screen.findByRole("heading", { name: "Build" });
    expect(screen.queryByTestId("prd-section-chip")).toBeNull();
  });

  it("shows no chip and says coverage could not be read when the call fails", async () => {
    mocks.coverage.mockRejectedValue(new Error("boom"));
    show("approved");
    await waitFor(() => expect(screen.getByTestId("prd-coverage-line").textContent).toMatch(/Coverage could not be read/));
    expect(screen.queryByTestId("prd-section-chip")).toBeNull();
    expect(screen.getByTestId("prd-coverage-retry")).toBeTruthy();
  });
});

describe("the panel", () => {
  it("opens the section's items, and Escape returns focus to the chip", async () => {
    const user = userEvent.setup();
    show("approved");
    const chip = (await screen.findAllByTestId("prd-section-chip"))[0];
    await user.click(chip);
    expect((await screen.findAllByTestId("prd-section-item")).length).toBe(1);
    expect(screen.getByText("Do it")).toBeTruthy();
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("prd-section-panel")).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(chip));
  });
});

describe("Acceptance", () => {
  it("opens from Read on a closed PRD", async () => {
    mocks.closeReport.mockResolvedValue({ governed: false });
    const user = userEvent.setup();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={["/prds/P1"]}>
          <Routes>
            <Route path="/prds/:id" element={<PrdReadView prd={{ id: "P1", status: "closed", project_id: "pr" } as never} body={body} />} />
            <Route path="/prds/:id/acceptance" element={<PrdAcceptanceView />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await user.click(await screen.findByTestId("prd-acceptance-link"));
    expect(await screen.findByTestId("prd-acceptance-page")).toBeTruthy();
    expect(screen.getByTestId("prd-acceptance-back")).toBeTruthy();
  });
});
