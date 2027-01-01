import { readFileSync } from "node:fs";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { ticketFaceFill } from "@/features/live/liveUtils";

import { TriageBot, workFace } from "./motion";

describe("Triage bots (GRPH-3641)", () => {
  it("a bot has eyes and takes Live's color for the type of work", () => {
    render(<TriageBot><ThemedAgentFace vendor="anthropic" model="opus" eyes {...workFace("feature")} /></TriageBot>);
    expect(screen.getByTestId("agent-face-eyes")).toBeInTheDocument();
    expect(screen.getByTestId("agent-face")).toHaveAttribute("data-fill", "issue:feature");
  });

  it("maps type of work as Live maps a ticket's kind; unknown falls back as Live does", () => {
    expect(workFace("feature")).toEqual(ticketFaceFill("feature"));
    expect(workFace("maintenance")).toEqual(ticketFaceFill("fix"));
    expect(workFace("not_filed")).toEqual(ticketFaceFill(null));
    expect(workFace(undefined)).toEqual(ticketFaceFill(null));
  });

  it("blinks by closing the eyes, and stops under reduced motion", () => {
    const css = readFileSync(`${__dirname}/../../components/kit/kit.css`, "utf8");
    expect(css).toMatch(/\.triage-blink \[data-testid="agent-face-eyes"\]\s*\{[^}]*triageBlink/);
    expect(css).not.toMatch(/^\.triage-blink \{/m);
    const reduced = css.slice(css.lastIndexOf("prefers-reduced-motion: reduce"));
    expect(reduced).toContain('.triage-blink [data-testid="agent-face-eyes"]');
  });
});
