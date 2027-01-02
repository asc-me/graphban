import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** GRPH-3683: the blocks beside the reading page's text, each loading on its own. */

const mocks = vi.hoisted(() => ({
  specPrd: vi.fn(), prdRequests: vi.fn(), prdVersions: vi.fn(), items: vi.fn(),
  requestRebaseline: vi.fn(), myMemberships: vi.fn(), specLibrary: vi.fn(), closeReport: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    specPrd: mocks.specPrd,
    prdRequests: mocks.prdRequests,
    prdVersions: mocks.prdVersions,
    items: mocks.items,
    requestRebaseline: mocks.requestRebaseline,
    myMemberships: mocks.myMemberships,
    specLibrary: mocks.specLibrary,
    closeReport: mocks.closeReport,
    prdFinalCheck: vi.fn(async () => ({ checks: [] })),
    prdRequestSuggestions: vi.fn(async () => []),
    prdRenumbers: vi.fn(async () => []),
    prdCoverage: vi.fn(async () => ({ sections: [] })),
  },
}));
vi.mock("@/features/activity/TargetActivity", () => ({ TargetActivity: () => null }));

const { PrdReadView } = await import("@/features/prds/PrdReadView");

const H = "sha256:" + "b".repeat(64);
const prd = {
  id: "GRPH-P1", project_id: "core", status: "approved", version: "v1.0", title: "T",
  body: "## Build\n\nBuild it.", linked: [], created_at: "", updated_at: "", cited_by: [], cited_by_state: "built",
};

const quiet = { prd_id: "GRPH-P1", status: "approved", version: "v1.0", content_hash: H, baseline_hash: null, baseline_version: null, design_set: null, specs: [], drafts: [] };

function show(extra: { body?: string; prd?: Record<string, unknown> } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PrdReadView prd={{ ...prd, ...extra.prd } as never} body={extra.body ?? prd.body} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  mocks.specPrd.mockResolvedValue(quiet);
  mocks.prdRequests.mockResolvedValue([]);
  mocks.prdVersions.mockResolvedValue([]);
  mocks.items.mockResolvedValue([]);
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  mocks.specLibrary.mockResolvedValue({ specs: [], ideas: [], documents_other: [] });
  mocks.closeReport.mockResolvedValue({});
});
afterEach(cleanup);

describe("blocks with nothing, and blocks that failed", () => {
  it("leaves out a block with nothing in it, and says so for one whose call failed, with a Retry for that block only", async () => {
    mocks.prdRequests.mockRejectedValue(new Error("down"));
    show();
    const failed = await screen.findByTestId("prd-side-requests");
    await waitFor(() => expect(failed).toHaveAttribute("data-state", "error"));
    expect(failed).toHaveTextContent("could not be read");
    // Nothing to show: absent, not an empty heading.
    expect(screen.queryByTestId("prd-side-items")).toBeNull();
    expect(screen.queryByTestId("prd-side-history")).toBeNull();
    expect(screen.queryByTestId("prd-side-design")).toBeNull();

    mocks.prdRequests.mockResolvedValue([]);
    const specCalls = mocks.specPrd.mock.calls.length;
    await userEvent.setup().click(within(failed).getByTestId("prd-side-requests-retry"));
    await waitFor(() => expect(mocks.prdRequests).toHaveBeenCalledTimes(2));
    expect(mocks.specPrd).toHaveBeenCalledTimes(specCalls);
    await waitFor(() => expect(screen.queryByTestId("prd-side-requests")).toBeNull());
  });
});

describe("linked items", () => {
  it("lists open items and keeps finished ones behind a count that opens them", async () => {
    mocks.items.mockResolvedValue([
      { id: "GRPH-1", title: "Open one", status: "next", prd_id: "GRPH-P1" },
      { id: "GRPH-2", title: "Shipped", status: "done", prd_id: "GRPH-P1" },
      { id: "GRPH-3", title: "Shipped too", status: "done", prd_id: "GRPH-P1" },
      { id: "GRPH-9", title: "Other PRD", status: "next", prd_id: "GRPH-P2" },
    ]);
    show();
    const block = await screen.findByTestId("prd-side-items");
    await waitFor(() => expect(within(block).getAllByTestId("prd-side-item")).toHaveLength(1));
    expect(block).toHaveTextContent("Open one");
    expect(block).not.toHaveTextContent("Shipped");
    const toggle = within(block).getByTestId("prd-side-done-toggle");
    expect(toggle).toHaveTextContent("2 finished");
    await userEvent.setup().click(toggle);
    expect(within(block).getAllByTestId("prd-side-item")).toHaveLength(3);
    expect(within(block).getByTestId("prd-side-done")).toHaveTextContent("Shipped too");
  });
});

describe("the Reference block", () => {
  it("shows the approved version and hash, and requests a rebaseline from a button, with no form above the text", async () => {
    mocks.specPrd.mockResolvedValue({ ...quiet, baseline_hash: H, baseline_version: "v1.0" });
    mocks.prdVersions.mockResolvedValue([{ id: 1, version: "v1.0", date: "2026-11-01", note: "", body: "", created_at: "" }]);
    mocks.requestRebaseline.mockResolvedValue({});
    show();
    const ref = await screen.findByTestId("prd-reference");
    await waitFor(() => expect(ref).toHaveTextContent("Version v1.0"));
    await within(ref).findByTestId("hash-baseline");
    await waitFor(() => expect(screen.getByTestId("prd-reference-date")).toHaveTextContent("2026-11-01"));
    // Not a bar over the text: nothing to fill in until the button is used.
    expect(screen.queryByLabelText("Rebaseline reason")).toBeNull();
    const text = screen.getByTestId("prd-read-text");
    expect(text.contains(screen.getByTestId("request-rebaseline"))).toBe(false);

    const user = userEvent.setup();
    await user.click(screen.getByTestId("request-rebaseline-open"));
    // With the dialog open the two still have their own names: the element a diagram links to, and the form.
    expect(screen.getAllByTestId("request-rebaseline")).toHaveLength(1);
    expect(screen.getByTestId("request-rebaseline")).toHaveAttribute("id", "request-rebaseline");
    expect(screen.getByTestId("request-rebaseline-dialog")).toContainElement(screen.getByTestId("request-rebaseline-form"));
    await user.type(screen.getByLabelText("Rebaseline reason"), "wrong number");
    await user.click(screen.getByRole("button", { name: "Request rebaseline" }));
    expect(mocks.requestRebaseline).toHaveBeenCalledWith("GRPH-P1", { reason_type: "correction", reason: "wrong number" });
  });

  it.each(["approved", "review", "draft", "closed"])("with status %s, says a PRD that never froze a baseline has none", async (status) => {
    mocks.specPrd.mockResolvedValue({ ...quiet, status });
    show({ prd: { status } });
    const ref = await screen.findByTestId("prd-reference");
    expect(await within(ref).findByTestId("no-baseline")).toHaveTextContent("no baseline");
    expect(screen.queryByTestId("hash-baseline")).toBeNull();
    expect(screen.queryByTestId("approved-line")).toBeNull();
    // The name Edit's facts band has: the same facts, in the column.
    expect(screen.getByTestId("spec-facts")).toContainElement(ref);
  });

  it("does not say there is no baseline when the facts could not be read", async () => {
    mocks.specPrd.mockRejectedValue(new Error("down"));
    show();
    const ref = await screen.findByTestId("prd-reference");
    await waitFor(() => expect(ref).toHaveAttribute("data-state", "error"));
    expect(screen.queryByTestId("no-baseline")).toBeNull();
    // Asking for a rebaseline needs no facts.
    expect(await screen.findByTestId("request-rebaseline-open")).toBeInTheDocument();
  });

  it("offers no rebaseline to a person who cannot write", async () => {
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "read" }]);
    show();
    await screen.findByTestId("prd-read-facts");
    await waitFor(() => expect(mocks.myMemberships).toHaveBeenCalled());
    expect(screen.queryByTestId("request-rebaseline-open")).toBeNull();
  });
});

describe("status lines on Read", () => {
  it("shows the live hash, the draft line and the approved line the facts band used to show", async () => {
    mocks.specPrd.mockResolvedValue({ ...quiet, status: "review", baseline_hash: H, baseline_version: "v1.0" });
    show({ prd: { status: "review" } });
    expect(await screen.findByTestId("hash-live")).toBeInTheDocument();

    cleanup();
    mocks.specPrd.mockResolvedValue({ ...quiet, status: "draft" });
    show({ prd: { status: "draft" } });
    expect(await screen.findByTestId("draft-line")).toHaveTextContent("A draft is not the spec");

    cleanup();
    mocks.specPrd.mockResolvedValue({ ...quiet, baseline_hash: H, baseline_version: "v1.0" });
    show();
    expect(await screen.findByTestId("approved-line")).toHaveTextContent("Saving writes the next draft");
  });
});

describe("specs", () => {
  it("mentions an idea that appears only in the unsaved text being read", async () => {
    mocks.specLibrary.mockResolvedValue({
      specs: [], documents_other: [],
      ideas: [{ id: "IDEA-1", slug: "billing-idea", title: "Billing idea" }],
    });
    show({ body: "## Build\n\nSee @doc:billing-idea." });
    const block = await screen.findByTestId("prd-side-specs");
    expect(await within(block).findByTestId("prd-specs-ideas")).toHaveTextContent("Billing idea");
  });

  it("says Specs could not be read when the library call fails, and Retry asks that library again", async () => {
    mocks.specLibrary.mockRejectedValue(new Error("down"));
    show();
    const failed = await screen.findByTestId("prd-side-specs");
    await waitFor(() => expect(failed).toHaveAttribute("data-state", "error"));
    expect(failed).toHaveTextContent("could not be read");
    mocks.specLibrary.mockResolvedValue({ specs: [], ideas: [], documents_other: [] });
    await userEvent.setup().click(within(failed).getByTestId("prd-side-specs-retry"));
    await waitFor(() => expect(mocks.specLibrary).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByTestId("prd-side-specs")).toBeNull());
  });
});

describe("a closed PRD", () => {
  it("says the live question could not be read when the facts call fails, and Retry asks again", async () => {
    mocks.specPrd.mockRejectedValue(new Error("down"));
    mocks.closeReport.mockResolvedValue({
      closed: { dispositions: [{ section: "S2", disposition: "deferred" }] },
    });
    show({ prd: { status: "closed" } });
    expect(await screen.findByTestId("closed-line")).toBeInTheDocument();
    const failed = await screen.findByTestId("prd-side-live");
    await waitFor(() => expect(failed).toHaveAttribute("data-state", "error"));
    expect(failed).toHaveTextContent("could not be read");
    expect(screen.queryByTestId("spec-live")).toBeNull();
    mocks.specPrd.mockResolvedValue({
      ...quiet, status: "closed",
      specs: [{ slug: "auth-flow", version: "1.0", relation: "changes", version_state: "approved" }],
    });
    await userEvent.setup().click(within(failed).getByTestId("prd-side-live-retry"));
    expect(await screen.findByTestId("spec-live-row")).toHaveTextContent("auth-flow@1.0");
  });
});

describe("history", () => {
  it("lists versions newest first and opens the comparison on selection", async () => {
    mocks.prdVersions.mockResolvedValue([
      { id: 1, version: "v1.0", date: "d1", note: "first", body: "old text", created_at: "" },
      { id: 2, version: "v1.1", date: "d2", note: "second", body: "## Build\n\nBuild it.", created_at: "" },
    ]);
    show();
    const block = await screen.findByTestId("prd-side-history");
    const rows = await within(block).findAllByRole("button");
    expect(rows[0]).toHaveTextContent("v1.1");
    await userEvent.setup().click(rows[1]);
    expect(block).toHaveTextContent("v1.0 → draft");
  });
});
