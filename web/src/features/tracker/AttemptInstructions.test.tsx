import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { AttemptInstructions } from "@/features/tracker/AttemptInstructions";
import { api } from "@/lib/api";

vi.mock("@/lib/api", () => ({
  api: { itemInstructions: vi.fn() },
}));

function show() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AttemptInstructions itemId="GRPH-1" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

it("shows the kept text for an attempt that recorded it", async () => {
  vi.mocked(api.itemInstructions).mockResolvedValue({
    item: "GRPH-1",
    attempts: [{ delegation_id: "dlg_a", recorded: true, hash: "abc", text: "Build the item.", skills: {} }],
  });
  show();
  expect(await screen.findByText("Build the item.")).toBeInTheDocument();
  expect(screen.queryByText("not recorded")).toBeNull();
});

it("says not recorded for an attempt with nothing kept", async () => {
  vi.mocked(api.itemInstructions).mockResolvedValue({
    item: "GRPH-1",
    attempts: [{ delegation_id: "dlg_b", recorded: false, hash: null, text: null, skills: {} }],
  });
  show();
  expect(await screen.findByTestId("attempt-not-recorded-dlg_b")).toHaveTextContent("not recorded");
});

it("says the instructions could not be read when attempts is missing", async () => {
  vi.mocked(api.itemInstructions).mockResolvedValue([] as never);
  show();
  expect(await screen.findByText("The instructions could not be read.")).toBeInTheDocument();
  expect(screen.queryByText("No attempts.")).toBeNull();
});
