import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { RegistrationStatusPanel, RegistrationStatusView } from "@/features/settings/RegistrationStatus";

const { statusSpy } = vi.hoisted(() => ({ statusSpy: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: { registrationStatus: statusSpy } }));

const BASE = {
  pending: 0, sent: 0, failed_count: 0, last_error: "", last_error_attempts: 0,
  next_attempt_at: null, failed: [],
};

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <RegistrationStatusPanel />
    </QueryClientProvider>,
  );
}

describe("RegistrationStatus (GRPH-2110)", () => {
  it("shows the pending count and the last error while the intake is down", () => {
    render(
      <RegistrationStatusView
        status={{ ...BASE, pending: 2, last_error: "ConnectError: no route to host",
          last_error_attempts: 3, next_attempt_at: "2026-12-01T12:04:00+00:00" }}
      />,
    );
    expect(screen.getByText("Pending").nextSibling?.textContent).toBe("2");
    expect(screen.getByTestId("registration-last-error").textContent).toContain(
      "ConnectError: no route to host",
    );
    expect(screen.getByText(/3 attempts so far/)).toBeTruthy();
  });

  it("lists refused rows with their reason", () => {
    render(
      <RegistrationStatusView
        status={{ ...BASE, failed_count: 1,
          failed: [{ id: 7, event: "registration", date: "2026-12-01", reason: "HTTP 422: bad email" }] }}
      />,
    );
    expect(screen.getByText(/Refused by the intake/)).toBeTruthy();
    expect(screen.getByText("HTTP 422: bad email")).toBeTruthy();
    expect(screen.queryByTestId("registration-last-error")).toBeNull();
  });

  it("a failed fetch is an error, never zero pending", async () => {
    statusSpy.mockRejectedValueOnce(new Error("500"));
    renderPanel();
    expect(await screen.findByText("Registration status unavailable")).toBeTruthy();
    expect(screen.queryByText("Pending")).toBeNull();
  });

  it("shows a non-admin the plain box-admin message, not a retryable failure (GRPH-3414)", async () => {
    statusSpy.mockRejectedValueOnce(Object.assign(
      new Error("Only the admin of this box can change its box-wide settings."), { status: 403 }));
    renderPanel();
    expect(await screen.findByRole("status")).toHaveTextContent("Only the box admin can change these settings");
    expect(screen.queryByText("Registration status unavailable")).toBeNull();
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull();
  });
});
