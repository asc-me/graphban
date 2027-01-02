import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** GRPH-3475: closing a PRD shows each final-check rule that differs or was not verified and
 *  sends the person's decision on it. */

const mocks = vi.hoisted(() => ({
  myMemberships: vi.fn(), closeReadiness: vi.fn(), closePrd: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  api: {
    myMemberships: mocks.myMemberships,
    closeReadiness: mocks.closeReadiness,
    closePrd: mocks.closePrd,
  },
}));

const { PrdClosePanel } = await import("@/features/prds/PrdClose");

const prd = {
  id: "GRPH-P1", project_id: "core", status: "approved", version: "v1.0", title: "T",
  body: "", linked: [], created_at: "", updated_at: "", cited_by: [], cited_by_state: "built",
};
const DIFFERS = "only an admin can delete";
const UNVERIFIED = "keys rotate every 90 days";
const ready = {
  can_close: true, mode: "mechanical", blocked_on: null, disclosure: null,
  undispositioned: ["Compliance evidence"],
  final_check: [], final_check_missing: [], final_check_stale: [],
  unresolved_rules: [
    { rule: DIFFERS, verdict: "differs", slug: "auth-flow" },
    { rule: UNVERIFIED, verdict: "not verified", slug: "auth-flow" },
  ],
};
const refresh = vi.fn();

function show(extra: Record<string, unknown> = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <PrdClosePanel prd={{ ...prd, ...extra } as never} refresh={refresh} />
    </QueryClientProvider>,
  );
  return qc;
}

/** The memberships read has answered: before it does the button is absent for everyone. */
async function membershipsRead(qc: QueryClient) {
  await waitFor(() => expect(mocks.myMemberships).toHaveBeenCalled());
  await waitFor(() => expect(qc.isFetching()).toBe(0));
}

async function open() {
  await userEvent.click(await screen.findByTestId("prd-close-open"));
  return screen.findByTestId("prd-close-dialog");
}

beforeEach(() => {
  Object.values(mocks).forEach((m) => m.mockReset());
  refresh.mockReset();
  mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
  mocks.closeReadiness.mockResolvedValue(ready);
  mocks.closePrd.mockResolvedValue({});
});
afterEach(cleanup);

describe("closing a PRD with a rule that differs or was not verified", () => {
  it("names each rule, takes a decision on each, and sends them with the close", async () => {
    show();
    const dialog = await open();
    const rules = await within(dialog).findAllByTestId("prd-close-rule");
    expect(rules).toHaveLength(2);
    expect(rules[0]).toHaveTextContent(DIFFERS);
    expect(rules[0]).toHaveTextContent("Differs from the code in auth-flow");
    expect(rules[1]).toHaveTextContent(UNVERIFIED);
    expect(rules[1]).toHaveTextContent("Not verified in auth-flow");

    // Nothing is sent until every rule and every section has an answer.
    const submit = within(dialog).getByTestId("prd-close-submit");
    expect(submit).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText(`Decision on ${DIFFERS}`), "fix the code in GRPH-9");
    await userEvent.type(within(dialog).getByLabelText("Reason for deferring Compliance evidence"), "after P160");
    expect(submit).toBeDisabled();
    await userEvent.type(within(dialog).getByLabelText(`Decision on ${UNVERIFIED}`), "accepted until a test exists");
    expect(submit).toBeEnabled();
    expect(mocks.closePrd).not.toHaveBeenCalled();

    await userEvent.click(submit);
    await waitFor(() => expect(mocks.closePrd).toHaveBeenCalledTimes(1));
    expect(mocks.closePrd).toHaveBeenCalledWith("GRPH-P1", {
      dispositions: [{ section: "Compliance evidence", disposition: "deferred", reason: "after P160" }],
      rule_decisions: [
        { rule: DIFFERS, decision: "fix the code in GRPH-9" },
        { rule: UNVERIFIED, decision: "accepted until a test exists" },
      ],
    });
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByTestId("prd-close-dialog")).toBeNull());
  });

  it("promotes a section instead of deferring it, with no reason needed", async () => {
    mocks.closeReadiness.mockResolvedValue({ ...ready, unresolved_rules: [] });
    show();
    const dialog = await open();
    await userEvent.selectOptions(
      await within(dialog).findByLabelText("What happens to Compliance evidence"), "prd");
    expect(within(dialog).queryByLabelText("Reason for deferring Compliance evidence")).toBeNull();
    expect(within(dialog).queryByTestId("prd-close-rules")).toBeNull();
    await userEvent.click(within(dialog).getByTestId("prd-close-submit"));
    await waitFor(() => expect(mocks.closePrd).toHaveBeenCalledWith("GRPH-P1", {
      dispositions: [{ section: "Compliance evidence", disposition: "promoted", promote_to: "prd" }],
      rule_decisions: [],
    }));
  });

  it("shows the server's refusal and keeps the dialog open", async () => {
    mocks.closeReadiness.mockResolvedValue({ ...ready, undispositioned: [], unresolved_rules: [] });
    mocks.closePrd.mockRejectedValue(new Error(JSON.stringify({ detail: `decide these rules before closing: ${DIFFERS} (differs)` })));
    show();
    const dialog = await open();
    await userEvent.click(await within(dialog).findByTestId("prd-close-submit"));
    expect(await within(dialog).findByTestId("prd-close-error")).toHaveTextContent(
      `decide these rules before closing: ${DIFFERS} (differs)`);
    expect(refresh).not.toHaveBeenCalled();
  });
});

describe("a PRD that cannot close yet", () => {
  it("names a reviewed spec with no final check, and one whose check read another version", async () => {
    mocks.closeReadiness.mockResolvedValue({
      ...ready, undispositioned: [], unresolved_rules: [],
      final_check_missing: ["auth-flow", "key-store"],
      final_check_stale: [{ slug: "key-store", version: "2.0", checked_version: "1.0" }],
    });
    show();
    const dialog = await open();
    const gaps = await within(dialog).findAllByTestId("prd-close-no-check");
    expect(gaps[0]).toHaveTextContent("No final check for auth-flow. A reviewer records it before this PRD can close.");
    expect(gaps[1]).toHaveTextContent("The final check of key-store read version 1.0, and this PRD approved 2.0.");
    expect(within(dialog).getByTestId("prd-close-submit")).toBeDisabled();
  });

  it("says what holds it when the server says it cannot close", async () => {
    mocks.closeReadiness.mockResolvedValue({
      ...ready, can_close: false, blocked_on: "open blocking fixes hold this PRD: GRPH-7",
      undispositioned: [], unresolved_rules: [],
    });
    show();
    const dialog = await open();
    expect(await within(dialog).findByTestId("prd-close-blocked")).toHaveTextContent("GRPH-7");
    expect(within(dialog).getByTestId("prd-close-submit")).toBeDisabled();
  });

  it("does not offer a close it could not check", async () => {
    mocks.closeReadiness.mockRejectedValue(new Error("down"));
    show();
    const dialog = await open();
    expect(await within(dialog).findByTestId("prd-close-unread")).toHaveTextContent("could not be read");
    expect(within(dialog).queryByTestId("prd-close-submit")).toBeNull();
  });
});

describe("who is offered the close", () => {
  it("asks nothing of the server until the dialog is opened", async () => {
    show();
    await screen.findByTestId("prd-close-open");
    expect(mocks.closeReadiness).not.toHaveBeenCalled();
  });

  it("is not offered to a person who can only read, nor on a PRD that is not approved", async () => {
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "read" }]);
    await membershipsRead(show());
    expect(screen.queryByTestId("prd-close-open")).toBeNull();
    cleanup();
    mocks.myMemberships.mockReset();
    mocks.myMemberships.mockResolvedValue([{ project_id: "core", access: "write" }]);
    await membershipsRead(show({ status: "closed" }));
    expect(screen.queryByTestId("prd-close-open")).toBeNull();
  });
});
