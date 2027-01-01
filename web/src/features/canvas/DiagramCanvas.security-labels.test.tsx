import { afterEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { DiagramCanvas } from "@/features/canvas/DiagramCanvas";

afterEach(cleanup);

const base = (extra: string[]) => [
  "%% type: architecture",
  "flowchart LR",
  "  a[A]",
  "  b[B]",
  "  a --> b",
  ...extra,
].join("\n");

function open(source: string, id: string) {
  const writes: string[] = [];
  render(<DiagramCanvas source={source} onSource={(n) => writes.push(n)} />);
  fireEvent.click(screen.getByTestId("diagram-canvas").querySelector(`[data-canvas-box="${id}"]`)!);
  return writes;
}

describe("GRPH-3637 reverse-direction link labels and linked stores", () => {
  const reverse = base(["  %% link b > a: auth=session, transit=tls"]);

  it("clearing both values removes a label written in the reverse direction", () => {
    const writes = open(reverse, "a");
    fireEvent.change(screen.getByTestId("canvas-link-auth-a-b"), { target: { value: "" } });
    expect(writes.at(-1)).toContain("%% link a > b: transit=tls");
    expect(writes.at(-1)).not.toContain("%% link b > a");
    cleanup();
    const second = open(base(["  %% link b > a: transit=tls"]), "a");
    fireEvent.change(screen.getByTestId("canvas-link-transit-a-b"), { target: { value: "" } });
    expect(second.at(-1)).not.toContain("%% link");
  });

  it("choosing a value leaves exactly one link line holding both values", () => {
    const writes = open(reverse, "a");
    fireEvent.change(screen.getByTestId("canvas-link-auth-a-b"), { target: { value: "none" } });
    const lines = writes.at(-1)!.split("\n").filter((l) => l.includes("%% link"));
    expect(lines).toEqual(["%% link a > b: auth=none, transit=tls"]);
  });

  it("offers data classes for a box linked to an infrastructure entry", () => {
    const writes = open(base(["  %% stack b: infra:postgres"]), "b");
    fireEvent.click(screen.getByLabelText("payment"));
    expect(writes.at(-1)).toContain("%% data b: payment");
  });

  it("offers none for a box linked to an app component", () => {
    open(base(["  %% stack b: web/"]), "b");
    expect(screen.queryByTestId("canvas-data-classes")).toBeNull();
  });
});
