import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { specHrefWithBack } from "@/features/canvas/DiagramCanvas";
import { ReaderHeader, diagramBackPath } from "@/features/prds/SpecReaderView";

describe("GRPH-3244 spec way back", () => {
  it("a canvas citation has a way back to the diagram", () => {
    expect(diagramBackPath("/docs?x=1")).toBe("/docs?x=1");
    expect(diagramBackPath("https://evil.example/")).toBeNull();
    expect(diagramBackPath("//evil.example")).toBeNull();
    render(
      <MemoryRouter initialEntries={["/prds/GRPH-P157?from=%2Fprds%2Fdocuments%2FDOC-2"]}>
        <ReaderHeader kind="PRD" />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("spec-way-back")).toHaveAttribute("href", "/prds/documents/DOC-2");
    expect(screen.getByTestId("spec-way-back")).toHaveTextContent("Back to diagram");
  });

  it("the address the canvas opens for a cited section leads back to the diagram", () => {
    const opened = specHrefWithBack("/prds/PRD-2#diagram-blocks", "/prds/documents/DOC-2?tab=map#flow");
    render(
      <MemoryRouter initialEntries={[opened]}>
        <ReaderHeader kind="PRD" />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("spec-way-back")).toHaveAttribute("href", "/prds/documents/DOC-2?tab=map#flow");
  });

  it("a spec opened any other way shows no way back", () => {
    render(
      <MemoryRouter initialEntries={["/prds/PRD-2#diagram-blocks"]}>
        <ReaderHeader kind="PRD" />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("spec-way-back")).toBeNull();
  });
});
