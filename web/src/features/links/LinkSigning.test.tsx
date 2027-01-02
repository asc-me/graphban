import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { LinkSigning } from "@/features/links/LinkSigning";
import type { LinkNegotiationRead, LinkPage } from "@/lib/api";

afterEach(cleanup);

const page = {
  state: "ready_to_sign",
  from_project: { id: "core", name: "Core", tag: "CORE", accent: "" },
  to_project: { id: "other", name: "Ledger", tag: "LEDG", accent: "" },
  contract: { id: "c", version: 3, signed: false },
} as unknown as LinkPage;

const read = (over: Partial<LinkNegotiationRead> = {}): LinkNegotiationRead => ({
  id: "n1", link_id: "l1", state: "ready_to_sign", send_back_note: "",
  clauses: [{ id: 1, position: 1, text: "Pay in 30 days", state: "agreed" }],
  contract_hash: "h1", signatures: [], needs_signature_from: ["core", "other"], changed_since_signed: [], ...over,
});

function setup(o: { read?: LinkNegotiationRead; mine?: string[]; error?: string | null; p?: LinkPage } = {}) {
  const fns = { onSign: vi.fn(), onSendBack: vi.fn() };
  const mine = o.mine ?? ["core"];
  const view = render(<LinkSigning page={o.p ?? page} read={o.read ?? read()} ownsAny={mine.length > 0}
    ownsBoth={mine.length === 2} mineProjectIds={mine} pending={false} error={o.error ?? null} {...fns} />);
  return { ...fns, view };
}

describe("LinkSigning", () => {
  it("signs for one owner and names who is still to sign", () => {
    const f = setup({ read: read({ signatures: [{ project_id: "core", user_id: "u", signed_at: "", contract_hash: "h1" }] }) });
    expect(screen.getByTestId("signing-who").textContent).toContain("Still to sign: LEDG");
    fireEvent.click(screen.getByRole("button", { name: "Sign version 4" }));
    expect(f.onSign).toHaveBeenCalledWith("h1");
  });

  it("says one signature is enough for a person who owns both", () => {
    setup({ mine: ["core", "other"] });
    expect(screen.getByTestId("signing-who").textContent).toContain("one signature is enough");
  });

  it("sends back with a note", () => {
    const f = setup();
    fireEvent.click(screen.getByRole("button", { name: "Send back with a note" }));
    fireEvent.change(screen.getByLabelText("Note for both agents"), { target: { value: "shorter" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(f.onSendBack).toHaveBeenCalledWith("shorter");
  });

  it("shows what changed since an owner signed", () => {
    setup({ read: read({ changed_since_signed: [{ user_id: "u", project_id: "core", signed_at: "", cleared_reason: null,
      changes: { added: ["New"], removed: ["Old"], reworded: [{ was: "A", now: "B" }] } }] }) });
    const t = screen.getByTestId("signing-changes").textContent;
    expect(t).toContain("Added: New");
    expect(t).toContain("Removed: Old");
    expect(t).toContain("“A” → “B”");
  });

  it("shows the refusal with the current text and what changed when the contract moved", () => {
    const first = read();
    const f = setup({ read: first });
    f.view.rerender(<LinkSigning page={page} read={read({ clauses: [{ id: 1, position: 1, text: "Pay in 45 days", state: "agreed" }] })}
      ownsAny ownsBoth={false} mineProjectIds={["core"]} pending={false} error="the text changed"
      onSign={f.onSign} onSendBack={f.onSendBack} />);
    expect(screen.getByTestId("signing-refused").textContent).toContain("the text changed");
    expect(screen.getByTestId("signing-text").textContent).toContain("Pay in 45 days");
    expect(screen.getByTestId("signing-refused-changes").textContent).toContain("Pay in 30 days");
    expect(screen.getByTestId("signing-refused-changes").textContent).toContain("Pay in 45 days");
  });

  it("has no buttons for a person who owns neither project", () => {
    setup({ mine: [] });
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });

  it("in force: says the version stays, and does not offer a write that would overwrite it", () => {
    const p = { ...page, state: "in_force", contract: { id: "c", version: 2, signed: true } } as unknown as LinkPage;
    setup({ p });
    expect(screen.getByTestId("signing-in-force").textContent).toContain("Version 2 stays in force until both owners sign the next one.");
    expect(screen.queryByRole("button", { name: /Ask for a change|Start a contract/ })).toBeNull();
    cleanup();
    setup({ p: { ...p, contract: { id: "c", version: 1, signed: false } } as unknown as LinkPage });
    expect(screen.getByTestId("signing-in-force").textContent).toContain("not signed");
  });
});
