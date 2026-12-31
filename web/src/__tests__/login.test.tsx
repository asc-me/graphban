import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import loginSrc from "@/features/auth/LoginPage.tsx?raw";
import { contrastRatio, TOKENS } from "./design-tokens.test";

const auth = vi.hoisted(() => ({
  login: vi.fn(),
  register: vi.fn(),
}));

vi.mock("@/features/auth/AuthContext", async (orig) => {
  const actual = await orig<typeof import("@/features/auth/AuthContext")>();
  return {
    ...actual,
    useAuth: () => ({
      user: null,
      loading: false,
      login: auth.login,
      register: auth.register,
      logout: vi.fn(),
      completePasswordReset: vi.fn(),
    }),
  };
});

beforeEach(() => {
  vi.clearAllMocks();
  auth.login.mockRejectedValue(new Error("401"));
});

async function renderLogin() {
  const { LoginPage } = await import("@/features/auth/LoginPage");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <LoginPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("login page (GRPH-912)", () => {
  it("says the sign-in reached its maximum age and returns to the page they were on (GRPH-P167)", async () => {
    sessionStorage.setItem("al_signin_ended", JSON.stringify({ reason: "max_age", path: "/p/core/items?x=1" }));
    auth.login.mockResolvedValue(undefined);
    await renderLogin();
    expect(screen.getByTestId("signin-max-age")).toHaveTextContent("maximum age");
    await userEvent.type(screen.getByLabelText("Email"), "a@b.co");
    await userEvent.type(screen.getByLabelText("Password"), "secret-pass");
    await userEvent.click(screen.getByRole("button", { name: /sign in/i }));
    await waitFor(() => expect(window.location.pathname + window.location.search).toBe("/p/core/items?x=1"));
    expect(sessionStorage.getItem("al_signin_ended")).toBeNull();
  });

  it("associates the Email label so getByLabel works", async () => {
    await renderLogin();
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
  });

  it("does not show invalid-credentials copy on empty submit", async () => {
    await renderLogin();
    await userEvent.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(screen.queryByText("Invalid email or password.")).not.toBeInTheDocument();
    expect(auth.login).not.toHaveBeenCalled();
  });

  it("announces failed credentials and marks both fields invalid", async () => {
    await renderLogin();
    await userEvent.type(screen.getByLabelText("Email"), "wrong@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "bad-password");
    await userEvent.click(screen.getByRole("button", { name: /^sign in$/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Invalid email or password.");
    expect(screen.getByLabelText("Email")).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByLabelText("Password")).toHaveAttribute("aria-invalid", "true");
    await waitFor(() => expect(auth.login).toHaveBeenCalledWith("wrong@example.com", "bad-password"));
  });

  it("shows a pydantic 422 on Create account as plain text, never JSON (GRPH-1551)", async () => {
    auth.register.mockRejectedValue(
      new Error(
        JSON.stringify({
          detail: [
            {
              type: "value_error",
              loc: ["body", "email"],
              msg: "value is not a valid email address: The domain name example.test is a special-use domain.",
            },
          ],
        }),
      ),
    );
    await renderLogin();
    await userEvent.click(screen.getByRole("button", { name: /create an account/i }));
    await userEvent.type(screen.getByLabelText("Name"), "Ann");
    await userEvent.type(screen.getByLabelText("Handle"), "ann");
    await userEvent.type(screen.getByLabelText("Email"), "ann@example.test");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-1");
    await userEvent.click(screen.getByRole("button", { name: /create account/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("value is not a valid email address");
    expect(alert.textContent).not.toMatch(/[{}\[\]]|"detail"|"loc"/);
  });

  it("shows the placeholder-domain refusal from the server, naming the domain (GRPH-2102)", async () => {
    auth.register.mockRejectedValue(
      new Error(
        JSON.stringify({
          detail: [
            {
              type: "value_error",
              loc: ["body", "email"],
              msg:
                "Value error, example.com is a reserved placeholder domain that cannot receive mail; " +
                "use an email address that can receive mail",
            },
          ],
        }),
      ),
    );
    await renderLogin();
    await userEvent.click(screen.getByRole("button", { name: /create an account/i }));
    await userEvent.type(screen.getByLabelText("Name"), "Ann");
    await userEvent.type(screen.getByLabelText("Handle"), "ann");
    await userEvent.type(screen.getByLabelText("Email"), "ann@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-1");
    await userEvent.click(screen.getByRole("button", { name: /create account/i }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "example.com is a reserved placeholder domain that cannot receive mail; use an email address that can receive mail.",
    );
    expect(alert.textContent).not.toMatch(/value error|[{}\[\]]/i);
    await waitFor(() =>
      expect(auth.register).toHaveBeenCalledWith("Ann", "ann@example.com", "ann", "correct-horse-1", false, undefined, false),
    );
  });

  it("sabotage: an unassociated label would fail the getByLabel test above", () => {
    expect(loginSrc).toMatch(/htmlFor="login-email"/);
    expect(loginSrc).toMatch(/htmlFor="login-password"/);
    expect(loginSrc).not.toMatch(
      /<label className="mb-1\.5 block font-mono text-\[10px\] uppercase tracking-wide text-faint">\s*\{label\}/,
    );
  });
});

describe("login page first visitor (GRPH-1581)", () => {
  async function renderWithConfig(has_users: boolean) {
    const { LoginPage } = await import("@/features/auth/LoginPage");
    const qc = new QueryClient();
    qc.setQueryData(["config"], { hosted_mode: false, signup_mode: "open", has_users });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <LoginPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("opens on Create your account when the box has no users", async () => {
    await renderWithConfig(false);
    expect(screen.getByRole("heading", { name: "Create your account" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
  });

  it("opens on Sign in when the box has users", async () => {
    await renderWithConfig(true);
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
  });

  it("sign-up says the account is registered with Ascme Labs; sign-in does not (GRPH-2108)", async () => {
    await renderWithConfig(false);
    expect(
      screen.getByText("Your name and email are sent to Ascme Labs to register this installation."),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /^sign in$/i }));
    expect(screen.queryByTestId("registration-notice")).not.toBeInTheDocument();
  });

  it("sabotage: the source must default off config.has_users", () => {
    expect(loginSrc).toMatch(/config\?\.has_users === false \? "signup" : "signin"/);
  });
});

describe("login page sign-up modes (GRPH-3365)", () => {
  async function renderMode(signup_mode: string, has_users = true, hosted_mode = false) {
    const { LoginPage } = await import("@/features/auth/LoginPage");
    const qc = new QueryClient();
    qc.setQueryData(["config"], { hosted_mode, signup_mode, has_users });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <LoginPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }
  const create = () => screen.queryByRole("button", { name: /create an account/i });

  it("self-hosted open offers Create an account", async () => {
    await renderMode("open");
    expect(create()).toBeInTheDocument();
  });

  it.each(["invite_only", "closed"])("self-hosted %s offers no sign-up and says why", async (m) => {
    await renderMode(m);
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(create()).not.toBeInTheDocument();
    expect(screen.getByText(/sign-up is closed on this server.*SIGNUP_MODE=open/i)).toBeInTheDocument();
  });

  it.each(["invite_only", "closed"])("self-hosted %s with no accounts explains the first one", async (m) => {
    await renderMode(m, false);
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(create()).not.toBeInTheDocument();
    expect(screen.getByText(/no accounts yet.*SIGNUP_MODE=open/i)).toBeInTheDocument();
  });

  it("hosted invite-only points an invitee at their invitation", async () => {
    await renderMode("invite_only", true, true);
    expect(create()).not.toBeInTheDocument();
    expect(screen.getByText(/open the link in your invitation/i)).toBeInTheDocument();
  });
});

describe("login page (GRPH-921)", () => {
  it("tagline copy meets the 4.5:1 contrast floor on the page canvas", () => {
    const ratio = contrastRatio(TOKENS["color-muted-2"]!, TOKENS["color-bg"]!);
    expect(ratio).toBeGreaterThanOrEqual(4.5);
    expect(loginSrc).toMatch(
      /text-muted-2[\s\S]{0,120}AGENT MEMORY · LINEAR EXECUTION/,
    );
    expect(loginSrc).not.toMatch(
      /text-faint[\s\S]{0,120}AGENT MEMORY · LINEAR EXECUTION/,
    );
  });

  it("forgot password is a named control with helper as aria-describedby when email is empty", async () => {
    await renderLogin();
    const forgot = screen.getByRole("button", { name: /forgot your password/i });
    expect(forgot).toBeDisabled();
    expect(forgot).toHaveAttribute("aria-describedby", "login-forgot-hint");
    expect(screen.getByText(/enter your email above/i)).toBeVisible();
  });

  it("enables forgot password once email is filled", async () => {
    await renderLogin();
    const forgot = screen.getByRole("button", { name: /forgot your password/i });
    expect(forgot).toBeDisabled();
    await userEvent.type(screen.getByLabelText("Email"), "planner@example.com");
    expect(forgot).toBeEnabled();
    expect(forgot).not.toHaveAttribute("aria-describedby");
  });

  it("sabotage: static forgot copy without a button would fail the control tests above", () => {
    expect(loginSrc).toMatch(/Forgot your password\?/);
    expect(loginSrc).toMatch(/type="button"/);
    expect(loginSrc).toMatch(/aria-describedby=\{!email\.trim\(\) \? FORGOT_HINT_ID : undefined\}/);
  });
});
