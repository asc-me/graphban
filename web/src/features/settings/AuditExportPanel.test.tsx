/** Settings → Project → Auditor export (GRPH-3131): only a project owner or admin sees the
 * control, and it downloads the range they chose. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { AuditExportPanel, dayAfter } from "@/features/settings/AuditExportPanel";
import type { Project } from "@/lib/types";

const base: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
};

let role = "owner";
const auditExport = vi.fn(async (..._args: unknown[]) => "section,item\n");

vi.mock("@/lib/api", () => ({
  setActiveProjectId: vi.fn(),
  api: {
    projects: vi.fn(async () => [base]),
    me: vi.fn(async () => ({ id: "u1", name: "Alex", handle: "alex" })),
    members: vi.fn(async () => [{ user: { id: "u1", name: "Alex", handle: "alex" }, role, access: "write" }]),
    auditExport: (...args: unknown[]) => auditExport(...args),
  },
}));

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider>
          <AuditExportPanel />
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  auditExport.mockClear();
  globalThis.URL.createObjectURL = vi.fn(() => "blob:x");
  globalThis.URL.revokeObjectURL = vi.fn();
});

it.each(["owner", "admin"])("an %s sees the control and downloads the chosen days as CSV", async (r) => {
  role = r;
  renderPanel();
  const csv = await screen.findByRole("button", { name: "Download CSV" });
  const user = userEvent.setup();
  await user.clear(screen.getByLabelText("First day"));
  await user.type(screen.getByLabelText("First day"), "2026-12-01");
  await user.clear(screen.getByLabelText("Last day"));
  await user.type(screen.getByLabelText("Last day"), "2026-12-31");
  await user.click(csv);
  await waitFor(() =>
    expect(auditExport).toHaveBeenCalledWith("core", "2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z", "csv"),
  );
});

it("a member who is not an owner or admin does not see the control", async () => {
  role = "member";
  renderPanel();
  // Wait for the members query to settle, then the panel must still render nothing.
  await waitFor(() => expect(screen.queryByTestId("audit-export")).toBeNull());
  await new Promise((r) => setTimeout(r, 50));
  expect(screen.queryByTestId("audit-export")).toBeNull();
  expect(screen.queryByRole("button", { name: "Download CSV" })).toBeNull();
});

it("includes the last day by ending the range the day after", () => {
  expect(dayAfter("2026-02-28")).toBe("2026-03-01");
});
