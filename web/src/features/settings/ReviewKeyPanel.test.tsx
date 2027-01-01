/** Settings → Project → Review key (GRPH-3504): counts, drains, and switching the level. */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";

import { ProjectProvider } from "@/features/ProjectContext";
import { ReviewKeyPanel } from "@/features/settings/ReviewKeyPanel";
import type { Project, ReviewKeySetting } from "@/lib/types";

const project: Project = {
  id: "core", tag: "CORE", name: "core", accent: "#c6f24e",
  visibility: "private", description: "", share_global_memory: false, auto_extract: true,
  mcp_enabled: true, embed_model: "", memory_auto_reject: true, memory_write_mode: "review",
  memory_llm_judge: false, agent_adjudication: false, allow_self_review: false,
  credential_id: null, model_override: "",
};
const data: ReviewKeySetting = {
  level: "advise", days: 14, same: 9, different: 3, not_recorded: 2,
  same_key_drains: [{ drain: "main", reviews: 9 }],
};

const api = vi.hoisted(() => ({
  projects: vi.fn(), reviewKey: vi.fn(), setReviewKey: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api, hasSession: () => true, setActiveProjectId: vi.fn() }));

beforeEach(() => {
  api.projects.mockResolvedValue([project]);
  api.reviewKey.mockResolvedValue(data);
  api.setReviewKey.mockResolvedValue({ ...data, level: "enforce" });
});

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ProjectProvider><ReviewKeyPanel /></ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("shows the counts and the drains, and switches to enforce", async () => {
  renderPanel();
  expect(await screen.findByText(/9 on the same key, 3 on a different key, 2 not recorded/)).toBeTruthy();
  expect(screen.getByText(/main: 9 same-key reviews/)).toBeTruthy();
  await userEvent.click(screen.getByRole("button", { name: "Enforce" }));
  await waitFor(() => expect(api.setReviewKey).toHaveBeenCalledWith("core", "enforce"));
  await waitFor(() => expect(screen.getByRole("button", { name: "Enforce" }).getAttribute("aria-pressed")).toBe("true"));
});
