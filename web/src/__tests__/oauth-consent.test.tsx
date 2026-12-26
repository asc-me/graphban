/**
 * GRPH-3070, P148 Approval: the page a signed-in person approves an MCP client on.
 *
 * - The page shows the client name, return address, project choice and access choice, with
 *   read-only selected.
 * - A person without write access to a project is not offered write access to it.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ConsentView, frame, isFramed, leave, readAuthorizeRequest } from "@/features/oauth/ConsentView";
import { api, type OAuthConsent } from "@/lib/api";

const SEARCH =
  "?client_id=dyn-1&redirect_uri=http%3A%2F%2F127.0.0.1%3A5555%2Fcb&response_type=code" +
  "&scope=mcp%3Aread+mcp%3Awrite&state=s1&code_challenge=c&code_challenge_method=S256";

const consent = (over: Partial<OAuthConsent> = {}): OAuthConsent => ({
  client_id: "dyn-1",
  client_name: "Totally Official",
  client_name_verified: false,
  client_name_note: "This name was supplied by the client and is not verified.",
  client_uri: null,
  redirect_uri: "http://127.0.0.1:5555/cb",
  scopes_requested: ["mcp:read", "mcp:write"],
  write_offered: true,
  default_access: "read",
  projects: [
    { id: "p_w", name: "Writable", tag: "W", can_write: true },
    { id: "p_r", name: "Read only", tag: "R", can_write: false },
  ],
  ...over,
});

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/oauth/authorize${SEARCH}`]}>
        <Routes>
          <Route path="/oauth/authorize" element={<ConsentView />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ConsentView", () => {
  beforeEach(() => {
    vi.spyOn(leave, "to").mockImplementation(() => {});
  });
  afterEach(() => vi.restoreAllMocks());

  it("reads the client's request from the web address", () => {
    expect(readAuthorizeRequest(SEARCH)).toEqual({
      client_id: "dyn-1",
      redirect_uri: "http://127.0.0.1:5555/cb",
      response_type: "code",
      scope: "mcp:read mcp:write",
      state: "s1",
      code_challenge: "c",
      code_challenge_method: "S256",
      resource: null,
    });
  });

  it("shows the client name, return address, project and access, with read-only selected", async () => {
    vi.spyOn(api, "oauthDescribe").mockResolvedValue(consent());
    renderPage();
    expect(await screen.findByTestId("client-name")).toHaveTextContent("Totally Official");
    expect(screen.getByTestId("client-name-note")).toHaveTextContent(/supplied by the client and is not verified/);
    expect(screen.getByTestId("redirect-uri")).toHaveTextContent("http://127.0.0.1:5555/cb");
    expect(screen.getByTestId("scopes")).toHaveTextContent("mcp:read, mcp:write");
    expect(screen.getByLabelText("Project")).toHaveValue("p_w");
    expect(screen.getByRole("radio", { name: "Read-only" })).toBeChecked();
    expect(screen.getByRole("radio", { name: "Read and write" })).not.toBeChecked();
  });

  it("does not offer write on a project the person cannot write to", async () => {
    vi.spyOn(api, "oauthDescribe").mockResolvedValue(consent());
    renderPage();
    const user = userEvent.setup();
    await screen.findByTestId("client-name");
    await user.click(screen.getByRole("radio", { name: "Read and write" }));
    await user.selectOptions(screen.getByLabelText("Project"), "p_r");
    expect(screen.queryByRole("radio", { name: "Read and write" })).toBeNull();
    expect(screen.getByRole("radio", { name: "Read-only" })).toBeChecked();
  });

  it("does not offer write when the client asked only to read", async () => {
    vi.spyOn(api, "oauthDescribe").mockResolvedValue(
      consent({ write_offered: false, scopes_requested: ["mcp:read"] }),
    );
    renderPage();
    await screen.findByTestId("client-name");
    expect(screen.queryByRole("radio", { name: "Read and write" })).toBeNull();
  });

  it("approves the chosen project and access and returns to the client", async () => {
    vi.spyOn(api, "oauthDescribe").mockResolvedValue(consent());
    const approve = vi
      .spyOn(api, "oauthApprove")
      .mockResolvedValue({ redirect_to: "http://127.0.0.1:5555/cb?code=gb_ac_x&state=s1" });
    renderPage();
    const user = userEvent.setup();
    await screen.findByTestId("client-name");
    await user.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(leave.to).toHaveBeenCalledWith("http://127.0.0.1:5555/cb?code=gb_ac_x&state=s1"));
    expect(approve).toHaveBeenCalledWith(expect.objectContaining({ client_id: "dyn-1" }), "p_w", "read");
  });

  it("inside a frame shows no approve or decline control and asks the server nothing", async () => {
    vi.spyOn(frame, "inside").mockReturnValue(true);
    const describe_ = vi.spyOn(api, "oauthDescribe").mockResolvedValue(consent());
    const approve = vi.spyOn(api, "oauthApprove");
    const deny = vi.spyOn(api, "oauthDeny");
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(/must be opened in its own window/);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Decline" })).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByTestId("client-name")).toBeNull();
    expect(screen.getByRole("link", { name: "Open it in its own window" })).toHaveAttribute("target", "_blank");
    expect(describe_).not.toHaveBeenCalled();
    expect(approve).not.toHaveBeenCalled();
    expect(deny).not.toHaveBeenCalled();
  });

  it("knows a frame from its own window", () => {
    const self = {};
    expect(isFramed({ top: self, self })).toBe(false);
    expect(isFramed({ top: {}, self })).toBe(true);
    // A `top` that throws when read is treated as framed.
    const hostile = { self, get top(): unknown { throw new Error("cross-origin"); } };
    expect(isFramed(hostile)).toBe(true);
    // A real frame: an iframe's own window is not its top.
    const el = document.createElement("iframe");
    document.body.appendChild(el);
    try {
      expect(isFramed(el.contentWindow as Window)).toBe(true);
    } finally {
      el.remove();
    }
    // The test page itself is not framed, so every other test here sees the form.
    expect(frame.inside()).toBe(false);
  });

  it("shows the server's refusal instead of a form", async () => {
    vi.spyOn(api, "oauthDescribe").mockRejectedValue(
      new Error(JSON.stringify({ detail: "The redirect address is not one this client registered." })),
    );
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent(/redirect address is not one/);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });
});
