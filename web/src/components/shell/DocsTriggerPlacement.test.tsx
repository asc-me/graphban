/**
 * GRPH-2138 — the floating docs (i) trigger never covers page controls: it is gone while the
 * item drawer is open, it stacks below every dialog overlay, and the shell's scroll container
 * reserves its corner so the last row of any page can scroll clear of it.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AppFrame } from "@/components/shell/AppFrame";
import { DocsReader } from "@/features/docs/DocsReader";
import { DOCS_TRIGGER, DOCS_TRIGGER_CLEARANCE } from "@/features/docs/trigger";
import { ItemDetailPanel } from "@/features/tracker/ItemDetailPanel";
import type { Item } from "@/lib/types";

vi.mock("@/features/ProjectContext", () => ({
  ProjectProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useProjectCtx: () => ({
    activeId: "core",
    projects: [{ id: "core" }],
    loading: false,
    active: { id: "core" },
    notFound: false,
  }),
}));
vi.mock("@/lib/queries", async () => {
  const actual = await vi.importActual<typeof import("@/lib/queries")>("@/lib/queries");
  const none = () => ({ data: undefined });
  return {
    ...actual,
    useShards: none,
    useLinks: none,
    useItems: none,
    useItem: none,
    useUpdateItem: () => ({ mutate: () => {} }),
  };
});
vi.mock("@/features/activity/TargetActivity", () => ({ TargetActivity: () => null }));
vi.mock("@/features/assistant/AssistantPanel", () => ({ AssistantPanel: () => null }));
vi.mock("@/features/code/LinkedCode", () => ({ LinkedCode: () => null }));
vi.mock("@/components/shell/ProjectBar", () => ({ ProjectBar: () => null }));
vi.mock("@/components/shell/AgentSidebar", () => ({ AgentSidebar: () => null }));
vi.mock("@/components/shell/CommandPalette", () => ({ CommandPalette: () => null }));
vi.mock("@/components/shell/LeftNav", () => ({ LeftNav: () => null, readSidebarCollapsed: () => false }));
vi.mock("@/components/shell/TopBar", () => ({ TopBar: () => null }));
vi.mock("@/features/tour/AppTour", () => ({ AppTour: () => null }));
vi.mock("@/features/onboarding/QuickStartDialog", () => ({
  QuickStartDialog: () => null,
  useQuickStart: () => ({ setupSettled: true }),
}));
vi.mock("@/lib/api", () => ({
  hasSession: () => true,
  api: {
    config: vi.fn(async () => ({ hosted_mode: false })),
    orgs: vi.fn(async () => []),
    onboarding: vi.fn(async () => ({ onboarding: { quickstart_finished_at: "t", tour_offered_at: "t" } })),
    markOnboarding: vi.fn(),
  },
}));

const TRIGGER = "Open docs for this page";

const item = {
  id: "CORE-1",
  title: "An item",
  status: "next",
  tags: [],
  touchpoints: [],
} as unknown as Item;

function qc() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

function drawer(open: boolean) {
  return (
    <QueryClientProvider client={qc()}>
      <MemoryRouter initialEntries={["/tracker"]}>
        <ItemDetailPanel item={item} open={open} onClose={() => {}} onStatus={() => {}} />
        <DocsReader />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

afterEach(() => cleanup());

describe("GRPH-2138 docs trigger placement", () => {
  it("is not rendered while the item drawer is open, and comes back when it closes", () => {
    const view = render(drawer(false));
    expect(screen.getByLabelText(TRIGGER)).toBeInTheDocument();
    view.rerender(drawer(true));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByLabelText(TRIGGER)).not.toBeInTheDocument();
    view.rerender(drawer(false));
    expect(screen.getByLabelText(TRIGGER)).toBeInTheDocument();
  });

  it("stacks below dialog overlays (z-50), never above them", () => {
    render(
      <MemoryRouter>
        <DocsReader />
      </MemoryRouter>,
    );
    const cls = screen.getByLabelText(TRIGGER).className;
    const z = /(?:^|\s)z-(?:\[(\d+)\]|(\d+))(?:\s|$)/.exec(cls);
    expect(z).not.toBeNull();
    expect(Number(z![1] ?? z![2])).toBeLessThan(50);
  });

  it("the shell's scroll container reserves the trigger's corner below the content", async () => {
    render(
      <QueryClientProvider client={qc()}>
        <MemoryRouter>
          <AppFrame />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const scroll = await screen.findByTestId("main-scroll");
    const reserved = parseFloat(scroll.style.paddingBottom);
    expect(reserved).toBe(DOCS_TRIGGER_CLEARANCE);
    // The button's top edge sits inside the reserved band.
    expect(reserved).toBeGreaterThanOrEqual(DOCS_TRIGGER.inset + DOCS_TRIGGER.size);
    const trigger = screen.getByLabelText(TRIGGER);
    expect(trigger).toHaveStyle({ bottom: `${DOCS_TRIGGER.inset}px`, height: `${DOCS_TRIGGER.size}px` });
  });
});
