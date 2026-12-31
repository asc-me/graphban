import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AgentFace } from "@/components/kit/AgentFace";
import { BoxChip } from "@/components/kit/BoxChip";
import { HandOff } from "@/components/kit/HandOff";
import { ReleasePips } from "@/components/kit/ReleasePips";
import { StageStrip } from "@/components/kit/StageStrip";
import { TICKET_STATUS_STATES, TicketStatus, ticketStatusWord } from "@/components/kit/TicketStatus";
import { TicketChip } from "@/components/kit/TicketChip";

const kitCss = readFileSync(join(dirname(fileURLToPath(import.meta.url)), "../components/kit/kit.css"), "utf8");

/**
 * PRD-144 "Kit components" acceptance, across the kit: Ticket Status always carries its word,
 * and with prefers-reduced-motion matched nothing in the kit runs an animation while the
 * needs-you mark still draws its ring.
 */

const KIT_SRC = import.meta.glob("../components/kit/**/*.tsx", {
  query: "?raw",
  import: "default",
  eager: true,
}) as Record<string, string>;

/** Classes `kit.css` gives an animation to, outside any media block. */
function animatedClasses(css: string): string[] {
  const top = css.replace(/@media[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}/g, "");
  const out: string[] = [];
  for (const m of top.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    if (!/animation\s*:/.test(m[2]!) || /^\s*@keyframes/.test(m[1]!)) continue;
    for (const sel of m[1]!.matchAll(/\.([a-z0-9_-]+)/gi)) out.push(sel[1]!);
  }
  return out;
}

/** Classes stopped (`animation: none`) under `prefers-reduced-motion: reduce`. */
function stoppedClasses(css: string): string[] {
  const out: string[] = [];
  for (const block of css.matchAll(/@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{((?:[^{}]*\{[^{}]*\})*)[^{}]*\}/g)) {
    for (const m of block[1]!.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
      if (!/animation\s*:\s*none/.test(m[2]!)) continue;
      for (const sel of m[1]!.matchAll(/\.([a-z0-9_-]+)/gi)) out.push(sel[1]!);
    }
  }
  return out;
}

function mockReducedMotion(matches: boolean) {
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query: string) => ({
      matches: matches && query.includes("prefers-reduced-motion: reduce"),
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  );
}

function renderWholeKit() {
  return render(
    <div>
      <AgentFace vendor="claude-code" model="opus" variant="unstick" working />
      <AgentFace vendor="codex" model="gpt-5" variant="escalation" issueType="bug" working />
      <AgentFace vendor="claude-code" model="opus" eyes working />
      {TICKET_STATUS_STATES.map((s) => (
        <TicketStatus key={s} state={s} position={2} />
      ))}
      {TICKET_STATUS_STATES.map((s) => (
        <TicketStatus key={`c-${s}`} state={s} position={2} compact />
      ))}
      <TicketChip face={{ vendor: "grok", model: "grok-4" }} id="GRPH-1" release="A" crit bounces={1} box="b1" />
      <ReleasePips tickets={[{ id: "1" }, { id: "2", done: true }]} />
      <StageStrip counts={{ build: 1 }} active="build" />
      <BoxChip initials="AC" box="mini" syncedAt={Date.now()} />
      <HandOff builder={{ vendor: "claude-code", model: "opus" }} reviewer={{ vendor: "codex", model: "gpt-5" }} />
    </div>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Ticket Status words (PRD-144)", () => {
  it.each(TICKET_STATUS_STATES)("%s renders its word as text, full and compact", (state) => {
    const word = ticketStatusWord(state, 4);
    const { unmount } = render(<TicketStatus state={state} position={4} />);
    expect(screen.getByTestId("ticket-status").textContent).toBe(word);
    unmount();
    render(<TicketStatus state={state} position={4} compact />);
    const sr = screen.getByText(word);
    expect(sr.className).toContain("sr-only");
    expect(screen.getByTestId("ticket-status").textContent).toBe(word);
  });
});

describe("reduced motion (PRD-144)", () => {
  beforeEach(() => mockReducedMotion(true));

  it("every animated kit class is stopped under prefers-reduced-motion", () => {
    const animated = animatedClasses(kitCss);
    expect(animated).toContain("kit-pulse");
    const stopped = new Set(stoppedClasses(kitCss));
    expect(animated.filter((c) => !stopped.has(c))).toEqual([]);
  });

  it("sabotage: a class that animates without a reduced-motion stop is caught", () => {
    const bad = `${kitCss}\n.kit-spin { animation: x 1s infinite; }`;
    const stopped = new Set(stoppedClasses(bad));
    expect(animatedClasses(bad).filter((c) => !stopped.has(c))).toEqual(["kit-spin"]);
  });

  it("no kit component borrows an app-wide animation class", () => {
    for (const [path, src] of Object.entries(KIT_SRC)) {
      expect(src, path).not.toMatch(/\b(animate-[a-z-]+|blink|hold-pulse|animate-pulse|animate-spin)\b/);
    }
  });

  it("with reduced motion matched, nothing in the kit carries a running animation class", () => {
    const { container } = renderWholeKit();
    for (const cls of animatedClasses(kitCss)) {
      expect(container.querySelectorAll(`.${cls}`).length, cls).toBe(0);
    }
  });

  it("the needs-you mark still renders a ring", () => {
    render(<TicketStatus state="blocked_needs_you" />);
    const ring = screen.getByTestId("ticket-status-ring");
    expect(ring.className).toContain("kit-ring");
    expect(ring.className).not.toContain("kit-pulse");
  });

  it("without reduced motion, the needs-you ring pulses", () => {
    mockReducedMotion(false);
    render(<TicketStatus state="blocked_needs_you" />);
    expect(screen.getByTestId("ticket-status-ring").className).toContain("kit-pulse");
  });
});
