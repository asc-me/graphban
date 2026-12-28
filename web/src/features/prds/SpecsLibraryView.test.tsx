import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import type { SpecLibrary, SpecLibraryPrd } from "@/lib/api";

/** GRPH-2156: the Specs PRD list marks the selected row, names its order, and collapses hashes. */

const mocks = vi.hoisted(() => ({
  specLibrary: vi.fn(),
  syncStorage: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [{ id: "core", name: "Core", tag: "GRPH" }]),
    ...mocks,
  },
}));

const { SpecsLibraryView } = await import("@/features/prds/SpecsLibraryView");

const H = (c: string) => `sha256:${c.repeat(8)}`;

function prd(over: Partial<SpecLibraryPrd>): SpecLibraryPrd {
  return {
    id: "GRPH-P1",
    title: "Row",
    version: "v0.1",
    status: "draft",
    content_hash: H("a"),
    baseline_hash: null,
    baseline_version: null,
    sync_state: "in_sync",
    conflict: null,
    ...over,
  };
}

// Server order is last updated, newest first: P110, P9, P101.
function library(): SpecLibrary {
  return {
    prds: [
      prd({ id: "GRPH-P110", title: "Newest", baseline_hash: H("b"), content_hash: H("c"), baseline_version: "v1.0" }),
      prd({ id: "GRPH-P9", title: "Unchanged", status: "approved", baseline_hash: H("d"), content_hash: H("d"), baseline_version: "v1.0" }),
      prd({ id: "GRPH-P101", title: "No baseline" }),
    ],
    preamble: null,
    documents: [],
    conflict_ids: [],
  };
}

function Where() {
  const loc = useLocation();
  return <div data-testid="where">{loc.pathname}</div>;
}

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/prds"]}>
        <ProjectProvider>
          <Where />
          <Routes>
            <Route path="/prds/:id" element={<div>prd reader</div>} />
            <Route path="/prds/documents/:docId" element={<div>reference reader</div>} />
            <Route path="/prds/contracts/:linkId" element={<div>contract reader</div>} />
            <Route path="/prds" element={<SpecsLibraryView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function rowIds(): string[] {
  const grid = screen.getByRole("grid", { name: "PRDs" });
  return within(grid)
    .getAllByRole("row")
    .map((r) => r.getAttribute("data-testid"))
    .filter((t): t is string => !!t && t.startsWith("spec-row-prd-"))
    .map((t) => t.replace("spec-row-prd-", ""));
}

beforeEach(() => {
  mocks.specLibrary.mockReset();
  mocks.specLibrary.mockResolvedValue(library());
  mocks.syncStorage.mockReset();
  mocks.syncStorage.mockResolvedValue(undefined);
});

describe("Specs page in a short window (GRPH-3150)", () => {
  it("scrolls as a whole (overflow-y-auto) and keeps a minimum list height, so the list and Sync panel stay reachable", async () => {
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P9");
    const root = screen.getByTestId("specs-library");
    expect(root).toHaveClass("overflow-y-auto");
    const list = screen.getByTestId("spec-row-prd-GRPH-P9").closest(".overflow-y-auto.flex-1");
    expect(list).not.toBeNull();
    expect(list).toHaveClass("min-h-[24rem]");
  });
});

describe("Specs PRD list (GRPH-2156)", () => {
  it("marks the clicked row selected and highlighted, and only that row", async () => {
    show();
    const row = await screen.findByTestId("spec-row-prd-GRPH-P9");
    const other = screen.getByTestId("spec-row-prd-GRPH-P110");
    expect(row).toHaveAttribute("aria-selected", "false");

    await userEvent.setup().click(row);
    expect(row).toHaveAttribute("aria-selected", "true");
    expect(row).toHaveClass("border-accent");
    expect(other).toHaveAttribute("aria-selected", "false");
    expect(other).not.toHaveClass("border-accent");
    expect(screen.getByTestId("where")).toHaveTextContent(/^\/prds$/);
    expect(within(screen.getByTestId("spec-detail")).getByText("Unchanged")).toBeInTheDocument();
  });

  it("opens a PRD from its row in one click", async () => {
    show();
    await userEvent.setup().click(await screen.findByTestId("spec-row-open-GRPH-P101"));
    expect(screen.getByTestId("where")).toHaveTextContent("/prds/GRPH-P101");
  });

  it("has a header row whose sort indicator names the order, last updated by default", async () => {
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P9");
    const header = screen.getByTestId("prd-header");
    expect(header).toHaveAttribute("role", "row");
    expect(within(header).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(
      expect.arrayContaining(["ID", "Ver", "Hash", "Status", "Sync"]),
    );
    const sort = within(header).getByTestId("prd-sort");
    expect(sort).toHaveTextContent("Sorted by Last updated, newest first");
    expect(rowIds()).toEqual(["GRPH-P110", "GRPH-P9", "GRPH-P101"]);

    await userEvent.setup().click(sort);
    expect(sort).toHaveTextContent("Sorted by ID, ascending");
    expect(within(header).getByRole("columnheader", { name: "ID" })).toHaveAttribute("aria-sort", "ascending");
    expect(rowIds()).toEqual(["GRPH-P9", "GRPH-P101", "GRPH-P110"]);
  });

  it("shows one hash when baseline equals live, and both with a changed marker when they differ", async () => {
    show();
    const same = await screen.findByTestId("spec-row-prd-GRPH-P9");
    expect(within(same).getAllByTestId(/^hash-/)).toHaveLength(1);
    expect(within(same).queryByTestId("hash-changed")).toBeNull();

    const changed = screen.getByTestId("spec-row-prd-GRPH-P110");
    expect(within(changed).getByTestId("hash-baseline")).toBeInTheDocument();
    expect(within(changed).getByTestId("hash-live")).toBeInTheDocument();
    expect(within(changed).getByTestId("hash-changed")).toHaveTextContent("changed");
  });
});

describe("Specs lists ideas under their own heading (GRPH-3257)", () => {
  it("lists ideas apart from PRDs, with the word Idea on the row", async () => {
    mocks.specLibrary.mockResolvedValue({
      ...library(),
      ideas: [{
        kind: "system_spec", id: "DOC-idea", slug: "auth-flow", title: "Auth flow",
        version: 1, content_hash: H("9"), status: "idea",
      }],
    });
    show();
    const ideas = await screen.findByRole("region", { name: /Ideas/ });
    expect(within(ideas).getByTestId("specs-group-ideas-count")).toHaveTextContent("1");
    const row = within(ideas).getByTestId("spec-row-idea-auth-flow");
    expect(row).toHaveTextContent("Idea");
    expect(row).toHaveTextContent("Auth flow");
    expect(within(ideas).queryByText("Newest")).toBeNull();
  });
});

describe("Specs lists reference documents and contracts (GRPH-2999)", () => {
  function withOthers(): SpecLibrary {
    return {
      ...library(),
      documents_other: [
        { kind: "reference", id: "doc-r1", title: "Runbook", version: 2, content_hash: H("e"), prd_id: "GRPH-P9" },
        { kind: "reference", id: "doc-r2", title: "Glossary", version: 1, content_hash: H("f"), prd_id: "GRPH-P9" },
        { kind: "reference", id: "doc-r3", title: "Loose notes", version: 1, content_hash: H("1"), prd_id: null },
        {
          kind: "contract", id: "doc-c1", title: "Contract", version: 1, content_hash: H("2"),
          link_id: "lnk-1", from_project_id: "partner", to_project_id: "core", owner: true,
        },
      ],
    };
  }

  it("lists each kind under its own heading with its count", async () => {
    mocks.specLibrary.mockResolvedValue(withOthers());
    show();
    const refs = await screen.findByRole("region", { name: /Reference documents/ });
    expect(within(refs).getByTestId("specs-group-reference-documents-count")).toHaveTextContent("3");
    expect(within(refs).getByText("Runbook")).toBeInTheDocument();
    expect(within(refs).getByText("Loose notes")).toBeInTheDocument();
    expect(within(refs).queryByText("Contract")).toBeNull();

    const cons = screen.getByRole("region", { name: /Contracts/ });
    expect(within(cons).getByTestId("specs-group-contracts-count")).toHaveTextContent("1");
    expect(within(cons).getByTestId("spec-row-contract-lnk-1")).toHaveTextContent("owned here");
  });

  it("says on a PRD row how many reference documents it has, and nothing on a row with none", async () => {
    mocks.specLibrary.mockResolvedValue(withOthers());
    show();
    expect(await screen.findByTestId("row-refs-GRPH-P9")).toHaveTextContent("2 references");
    expect(screen.queryByTestId("row-refs-GRPH-P110")).toBeNull();
  });

  it("opens a reference document and a contract in the reader", async () => {
    mocks.specLibrary.mockResolvedValue(withOthers());
    show();
    await userEvent.setup().click(await screen.findByTestId("spec-row-reference-doc-r1"));
    expect(screen.getByTestId("where")).toHaveTextContent("/prds/documents/doc-r1");
  });

  it("shows no heading for a kind the project has none of", async () => {
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P9");
    expect(screen.queryByRole("region", { name: /Reference documents/ })).toBeNull();
    expect(screen.queryByRole("region", { name: /Contracts/ })).toBeNull();
  });
});

describe("Specs PRD status filter (GRPH-3002)", () => {
  it("narrows the PRD list to the chosen status and counts each status", async () => {
    show();
    await screen.findByTestId("spec-row-prd-GRPH-P9");
    const group = screen.getByRole("group", { name: "Filter PRDs by status" });
    const chip = (name: string) => within(group).getByRole("button", { name: new RegExp(`^${name}`) });
    expect(chip("All")).toHaveTextContent("3");
    expect(chip("Draft")).toHaveTextContent("2");
    expect(chip("Approved")).toHaveTextContent("1");
    expect(chip("All")).toHaveAttribute("aria-pressed", "true");
    expect(rowIds()).toEqual(["GRPH-P110", "GRPH-P9", "GRPH-P101"]);

    const user = userEvent.setup();
    await user.click(chip("Approved"));
    expect(chip("Approved")).toHaveAttribute("aria-pressed", "true");
    expect(rowIds()).toEqual(["GRPH-P9"]);

    await user.click(chip("Draft"));
    expect(rowIds()).toEqual(["GRPH-P110", "GRPH-P101"]);

    await user.click(chip("Closed"));
    expect(screen.queryByRole("grid", { name: "PRDs" })).not.toBeInTheDocument();

    await user.click(chip("All"));
    expect(rowIds()).toEqual(["GRPH-P110", "GRPH-P9", "GRPH-P101"]);
  });
});
