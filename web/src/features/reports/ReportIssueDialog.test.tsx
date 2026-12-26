/**
 * The in-app report dialog asks for the component (GRPH-3130, GRPH-P87 Maintainer intake).
 *
 * The claim with teeth: the dialog cannot be sent until a component is picked — the button
 * is disabled and Enter in the title posts nothing — and once one is picked the report
 * carries it.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const srv = vi.hoisted(() => ({ posts: [] as unknown[] }));

vi.mock("@/lib/api", () => ({
  api: {
    upstreamConfig: vi.fn(async () => ({ enabled: true, target: "https://intake.example/api/public/requests" })),
    upstreamReport: vi.fn(async (body: unknown) => {
      srv.posts.push(body);
      return { ok: true, request_id: "REQ-1", duplicates: [] };
    }),
  },
}));

import { ReportIssueDialog } from "./ReportIssueDialog";

function mount() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ReportIssueDialog open onOpenChange={() => {}} />
    </QueryClientProvider>,
  );
}

describe("ReportIssueDialog component", () => {
  beforeEach(() => {
    srv.posts = [];
  });

  it("has no default component and cannot be sent until one is picked", async () => {
    const user = userEvent.setup();
    mount();
    const radios = await screen.findAllByRole("radio");
    expect(radios.map((r) => r.textContent)).toEqual(["Graphban", "Graphban Control", "Rules pack"]);
    for (const r of radios) expect(r).toHaveAttribute("aria-checked", "false");

    await user.type(screen.getByPlaceholderText("Short summary"), "Board freezes{Enter}");
    expect(screen.getByRole("button", { name: "Send report" })).toBeDisabled();
    expect(screen.getByText("Pick what this is about to send")).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 20));
    expect(srv.posts).toEqual([]);
  });

  it("sends the picked component with the report", async () => {
    const user = userEvent.setup();
    mount();
    await user.type(await screen.findByPlaceholderText("Short summary"), "Rule misfires");
    await user.click(screen.getByRole("radio", { name: "Rules pack" }));
    expect(screen.getByRole("radio", { name: "Rules pack" })).toHaveAttribute("aria-checked", "true");
    const send = screen.getByRole("button", { name: "Send report" });
    expect(send).toBeEnabled();
    await user.click(send);
    await waitFor(() => expect(srv.posts).toHaveLength(1));
    expect(srv.posts[0]).toMatchObject({ component: "gbr", type: "bug", title: "Rule misfires" });
    expect(await screen.findByText(/your report was sent \(REQ-1\)/)).toBeInTheDocument();
  });
});
