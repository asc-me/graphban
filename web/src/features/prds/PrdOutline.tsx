import { useQuery } from "@tanstack/react-query";
import * as React from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { outlineOf } from "@/lib/markdown";

/** The `##` headings of the PRD in order, for the Read view (GRPH-3682). At 768 px and
 *  wider it is a column that stays in view; below that it is a menu at the top that stays
 *  in reach and closes after a choice. The heading being read is marked `aria-current`. */
export function PrdOutline({ prdId, body, scroller }: { prdId: string; body: string; scroller: React.RefObject<HTMLElement | null> }) {
  const outline = React.useMemo(() => outlineOf(body), [body]);
  const navigate = useNavigate();
  const { search } = useLocation();
  const [current, setCurrent] = React.useState("");
  const [open, setOpen] = React.useState(false);
  const { data: cov } = useQuery({ queryKey: ["prd-coverage", prdId], queryFn: () => api.prdCoverage(prdId) });
  const openWork = (text: string): number => {
    const s = cov?.sections?.find((c) => c.section === text);
    return s ? Math.max(0, s.item_count - s.done - s.resolved) : 0;
  };

  // The current heading is the last one whose top has reached the top of the text.
  React.useEffect(() => {
    const box = scroller.current;
    if (!box || outline.length === 0) return;
    const update = () => {
      let now = outline[0].id;
      if (box.scrollHeight > 0) {
        const top = box.getBoundingClientRect().top + 100;
        for (const h of outline) {
          const el = document.getElementById(h.id);
          if (el && el.getBoundingClientRect().top <= top) now = h.id;
        }
      }
      setCurrent(now);
    };
    update();
    box.addEventListener("scroll", update, { passive: true });
    return () => box.removeEventListener("scroll", update);
  }, [outline, scroller]);

  if (outline.length === 0) return null;

  const choose = (e: React.MouseEvent, id: string) => {
    e.preventDefault();
    const el = document.getElementById(id);
    if (el) {
      const calm = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
      el.scrollIntoView?.({ block: "start", behavior: calm ? "auto" : "smooth" });
      if (!el.hasAttribute("tabindex")) el.tabIndex = -1;
      el.focus({ preventScroll: true });
    }
    setCurrent(id);
    setOpen(false);
    navigate({ search, hash: `#${id}` }, { replace: true });
  };

  const list = (
    <ol className="flex flex-col gap-0.5" data-testid="prd-outline-list">
      {outline.map((h) => {
        const n = openWork(h.text);
        return (
          <li key={h.id}>
            <a
              href={`#${h.id}`}
              onClick={(e) => choose(e, h.id)}
              aria-current={current === h.id ? "location" : undefined}
              data-testid="prd-outline-link"
              className={cn(
                "flex items-baseline justify-between gap-2 rounded-md px-2 py-1 text-[12.5px] [overflow-wrap:anywhere]",
                current === h.id ? "bg-surface-4 text-fg" : "text-muted hover:text-fg",
              )}
            >
              <span>{h.text}</span>
              {n > 0 && (
                <span className="flex-none rounded bg-surface-4 px-1.5 font-mono text-[10px] text-muted-2" title={`${n} open`} data-testid="prd-outline-open">
                  {n}
                </span>
              )}
            </a>
          </li>
        );
      })}
    </ol>
  );

  return (
    <>
      {/* 768 px and wider: a column that stays in view while the text scrolls. */}
      <nav
        aria-label="Outline"
        data-testid="prd-outline"
        className="sticky top-0 hidden max-h-[calc(100vh-8rem)] w-[220px] flex-none self-start overflow-y-auto md:block"
      >
        {list}
      </nav>
      {/* Below 768 px: a menu that stays in reach and closes after a choice. */}
      <nav aria-label="Outline" data-testid="prd-outline-menu" className="sticky top-0 z-10 -mx-5 -mt-5 mb-3 border-b border-line bg-bg px-5 py-2 md:hidden">
        <button
          type="button"
          onClick={() => setOpen((o) => !o)}
          aria-expanded={open}
          data-testid="prd-outline-toggle"
          className="rounded-md border border-line-2 px-3 py-1 text-[12px] text-muted"
        >
          Sections
        </button>
        {open && <div className="mt-2 max-h-[50vh] overflow-y-auto" data-testid="prd-outline-menu-list">{list}</div>}
      </nav>
    </>
  );
}
