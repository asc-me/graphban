import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { BoxHealth, BoxNotice } from "@/features/home/BoxHealth";

afterEach(() => cleanup());

describe("Box health line (GRPH-2344)", () => {
  it("collapses the notices into one line with a count, and expands on click", () => {
    render(
      <BoxHealth>
        <BoxNotice id="https-trust"><p>trust the box</p></BoxNotice>
        <BoxNotice id="agent-connection"><p>agent verified</p></BoxNotice>
      </BoxHealth>,
    );
    expect(screen.getByTestId("box-health-count").textContent).toBe("2");
    expect(screen.getByTestId("box-health-notices")).toHaveProperty("hidden", true);
    fireEvent.click(screen.getByTestId("box-health-toggle"));
    expect(screen.getByTestId("box-health-notices")).toHaveProperty("hidden", false);
    expect(screen.getByText("trust the box")).toBeTruthy();
    expect(screen.getByText("agent verified")).toBeTruthy();
  });

  it("hides the line when no notice is showing", () => {
    render(<BoxHealth>{null}</BoxHealth>);
    expect(screen.getByTestId("box-health").className).toContain("hidden");
    expect(screen.getByTestId("box-health").getAttribute("data-count")).toBe("0");
  });

  it("fails when a notice renders outside the line", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => render(<BoxNotice id="https-trust"><p>stray</p></BoxNotice>)).toThrow(/inside <BoxHealth>/);
    spy.mockRestore();
  });

  it("only HomeView mounts the banner components, inside <BoxHealth>", () => {
    const root = join(__dirname, "..");
    const hits: string[] = [];
    const walk = (dir: string) => {
      for (const name of readdirSync(dir)) {
        const full = join(dir, name);
        if (statSync(full).isDirectory()) walk(full);
        else if (/\.tsx$/.test(name) && !/\.test\.tsx$/.test(full) && !full.includes("__tests__")) {
          const text = readFileSync(full, "utf8");
          if (/<(SecureAddressNote|SetupStatusCard)[\s/>]/.test(text)) hits.push(full.slice(root.length + 1));
        }
      }
    };
    walk(root);
    expect(hits).toEqual(["features/home/HomeView.tsx"]);
    const home = readFileSync(join(root, "features/home/HomeView.tsx"), "utf8");
    expect(home.indexOf("<BoxHealth>")).toBeGreaterThan(-1);
    expect(home.indexOf("<BoxHealth>")).toBeLessThan(home.indexOf("<SecureAddressNote"));
    expect(home.indexOf("<SetupStatusCard")).toBeLessThan(home.indexOf("</BoxHealth>"));
  });
});
