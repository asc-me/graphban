import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { defaultTheme, resetTheme, saveTheme } from "@/lib/botTheme";
import { VENDOR_BY_HARNESS } from "@/lib/modelFamily";

import { AgentFace, ISSUE_COLOR, type IssueType } from "./AgentFace";
import { ThemedAgentFace } from "./BotThemePanel";
import {
  clampFaceSize,
  DEFAULT_SHAPE_BY_VENDOR,
  FACE_SHAPES,
  faceShape,
  SHAPES,
  shapePath,
  UNDECLARED_PATH,
} from "./shapes";

afterEach(() => cleanup());

const face = () => screen.getByTestId("agent-face");
const drawn = () => screen.getByTestId("agent-face-shape");

describe("shape registry (PRD-144 Bot theme)", () => {
  it("starts with square, circle, diamond, hex, triangle, pentagon and star", () => {
    expect(FACE_SHAPES).toEqual(["square", "circle", "diamond", "hex", "triangle", "pentagon", "star"]);
  });

  it("every shape has a label and a path of its own", () => {
    const paths = FACE_SHAPES.map((s) => SHAPES[s].path);
    expect(new Set(paths).size).toBe(FACE_SHAPES.length);
    for (const s of FACE_SHAPES) expect(SHAPES[s].label, s).toBeTruthy();
    expect(paths).not.toContain(UNDECLARED_PATH);
  });

  // The pairs as the tracker stores them: harness (or vendor) and model.
  it.each([
    ["Claude", "claude-code", "opus", "square"],
    ["Claude", "anthropic", "sonnet", "square"],
    ["Claude", "claude", "haiku", "square"],
    ["GPT", "codex", "gpt-5", "circle"],
    ["GPT", "openai", "o3", "circle"],
    ["Cursor", "cursor-agent", "composer-1", "circle"],
    ["Cursor", "cursor", "", "circle"],
    ["Gemini", "agy", "gemini-2.5-pro", "diamond"],
    ["Gemini", "google", "", "diamond"],
    ["Grok", "xai", "grok-4", "hex"],
    ["Qwen", "alibaba", "qwen3-coder:30b", "hex"],
    ["DeepSeek", "deepseek", "deepseek-chat", "hex"],
    ["gbagent", "gbagent", "", "hex"],
    ["Llama", "ollama", "llama3", "hex"],
    ["Mistral", "", "devstral", "hex"],
    ["an unlisted harness", "some-new-harness", "", "hex"],
  ] as const)("by default %s (%s : %s) is a %s", (_who, vendor, model, shape) => {
    expect(faceShape(vendor, model)).toBe(shape);
    render(<AgentFace vendor={vendor} model={model} />);
    expect(face().getAttribute("data-shape")).toBe(shape);
    expect(drawn().getAttribute("d")).toBe(SHAPES[shape].path);
  });

  it("each vendor behind canonical_vendor() is its own entry, drawn from the registry", () => {
    for (const vendor of new Set(Object.values(VENDOR_BY_HARNESS))) {
      expect(DEFAULT_SHAPE_BY_VENDOR[vendor], vendor).toBeTruthy();
      expect(FACE_SHAPES).toContain(DEFAULT_SHAPE_BY_VENDOR[vendor]);
    }
  });

  it("an agent that declared nothing is not a vendor: it draws the undeclared mark, not a hex", () => {
    expect(faceShape("", "")).toBe("undeclared");
    expect(faceShape("undeclared", "")).toBe("undeclared");
    render(<AgentFace vendor="" model="" />);
    expect(face().getAttribute("data-shape")).toBe("undeclared");
    expect(drawn().getAttribute("d")).toBe(UNDECLARED_PATH);
    expect(drawn().getAttribute("fill")).toBe("var(--color-face-undeclared)");
  });

  it.each(FACE_SHAPES)("Agent Face draws the registry's %s when a theme asks for it", (shape) => {
    render(<AgentFace vendor="claude-code" model="opus" shape={shape} />);
    expect(face().getAttribute("data-shape")).toBe(shape);
    expect(drawn().getAttribute("d")).toBe(shapePath(shape));
  });
});

describe("AgentFace", () => {
  it("shape is the model family: two models of one family share a shape, another family differs", () => {
    expect(faceShape("claude-code", "opus")).toBe(faceShape("anthropic", "sonnet"));
    expect(faceShape("codex", "gpt-5")).not.toBe(faceShape("claude-code", "opus"));
  });

  it("standing alone, colour is the model family's default face colour", () => {
    render(<AgentFace vendor="claude-code" model="opus" />);
    expect(face().getAttribute("data-fill")).toBe("model");
    expect(face().getAttribute("data-family")).toBe("Anthropic");
    expect(drawn().getAttribute("fill")).toBe("var(--color-face-anthropic)");
    cleanup();
    render(<AgentFace vendor="codex" model="gpt-5" />);
    expect(face().getAttribute("data-family")).toBe("OpenAI");
    expect(drawn().getAttribute("fill")).toBe("var(--color-face-openai)");
  });

  it("two models of one family are one face; the label is what tells them apart", () => {
    render(<AgentFace vendor="claude-code" model="opus" />);
    const opus = { fill: drawn().getAttribute("fill"), d: drawn().getAttribute("d"), label: face().getAttribute("aria-label") };
    cleanup();
    render(<AgentFace vendor="claude-code" model="sonnet" />);
    expect(drawn().getAttribute("fill")).toBe(opus.fill);
    expect(drawn().getAttribute("d")).toBe(opus.d);
    expect(opus.label).toContain("opus");
    expect(face().getAttribute("aria-label")).toContain("sonnet");
  });

  it.each(Object.keys(ISSUE_COLOR) as IssueType[])("on a ticket, colour is the issue type (%s)", (t) => {
    render(<AgentFace vendor="claude-code" model="opus" issueType={t} />);
    expect(face().getAttribute("data-fill")).toBe(`issue:${t}`);
    expect(drawn().getAttribute("fill")).toBe(ISSUE_COLOR[t]);
    // The shape is still the family's.
    expect(face().getAttribute("data-shape")).toBe("square");
  });

  it("a caller's colour wins over both defaults", () => {
    render(<AgentFace vendor="claude-code" model="opus" issueType="bug" color="var(--color-swatch-3)" />);
    expect(drawn().getAttribute("fill")).toBe("var(--color-swatch-3)");
  });

  it("renders the plain, unstick and escalation variants", () => {
    const { rerender } = render(<AgentFace vendor="codex" model="gpt-5" />);
    expect(face().getAttribute("data-variant")).toBe("agent");
    expect(screen.queryByTestId("agent-face-unstick")).toBeNull();
    expect(screen.queryByTestId("agent-face-escalation")).toBeNull();

    rerender(<AgentFace vendor="codex" model="gpt-5" variant="unstick" />);
    expect(screen.getByTestId("agent-face-unstick")).toBeTruthy();
    expect(face().getAttribute("aria-label")).toContain("unstick agent");

    rerender(<AgentFace vendor="codex" model="gpt-5" variant="escalation" />);
    expect(screen.getByTestId("agent-face-escalation")).toBeTruthy();
    expect(face().getAttribute("aria-label")).toContain("escalation agent");
  });

  it.each([10, 16, 24, 40])("draws at size %i", (n) => {
    render(<AgentFace vendor="grok" model="grok-4" size={n} />);
    expect(face().getAttribute("width")).toBe(String(n));
  });

  it("clamps sizes outside 10 to 40", () => {
    expect(clampFaceSize(4)).toBe(10);
    expect(clampFaceSize(80)).toBe(40);
    expect(clampFaceSize(undefined)).toBe(16);
  });
});

describe("eyes and working (PRD-164 Faces)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    resetTheme();
  });

  const eyes = () => screen.queryByTestId("agent-face-eyes");

  it("a face with neither option renders the same markup as before", () => {
    const { container } = render(<AgentFace vendor="claude-code" model="opus" />);
    expect(container.innerHTML).toBe(
      '<svg role="img" aria-label="opus (Anthropic)" data-testid="agent-face" data-shape="square" ' +
        'data-variant="agent" data-size="16" data-family="Anthropic" data-fill="model" width="16" height="16" ' +
        'viewBox="0 0 20 20" class="inline-block shrink-0 overflow-visible"><title>opus (Anthropic)</title>' +
        '<path data-testid="agent-face-shape" d="M2 2h16v16H2z" fill="var(--color-face-anthropic)" ' +
        'fill-rule="evenodd"></path></svg>',
    );
  });

  it("a working agent's face has the closing-eyes style; an idle agent's face does not", () => {
    const { rerender } = render(<AgentFace vendor="claude-code" model="opus" eyes working />);
    expect(eyes()!.getAttribute("class")).toBe("kit-eyelid");
    rerender(<AgentFace vendor="claude-code" model="opus" eyes />);
    expect(eyes()!.getAttribute("class")).toBeNull();
  });

  it.each(FACE_SHAPES.flatMap((s) => [14, 40].map((n) => [s, n] as const)))(
    "eyes render on %s at %ipx",
    (shape, size) => {
      render(<AgentFace vendor="claude-code" model="opus" shape={shape} size={size} eyes />);
      expect(face().getAttribute("width")).toBe(String(size));
      expect(eyes()!.querySelectorAll("rect")).toHaveLength(2);
    },
  );

  it("with reduced motion matched, no face carries an animation class", () => {
    vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    const { container } = render(
      <>
        <AgentFace vendor="claude-code" model="opus" eyes working />
        <AgentFace vendor="claude-code" model="opus" variant="unstick" working />
        <AgentFace vendor="claude-code" model="opus" variant="escalation" working />
      </>,
    );
    expect(container.querySelectorAll(".kit-eyelid, .kit-orbit, .kit-lift")).toHaveLength(0);
  });

  it.each(["unstick", "escalation"] as const)("a saved theme does not change the %s agent's look", (variant) => {
    const props = { vendor: "claude-code", model: "opus", variant, issueType: "bug" as const, eyes: true };
    const first = render(<ThemedAgentFace {...props} />);
    const before = first.container.innerHTML;
    first.unmount();

    const theme = defaultTheme();
    theme.shapeBy = "issue";
    theme.issueShape.bug = "star";
    theme.issueColor.bug = "issue:feedback";
    saveTheme(theme);
    const { container } = render(<ThemedAgentFace {...props} />);
    expect(container.innerHTML).toBe(before);
    expect(eyes()).toBeNull();
  });
});
