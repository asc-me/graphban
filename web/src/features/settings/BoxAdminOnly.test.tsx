import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
const ApiError = class extends Error { constructor(public status: number, m: string) { super(m); } };
import { BoxAdminOnly, isBoxAdminRefusal } from "./BoxAdminOnly";

describe("BoxAdminOnly", () => {
  it("recognises only a 403 as the box-admin refusal", () => {
    expect(isBoxAdminRefusal(new ApiError(403, "no"))).toBe(true);
    expect(isBoxAdminRefusal(new ApiError(500, "no"))).toBe(false);
    expect(isBoxAdminRefusal(new Error("x"))).toBe(false);
  });
  it("shows a plain message", () => {
    render(<BoxAdminOnly />);
    expect(screen.getByRole("status").textContent).toContain("Only the box admin");
  });
});
