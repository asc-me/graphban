/**
 * GRPH-2706 — a mermaid renderer that fails to load says so, and is not drawn as a blank diagram.
 * The mock is file-scoped so the other markdown tests still use the real renderer.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("mermaid", () => {
  throw new Error("network down");
});

import { Markdown } from "@/lib/markdown";

describe("GRPH-2706 mermaid renderer failed to load", () => {
  it("says the renderer failed to load and draws no diagram", async () => {
    render(<Markdown source={"```mermaid\nsequenceDiagram\n  Alice->>Bob: Hello\n```"} />);
    const reason = await screen.findByTestId("mermaid-reason", {}, { timeout: 5000 });
    expect(reason.textContent).toContain("did not render");
    expect(reason.textContent).toContain("failed to load");
    expect(screen.getByTestId("mermaid-source").textContent).toContain("Alice->>Bob: Hello");
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
    expect(document.querySelector("svg")).toBeNull();
  });
});
