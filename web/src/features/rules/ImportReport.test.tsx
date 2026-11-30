import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { ImportRunReport } from "@/lib/types";

import { ImportReport } from "./ImportReport";

vi.mock("@/lib/api", () => ({ api: { importRuns: vi.fn(), importRun: vi.fn(), adoptImportRun: vi.fn() } }));
vi.mock("@/features/ProjectContext", () => ({
  useProjectCtx: () => ({ activeId: "core", active: { id: "core" }, projects: [], setActiveId: () => {} }),
}));
vi.mock("./LibraryRuleControls", () => ({ useCanWriteRules: () => true }));

const report: ImportRunReport = {
  id: 3, project_id: "core", commit: "abc12345def", created_by: "alex", created_at: null,
  sources_read: [{ path: "CODEOWNERS" }],
  sources_unread: [{ path: "docs/adr/1.md", reason: "missing permission" }],
  findings: [
    { id: 10, bucket: "proposed", stage: "Plan", quote: "serialise migrations", source: { path: "CODEOWNERS", url: "https://x/CODEOWNERS" }, label: null, text: null, proposal_id: 7, guidance_id: null,
      proposal: { id: 7, status: "open" } as never },
    { id: 12, bucket: "proposed", stage: "Plan", quote: "uncited rule", source: { path: "CODEOWNERS" }, label: null, text: null, proposal_id: null, guidance_id: null, refused: "a proposal must cite its source", proposal: null },
    { id: 11, bucket: "external", stage: "Plan", quote: "CI required", source: { path: "CONTRIBUTING.md" }, label: null, text: null, proposal_id: null, guidance_id: null, proposal: null },
    { id: 13, bucket: "notice", stage: "Build", quote: "build.engine_evidence: no finding at c3 still supports it", source: { path: ".github/workflows/ci.yml" }, label: "source gone", text: "The rule is unchanged: only a person loosens or removes a rule.", proposal_id: null, guidance_id: null, proposal: null },
  ],
};

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.importRuns).mockResolvedValue([{ id: 3, commit: "abc", created_by: "alex", created_at: null, unread: 1 }]);
  vi.mocked(api.importRun).mockResolvedValue(report);
  vi.mocked(api.adoptImportRun).mockResolvedValue([]);
});

describe("ImportReport", () => {
  it("shows unread sources and buckets, lists refused findings apart, and has no adopt path of its own", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ImportReport />
      </QueryClientProvider>,
    );
    expect(await screen.findByText(/docs\/adr\/1.md — missing permission/)).toBeInTheDocument();
    expect(screen.getByText("Proposed rules")).toBeInTheDocument();
    expect(screen.getByText("EXTERNAL — held outside Graphban, not verified")).toBeInTheDocument();
    expect(screen.getByText("Drift (shown, never acted on)")).toBeInTheDocument();
    expect(screen.getByText("source gone:")).toBeInTheDocument();
    // The refused finding sits under "Refused" with its text, never inside the Proposed bucket.
    const refused = within(screen.getByTestId("import-refused"));
    expect(refused.getByText(/refused: a proposal must cite its source/)).toBeInTheDocument();
    expect(screen.getByLabelText("Stage Plan")).not.toHaveTextContent("uncited rule");
    // One adopt path: no checkbox, no batch bar here.
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /adopt/i })).toBeNull();
  });
});
