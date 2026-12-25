import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { AgentFace, ISSUE_COLOR, type IssueType } from "./AgentFace";
import { clampFaceSize, faceShape } from "./shapes";

afterEach(() => cleanup());

const face = () => screen.getByTestId("agent-face");

describe("AgentFace", () => {
  it("shape is the model family: two Anthropic models share a shape, OpenAI differs", () => {
    expect(faceShape("claude-code", "opus")).toBe(faceShape("anthropic", "sonnet"));
    expect(faceShape("codex", "gpt-5")).not.toBe(faceShape("claude-code", "opus"));
    expect(faceShape("", "")).toBe("ring");
  });

  it("standing alone, colour is the model's", () => {
    render(<AgentFace vendor="claude-code" model="opus" />);
    expect(face().getAttribute("data-fill")).toBe("model:opus");
    expect(face().querySelector("path")!.getAttribute("fill")).toBe("var(--color-face-anthropic)");
  });

  it.each(Object.keys(ISSUE_COLOR) as IssueType[])("on a ticket, colour is the issue type (%s)", (t) => {
    render(<AgentFace vendor="claude-code" model="opus" issueType={t} />);
    expect(face().getAttribute("data-fill")).toBe(`issue:${t}`);
    expect(face().querySelector("path")!.getAttribute("fill")).toBe(ISSUE_COLOR[t]);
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
