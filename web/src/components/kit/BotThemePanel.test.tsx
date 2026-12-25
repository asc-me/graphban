import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { BOT_THEME_KEY, defaultTheme, saveTheme } from "@/lib/botTheme";

import { BotThemePanel, ThemedAgentFace } from "./BotThemePanel";
import { SHAPES } from "./shapes";

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  localStorage.clear();
});

const shapeOf = (testId: string) => screen.getByTestId(testId).querySelector("[data-shape]")!.getAttribute("data-shape");

function Faces() {
  return (
    <>
      <span data-testid="claude"><ThemedAgentFace vendor="claude" model="opus" /></span>
      <span data-testid="gpt"><ThemedAgentFace vendor="codex" model="gpt-5" /></span>
      <span data-testid="cursor"><ThemedAgentFace vendor="cursor-agent" model="composer" /></span>
      <span data-testid="gemini"><ThemedAgentFace vendor="agy" model="gemini-3" /></span>
      <span data-testid="xai"><ThemedAgentFace vendor="grok" model="grok-4" /></span>
      <span data-testid="alibaba"><ThemedAgentFace vendor="qwen-code" model="qwen3-coder" /></span>
      <span data-testid="deepseek"><ThemedAgentFace vendor="dsh" model="deepseek-v3" /></span>
      <span data-testid="gbagent"><ThemedAgentFace vendor="gbagent" model="" /></span>
    </>
  );
}

describe("ThemedAgentFace", () => {
  it("with no saved theme draws the default shapes", () => {
    render(<Faces />);
    expect(shapeOf("claude")).toBe("square");
    expect(shapeOf("gpt")).toBe("circle");
    expect(shapeOf("cursor")).toBe("circle");
    expect(shapeOf("gemini")).toBe("diamond");
    for (const id of ["xai", "alibaba", "deepseek", "gbagent"]) expect(shapeOf(id)).toBe("hex");
  });

  it("a shape added to the registry in a test renders through Agent Face", () => {
    const reg = SHAPES as Record<string, { label: string; path: string }>;
    reg.cross = { label: "Cross", path: "M8 1h4v7h7v4h-7v7H8v-7H1V8h7z" };
    try {
      const d = defaultTheme();
      saveTheme({ ...d, vendorShape: { ...d.vendorShape, xAI: "cross" } });
      render(<Faces />);
      expect(shapeOf("xai")).toBe("cross");
      const path = screen.getByTestId("xai").querySelector("[data-testid=agent-face-shape]")!;
      expect(path.getAttribute("d")).toBe(reg.cross.path);
    } finally {
      delete reg.cross;
    }
  });
});

describe("BotThemePanel", () => {
  it("giving xai the star renders a star for xai, leaves alibaba a hex, survives a reload and resets", () => {
    const { unmount } = render(
      <>
        <BotThemePanel />
        <Faces />
      </>,
    );
    fireEvent.change(screen.getByLabelText("xAI shape"), { target: { value: "star" } });
    expect(shapeOf("xai")).toBe("star");
    expect(shapeOf("alibaba")).toBe("hex");
    expect(JSON.parse(localStorage.getItem(BOT_THEME_KEY)!).vendorShape.xAI).toBe("star");

    // A reload: a fresh mount reads the theme back from storage.
    unmount();
    render(
      <>
        <BotThemePanel />
        <Faces />
      </>,
    );
    expect(shapeOf("xai")).toBe("star");
    expect((screen.getByLabelText("xAI shape") as HTMLSelectElement).value).toBe("star");

    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    });
    expect(shapeOf("xai")).toBe("hex");
    expect(localStorage.getItem(BOT_THEME_KEY)).toBeNull();
  });

  it("offers every registry shape and switches what the shape shows", () => {
    render(<BotThemePanel />);
    const opts = within(screen.getByLabelText("bug shape")).getAllByRole("option").map((o) => o.getAttribute("value"));
    expect(opts).toEqual(Object.keys(SHAPES));
    fireEvent.click(screen.getAllByLabelText("Issue type")[0]!);
    expect(JSON.parse(localStorage.getItem(BOT_THEME_KEY)!).shapeBy).toBe("issue");
  });
});
