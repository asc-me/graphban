/**
 * GRPH-2107: the license box on sign-up and invite sign-up, and the accept screen every app
 * route redirects to until an account agrees to the license version that ships now.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { User } from "@/lib/types";

const auth = vi.hoisted(() => ({
  user: null as unknown,
  login: vi.fn(),
  register: vi.fn(),
  logout: vi.fn(),
  setUser: vi.fn(),
}));

vi.mock("@/features/auth/AuthContext", async (orig) => {
  const actual = await orig<typeof import("@/features/auth/AuthContext")>();
  return {
    ...actual,
    useAuth: () => ({
      user: auth.user,
      loading: false,
      login: auth.login,
      register: auth.register,
      logout: auth.logout,
      setUser: auth.setUser,
      completePasswordReset: vi.fn(),
    }),
  };
});

/** The 422 the API answers for an unticked box (backend/app/routers/auth.py `register`). */
const refusal = () =>
  new Error(
    JSON.stringify({
      detail: {
        field: "accept_license",
        code: "license_required",
        message: "You must agree to the license terms to create an account.",
      },
    }),
  );

const stale: User = {
  id: "u1",
  name: "Ann",
  handle: "ann",
  email: "ann@example.org",
  avatar: "#a78bfa",
  initials: "A",
  license_version_accepted: null,
  license_accepted_at: null,
  license_version_current: "FSL-1.1-Apache-2.0/2026-07-21",
  license_current: false,
};

function wrap(ui: React.ReactNode, at = "/") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[at]}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  auth.user = null;
  vi.spyOn(api, "config").mockResolvedValue({ hosted_mode: false, has_users: true } as never);
});

describe("sign-up license box", () => {
  async function fillSignup() {
    const { LoginPage } = await import("@/features/auth/LoginPage");
    wrap(<LoginPage />);
    await userEvent.click(screen.getByRole("button", { name: /create an account/i }));
    await userEvent.type(screen.getByLabelText("Name"), "Ann");
    await userEvent.type(screen.getByLabelText("Handle"), "ann");
    await userEvent.type(screen.getByLabelText("Email"), "ann@example.org");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-1");
  }

  it("links the box to the shipped license text", async () => {
    await fillSignup();
    const link = screen.getByRole("link", { name: "license terms" });
    expect(link).toHaveAttribute("href", "/api/auth/license");
    expect(link).toHaveAttribute("target", "_blank");
  });

  it("unticked: the request goes to the server, which refuses, and the form shows why", async () => {
    auth.register.mockRejectedValue(refusal());
    await fillSignup();
    expect(screen.getByRole("checkbox", { name: /I agree to the license terms/ })).not.toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: /^create account$/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "You must agree to the license terms to create an account.",
    );
    expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", false, undefined, false);
  });

  it("ticked: the sign-up carries the acceptance", async () => {
    auth.register.mockResolvedValue(undefined);
    await fillSignup();
    await userEvent.click(screen.getByRole("checkbox", { name: /I agree to the license terms/ }));
    await userEvent.click(screen.getByRole("button", { name: /^create account$/i }));
    await waitFor(() =>
      expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", true, undefined, false),
    );
  });
});

describe("sign-up product-updates box (GRPH-2109)", () => {
  it("is unchecked, and ticking it carries the opt-in", async () => {
    auth.register.mockResolvedValue(undefined);
    const { LoginPage } = await import("@/features/auth/LoginPage");
    wrap(<LoginPage />);
    await userEvent.click(screen.getByRole("button", { name: /create an account/i }));
    await userEvent.type(screen.getByLabelText("Name"), "Ann");
    await userEvent.type(screen.getByLabelText("Handle"), "ann");
    await userEvent.type(screen.getByLabelText("Email"), "ann@example.org");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-1");
    const box = screen.getByRole("checkbox", { name: /product updates/i });
    expect(box).not.toBeChecked();
    await userEvent.click(screen.getByRole("checkbox", { name: /I agree to the license terms/ }));
    await userEvent.click(box);
    await userEvent.click(screen.getByRole("button", { name: /^create account$/i }));
    await waitFor(() =>
      expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", true, undefined, true),
    );
  });
});

describe("invite-accept license box", () => {
  async function mountInvite() {
    vi.spyOn(api, "previewInvite").mockResolvedValue({
      kind: "org", org_name: "Acme", email: "ann@example.org", role: "member", invited_by: "Bo",
    } as never);
    const { InviteAcceptPage } = await import("@/features/onboarding/InviteAcceptPage");
    wrap(
      <Routes>
        <Route path="/invite/:token" element={<InviteAcceptPage />} />
        <Route path="/" element={<p>home</p>} />
      </Routes>,
      "/invite/tok",
    );
    // This form's Field labels are not associated with their inputs; read them in order.
    await screen.findByRole("button", { name: /create account/i });
    const [, nameEl, handleEl, passwordEl] = Array.from(document.querySelectorAll("form input"));
    await userEvent.type(nameEl as HTMLElement, "Ann");
    await userEvent.type(handleEl as HTMLElement, "ann");
    await userEvent.type(passwordEl as HTMLElement, "correct-horse-1");
    expect(passwordEl).toHaveAttribute("type", "password");
  }

  it("unticked: shows the server's refusal", async () => {
    auth.register.mockRejectedValue(refusal());
    await mountInvite();
    await userEvent.click(screen.getByRole("button", { name: /create account/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "You must agree to the license terms to create an account.",
    );
    expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", false, "tok", false);
  });

  it("ticked: registers with the acceptance and the token", async () => {
    auth.register.mockResolvedValue(undefined);
    await mountInvite();
    await userEvent.click(screen.getByRole("checkbox", { name: /I agree to the license terms/ }));
    await userEvent.click(screen.getByRole("button", { name: /create account/i }));
    await waitFor(() =>
      expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", true, "tok", false),
    );
  });
});

describe("invite-accept product-updates box (GRPH-2109)", () => {
  it("is unchecked, and ticking it carries the opt-in with the token", async () => {
    auth.register.mockResolvedValue(undefined);
    vi.spyOn(api, "previewInvite").mockResolvedValue({
      kind: "org", org_name: "Acme", email: "ann@example.org", role: "member", invited_by: "Bo",
    } as never);
    const { InviteAcceptPage } = await import("@/features/onboarding/InviteAcceptPage");
    wrap(
      <Routes>
        <Route path="/invite/:token" element={<InviteAcceptPage />} />
        <Route path="/" element={<p>home</p>} />
      </Routes>,
      "/invite/tok",
    );
    await screen.findByRole("button", { name: /create account/i });
    const [, nameEl, handleEl, passwordEl] = Array.from(document.querySelectorAll("form input"));
    await userEvent.type(nameEl as HTMLElement, "Ann");
    await userEvent.type(handleEl as HTMLElement, "ann");
    await userEvent.type(passwordEl as HTMLElement, "correct-horse-1");
    const box = screen.getByRole("checkbox", { name: /product updates/i });
    expect(box).not.toBeChecked();
    await userEvent.click(screen.getByRole("checkbox", { name: /I agree to the license terms/ }));
    await userEvent.click(box);
    await userEvent.click(screen.getByRole("button", { name: /create account/i }));
    await waitFor(() =>
      expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.org", "ann", "correct-horse-1", true, "tok", true),
    );
  });
});

function Where() {
  return <p data-testid="where">{useLocation().pathname}</p>;
}

describe("the accept screen", () => {
  async function mountApp(at: string) {
    const { App } = await import("@/App");
    return wrap(
      <>
        <App />
        <Where />
      </>,
      at,
    );
  }

  it("every app route redirects there until the account accepts", async () => {
    auth.user = stale;
    for (const at of ["/tracker", "/settings/profile", "/"]) {
      const { unmount } = await mountApp(at);
      expect(await screen.findByRole("heading", { name: "License terms" })).toBeInTheDocument();
      expect(screen.getByTestId("where")).toHaveTextContent("/accept-license");
      unmount();
    }
  });

  it("accepting records it and hands the updated account to the session", async () => {
    auth.user = stale;
    const accepted = { ...stale, license_current: true, license_version_accepted: stale.license_version_current };
    const spy = vi.spyOn(api, "acceptLicense").mockResolvedValue(accepted);
    await mountApp("/tracker");
    await userEvent.click(await screen.findByRole("button", { name: "I agree" }));
    await waitFor(() => expect(spy).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(auth.setUser).toHaveBeenCalledWith(accepted));
  });

  it("declining signs out without recording anything", async () => {
    auth.user = stale;
    const spy = vi.spyOn(api, "acceptLicense");
    await mountApp("/tracker");
    await userEvent.click(await screen.findByRole("button", { name: "Decline and sign out" }));
    expect(auth.logout).toHaveBeenCalledTimes(1);
    expect(spy).not.toHaveBeenCalled();
  });

  it("an older accepted version says the license changed", async () => {
    auth.user = { ...stale, license_version_accepted: "FSL-1.1-Apache-2.0/2000-01-01" };
    await mountApp("/tracker");
    expect(await screen.findByText(/has changed since you last agreed/)).toBeInTheDocument();
  });
});
