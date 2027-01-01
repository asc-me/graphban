import * as React from "react";

/** The lines of `text` that are headings, as the preview sees them (GRPH-3685): `#` to `######`
 *  followed by a space, not inside a ``` fence and not inside an HTML comment. */
export function headingLines(text: string): number[] {
  const out: number[] = [];
  let fenced = false;
  let inComment = false;
  text.split("\n").forEach((raw, i) => {
    if (!inComment && raw.startsWith("```")) {
      fenced = !fenced;
      return;
    }
    if (fenced) return;
    let line = raw;
    const startedInside = inComment;
    // Take the comment text out of the line, carrying an open comment to the next line.
    let visible = "";
    while (line.length) {
      if (inComment) {
        const end = line.indexOf("-->");
        if (end < 0) { line = ""; break; }
        line = line.slice(end + 3);
        inComment = false;
      } else {
        const start = line.indexOf("<!--");
        if (start < 0) { visible += line; line = ""; break; }
        visible += line.slice(0, start);
        line = line.slice(start + 4);
        inComment = true;
      }
    }
    if (!startedInside && /^#{1,6}\s+\S/.test(visible)) out.push(i);
  });
  return out;
}

/** Where `pos` on one side falls on the other, given where the headings sit on each. The
 *  headings are matched by their order. With a different number on each side, the extra
 *  ones are unmatched and move nothing. `null`: nothing to move to. */
export function mapScroll(from: number[], to: number[], pos: number): number | null {
  const n = Math.min(from.length, to.length);
  if (n === 0) return null;
  if (pos < from[0]) {
    return from[0] <= 0 ? to[0] : (pos / from[0]) * to[0];
  }
  for (let k = 0; k + 1 < n; k++) {
    if (pos < from[k + 1]) {
      const span = from[k + 1] - from[k];
      return span <= 0 ? to[k] : to[k] + ((pos - from[k]) / span) * (to[k + 1] - to[k]);
    }
  }
  // Past the last matched heading.
  if (n < from.length || n < to.length) return null;
  return to[n - 1] + (pos - from[n - 1]);
}

const STORAGE_KEY = "gb.prd.scrollTogether";

/** The switch: on at the start, and the choice is remembered in this browser. */
export function useScrollTogetherSetting(): [boolean, (on: boolean) => void] {
  const [on, setOn] = React.useState(() => {
    try {
      return window.localStorage.getItem(STORAGE_KEY) !== "off";
    } catch {
      return true;
    }
  });
  const set = React.useCallback((next: boolean) => {
    setOn(next);
    try {
      window.localStorage.setItem(STORAGE_KEY, next ? "on" : "off");
    } catch {
      // storage refused: the choice lasts until the page closes
    }
  }, []);
  return [on, set];
}

/** A hidden copy of the textarea, with the same width and font, whose lines are measured
 *  to find where each heading sits once the text has wrapped. */
function measureSource(ta: HTMLTextAreaElement, lines: string[], at: number[]): number[] {
  const cs = window.getComputedStyle(ta);
  const mirror = document.createElement("div");
  const st = mirror.style;
  st.position = "absolute";
  st.visibility = "hidden";
  st.left = "-99999px";
  st.top = "0";
  st.boxSizing = "border-box";
  st.width = `${ta.clientWidth + parseFloat(cs.borderLeftWidth) + parseFloat(cs.borderRightWidth)}px`;
  for (const p of ["fontFamily", "fontSize", "fontWeight", "fontStyle", "letterSpacing", "lineHeight", "tabSize", "paddingTop", "paddingRight", "paddingBottom", "paddingLeft", "borderLeftWidth", "borderRightWidth", "borderStyle"] as const) {
    st[p] = cs[p];
  }
  st.whiteSpace = "pre-wrap";
  st.overflowWrap = "break-word";
  lines.forEach((l) => {
    const d = document.createElement("div");
    d.textContent = l === "" ? "​" : l;
    mirror.appendChild(d);
  });
  document.body.appendChild(mirror);
  const pad = parseFloat(cs.paddingTop) || 0;
  const out = at.map((i) => (mirror.children[i] as HTMLElement).offsetTop - pad);
  mirror.remove();
  return out;
}

function measureView(view: HTMLElement): number[] {
  const top = view.getBoundingClientRect().top;
  const pad = parseFloat(window.getComputedStyle(view).paddingTop) || 0;
  return Array.from(view.querySelectorAll<HTMLElement>("h1[id],h2[id],h3[id],h4[id],h5[id],h6[id]")).map(
    (h) => h.getBoundingClientRect().top - top + view.scrollTop - pad,
  );
}

/** Scrolling the source brings the same section into view in the preview, and the reverse.
 *  Positions are measured when the text or the width changes, not on every scroll, and the
 *  scroll our own code causes is ignored. */
export function useScrollTogether(
  enabled: boolean,
  source: React.RefObject<HTMLTextAreaElement | null>,
  view: React.RefObject<HTMLElement | null>,
  body: string,
) {
  const marks = React.useRef<{ src: number[]; view: number[] }>({ src: [], view: [] });

  React.useEffect(() => {
    const ta = source.current;
    const pane = view.current;
    if (!enabled || !ta || !pane) return;
    let frame = 0;
    const remeasure = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const lines = ta.value.split("\n");
        marks.current = { src: measureSource(ta, lines, headingLines(ta.value)), view: measureView(pane) };
      });
    };
    remeasure();
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(remeasure);
    ro?.observe(ta);
    ro?.observe(pane);
    if (pane.firstElementChild) ro?.observe(pane.firstElementChild);

    // The scroll this code causes comes back as a scroll event on the other side; skip it.
    const ours = new WeakSet<HTMLElement>();
    const follow = (from: HTMLElement, to: HTMLElement, a: number[], b: number[]) => () => {
      if (ours.has(from)) {
        ours.delete(from);
        return;
      }
      const want = mapScroll(a, b, from.scrollTop);
      if (want === null) return;
      const before = to.scrollTop;
      to.scrollTop = want;
      if (to.scrollTop !== before) ours.add(to);
    };
    const onSource = () => follow(ta, pane, marks.current.src, marks.current.view)();
    const onView = () => follow(pane, ta, marks.current.view, marks.current.src)();
    ta.addEventListener("scroll", onSource, { passive: true });
    pane.addEventListener("scroll", onView, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      ro?.disconnect();
      ta.removeEventListener("scroll", onSource);
      pane.removeEventListener("scroll", onView);
    };
  }, [enabled, source, view, body]);
}
