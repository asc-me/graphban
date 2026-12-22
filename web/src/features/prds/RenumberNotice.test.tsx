import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import type { PrdRenumberNotice } from "@/lib/types";

import { RenumberNotice } from "./RenumberNotice";

const notice: PrdRenumberNotice = {
  id: 4,
  project_id: "p",
  prd_id: "PRD-4",
  old_id: "PRD-1",
  new_id: "PRD-4",
  console_spec: "absent",
  citations: [{ where: "prds.body", id: "PRD-4", owner: "prd" }],
  message: "Renamed PRD-1 to PRD-4. The console holds no spec under PRD-1; local citations of PRD-1 point at nothing.",
};

describe("RenumberNotice", () => {
  it("says the console holds nothing under the old id, and dismisses that notice", async () => {
    const onDismiss = vi.fn();
    render(<RenumberNotice notices={[notice]} onDismiss={onDismiss} />);
    expect(screen.getByTestId("prd-renumber-notice").textContent).toContain(
      "holds no spec under PRD-1",
    );
    expect(screen.getByTestId("prd-renumber-citations")).toHaveTextContent("prds.body (PRD-4)");
    await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(onDismiss).toHaveBeenCalledWith(4);
  });

  it("says when the rewrite changed no citation", () => {
    render(<RenumberNotice notices={[{ ...notice, citations: [] }]} />);
    expect(screen.getByTestId("prd-renumber-citations")).toHaveTextContent(
      "No citation was changed.",
    );
  });

  it("renders nothing when no rename is open", () => {
    const { container } = render(<RenumberNotice notices={[]} />);
    expect(container).toBeEmptyDOMElement();
  });
});
