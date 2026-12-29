/** GRPH-3255 — a mind map folds by branch; selecting a branch dims the others and can
 *  start a flow. The dispatch tests render `Markdown` itself: the reader is only useful
 *  if the fence actually reaches it. */

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MindMapReader } from "@/features/canvas/MindMapReader";
import { readMindMap } from "@/lib/canvas";
import { Markdown } from "@/lib/markdown";

vi.mock("@/lib/queries", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/queries")>();
  return {
    ...actual,
    useStartFlow: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

afterEach(() => cleanup());

const MAP = [
  "mindmap",
  "  root((Product))",
  "    Sign in",
  "      Email",
  "      SSO",
  "    Billing",
].join("\n");
const FENCE = "```mermaid\n" + MAP + "\n```";
const map = readMindMap(MAP)!;
const idOf = (label: string) => map.nodes.find((n) => n.label === label)!.id;

function branch(label: string): HTMLElement {
  return screen.getByRole("button", { name: label });
}

function nodeRow(label: string): HTMLElement {
  return screen.getByTestId("mindmap-reader").querySelector(`[data-node-id="${idOf(label)}"]`)!;
}

describe("GRPH-3255: a mind map folds by branch", () => {
  it("folding a branch hides its descendants and keeps the branch; unfolding restores them", () => {
    render(<MindMapReader map={map} />);
    expect(branch("Email")).toBeTruthy();
    expect(branch("SSO")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Fold Sign in" }));
    expect(screen.queryByRole("button", { name: "Email" })).toBeNull();
    expect(screen.queryByRole("button", { name: "SSO" })).toBeNull();
    expect(branch("Sign in")).toBeTruthy();
    expect(branch("Billing")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Unfold Sign in" }));
    expect(branch("Email")).toBeTruthy();
    expect(branch("SSO")).toBeTruthy();
  });

  it("selecting a branch dims every node outside it; selecting again dims nothing", () => {
    render(<MindMapReader map={map} />);
    expect(nodeRow("Product").hasAttribute("data-dimmed")).toBe(false);

    fireEvent.click(branch("Sign in"));
    expect(nodeRow("Sign in").hasAttribute("data-dimmed")).toBe(false);
    expect(nodeRow("Email").hasAttribute("data-dimmed")).toBe(false);
    expect(nodeRow("SSO").hasAttribute("data-dimmed")).toBe(false);
    expect(nodeRow("Product").hasAttribute("data-dimmed")).toBe(true);
    expect(nodeRow("Billing").hasAttribute("data-dimmed")).toBe(true);

    fireEvent.click(branch("Sign in"));
    expect(nodeRow("Product").hasAttribute("data-dimmed")).toBe(false);
    expect(nodeRow("Billing").hasAttribute("data-dimmed")).toBe(false);
  });

  it("a selected branch offers to start a flow when the reader knows its document", () => {
    const { unmount } = render(<MindMapReader map={map} flowSource={{ projectId: "P1", docId: "DOC-1" }} />);
    expect(screen.queryByTestId("start-flow")).toBeNull();
    fireEvent.click(branch("Sign in"));
    expect(screen.getByTestId("start-flow")).toBeTruthy();
    expect(screen.getByTestId("start-flow-kind").getAttribute("aria-label")).toBe("Diagram kind from Sign in");
    unmount();

    // Without a source document the branch still selects and dims, but offers no start.
    render(<MindMapReader map={map} />);
    fireEvent.click(branch("Sign in"));
    expect(screen.queryByTestId("start-flow")).toBeNull();
    expect(nodeRow("Billing").hasAttribute("data-dimmed")).toBe(true);
  });

  it("an empty mind map says it has no branches", () => {
    render(<MindMapReader map={readMindMap("mindmap")!} />);
    expect(screen.getByTestId("mindmap-empty").textContent).toBe("The mind map has no branches.");
  });
});

describe("GRPH-3332: marks in a label are drawn styled, never as typed or as HTML", () => {
  const MARKED = [
    "mindmap",
    "  root((Product))",
    '    id1["`**Root** with a second line`"]',
    "    *it* plain",
    "    <b>Bold</b> and <i>italic</i> word",
    "    <span>Span</span> word",
    "    <script>Boo</script>",
  ].join("\n");
  const marked = readMindMap(MARKED)!;

  it("bold and italic marks are drawn styled, with no asterisks shown", () => {
    render(<MindMapReader map={marked} />);
    const root = screen.getByRole("button", { name: "Root with a second line" });
    expect(root.querySelector("strong")!.textContent).toBe("Root");
    expect(root.textContent).toBe("Root with a second line");
    const italic = screen.getByRole("button", { name: "it plain" });
    expect(italic.querySelector("em")!.textContent).toBe("it");
    expect(italic.textContent).toBe("it plain");
  });

  it("overlapping delimiters and spaced HTML marks draw as combined styles", () => {
    const dotted = "\u0130";
    const map = readMindMap([
      "mindmap",
      "  root",
      "    ***Both***",
      "    **Bold *inner***",
      "    <b> Bold </b>",
      `    ${dotted} **bold**`,
    ].join("\n"))!;
    render(<MindMapReader map={map} />);

    const both = screen.getByRole("button", { name: "Both" });
    const bothEm = both.querySelector("em")!;
    expect(both.textContent).toBe("Both");
    expect(bothEm.textContent).toBe("Both");
    expect(bothEm.parentElement!.tagName).toBe("STRONG");
    expect(both.textContent).not.toContain("*");

    const inner = screen.getByRole("button", { name: "Bold inner" });
    const innerEm = inner.querySelector("em")!;
    expect(inner.textContent).toBe("Bold inner");
    expect(innerEm.textContent).toBe("inner");
    expect(innerEm.parentElement!.tagName).toBe("STRONG");
    expect([...inner.querySelectorAll("strong")].some((s) => s.textContent === "Bold")).toBe(true);
    expect(inner.textContent).not.toContain("*");

    const spaced = screen.getByRole("button", { name: "Bold" });
    expect(spaced.querySelector("strong")!.textContent).toBe("Bold");
    expect(spaced.textContent).toBe("Bold");
    expect(spaced.textContent).not.toContain("<");

    const capital = screen.getByRole("button", { name: `${dotted} bold` });
    expect(capital.textContent).toBe(`${dotted} bold`);
    expect(capital.querySelector("strong")!.textContent).toBe("bold");
    expect(capital.textContent).not.toContain("*");
  });

  it("<b> and <i> are drawn styled; any other tag never reaches the page as HTML", () => {
    const { container } = render(<MindMapReader map={marked} />);
    const html = screen.getByRole("button", { name: "Bold and italic word" });
    expect(html.querySelector("strong")!.textContent).toBe("Bold");
    expect(html.querySelector("em")!.textContent).toBe("italic");
    expect(html.textContent).toBe("Bold and italic word");
    // A tag mermaid does not read stays the typed text, escaped by React — never an element.
    expect(screen.getByRole("button", { name: "<span>Span</span> word" }).textContent)
      .toBe("<span>Span</span> word");
    expect(screen.getByRole("button", { name: "<script>Boo</script>" }).textContent)
      .toBe("<script>Boo</script>");
    expect(container.querySelector("button span")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
  });

  it("underscore marks and <strong>/<em> are drawn styled, as mermaid draws them", () => {
    const map = readMindMap([
      "mindmap",
      "  root",
      "    _it_ plain",
      "    __Bold__ word",
      "    <strong>Strong</strong> and <em>Em</em>",
      "    snake_case_name",
    ].join("\n"))!;
    render(<MindMapReader map={map} />);

    const italic = screen.getByRole("button", { name: "it plain" });
    expect(italic.querySelector("em")!.textContent).toBe("it");
    expect(italic.querySelector("strong")).toBeNull();
    expect(italic.textContent).toBe("it plain");

    const bold = screen.getByRole("button", { name: "Bold word" });
    expect(bold.querySelector("strong")!.textContent).toBe("Bold");
    expect(bold.querySelector("em")).toBeNull();
    expect(bold.textContent).toBe("Bold word");

    const tags = screen.getByRole("button", { name: "Strong and Em" });
    expect(tags.querySelector("strong")!.textContent).toBe("Strong");
    expect(tags.querySelector("em")!.textContent).toBe("Em");
    expect(tags.textContent).toBe("Strong and Em");
    expect(tags.textContent).not.toContain("<");

    // An underscore inside a word is part of the word, not a mark.
    const snake = screen.getByRole("button", { name: "snake_case_name" });
    expect(snake.querySelector("em")).toBeNull();
    expect(snake.textContent).toBe("snake_case_name");
  });

  it("a backslash-escaped mark is drawn as the mark itself, plain, with no backslash", () => {
    const map = readMindMap("mindmap\n  root\n    \\*not\\* it\n    #42;x#42; star")!;
    render(<MindMapReader map={map} />);
    const escaped = screen.getByRole("button", { name: "*not* it" });
    expect(escaped.textContent).toBe("*not* it");
    expect(escaped.querySelector("em")).toBeNull();
    // An entity is text too: `#42;` draws a star, it does not open a mark.
    const entity = screen.getByRole("button", { name: "*x* star" });
    expect(entity.textContent).toBe("*x* star");
    expect(entity.querySelector("em")).toBeNull();
  });

  it("a backtick span, underline, strike, sub and sup are drawn as elements", () => {
    const map = readMindMap([
      "mindmap",
      "  root",
      '    id1["a `code *x*` b"]',
      "    <u>Under</u> <s>gone</s> H<sub>2</sub>O x<sup>2</sup>",
    ].join("\n"))!;
    render(<MindMapReader map={map} />);

    const mono = screen.getByRole("button", { name: "a code *x* b" });
    expect(mono.querySelector("code")!.textContent).toBe("code *x*");
    expect(mono.querySelector("em")).toBeNull();
    expect(mono.textContent).toBe("a code *x* b");

    const styled = screen.getByRole("button", { name: "Under gone H2O x2" });
    expect(styled.querySelector("u")!.textContent).toBe("Under");
    expect(styled.querySelector("s")!.textContent).toBe("gone");
    expect(styled.querySelector("sub")!.textContent).toBe("2");
    expect(styled.querySelector("sup")!.textContent).toBe("2");
    expect(styled.textContent).toBe("Under gone H2O x2");
    expect(styled.textContent).not.toContain("<");
  });

  it("a flow started from a marked branch names the plain words, not the marks", () => {
    render(<MindMapReader map={marked} flowSource={{ projectId: "P1", docId: "DOC-1" }} />);
    fireEvent.click(screen.getByRole("button", { name: "Root with a second line" }));
    expect(screen.getByTestId("start-flow-kind").getAttribute("aria-label"))
      .toBe("Diagram kind from Root with a second line");
  });
});

describe("GRPH-3255: the fence reaches the reader", () => {
  it("Markdown draws a mind map fence with the fold/dim reader, not the mermaid renderer", () => {
    render(<Markdown source={FENCE} />);
    expect(screen.getByTestId("mindmap-reader")).toBeTruthy();
    expect(branch("Sign in")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Fold Sign in" }));
    expect(screen.queryByRole("button", { name: "Email" })).toBeNull();
  });

  it("Markdown passes its flow source down to the reader's start control", () => {
    render(<Markdown source={FENCE} flowSource={{ projectId: "P1", docId: "DOC-1" }} />);
    fireEvent.click(branch("Sign in"));
    expect(screen.getByTestId("start-flow")).toBeTruthy();
    expect(screen.getByTestId("start-flow-kind").getAttribute("aria-label")).toBe("Diagram kind from Sign in");
  });

  it("an empty mind map fence says so instead of drawing nothing", () => {
    render(<Markdown source={"```mermaid\nmindmap\n```"} />);
    expect(screen.getByTestId("mindmap-empty")).toBeTruthy();
  });

  it("mermaid's own example does not draw ::icon as a branch", () => {
    const src = [
      "```mermaid",
      "mindmap",
      "  root((mindmap))",
      "    Origins",
      "      Long history",
      "      ::icon(fa fa-book)",
      "      Popularisation",
      "```",
    ].join("\n");
    render(<Markdown source={src} />);
    expect(screen.getByTestId("mindmap-reader")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Long history" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "::icon(fa fa-book)" })).toBeNull();
  });

  it("a map the reader cannot draw falls back to Mermaid, not wrong branches", () => {
    // A link is something only Mermaid draws: the reader has no way to follow one.
    const source = '```mermaid\nmindmap\n  root\n    id1["[docs](https://example.com)"]\n```';
    render(<Markdown source={source} />);
    expect(screen.queryByTestId("mindmap-reader")).toBeNull();
    expect(screen.queryByRole("button", { name: "docs" })).toBeNull();
  });
});
