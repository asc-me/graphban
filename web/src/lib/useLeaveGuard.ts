import * as React from "react";
import { useLocation, useNavigate } from "react-router-dom";

/** Marks the extra history entry that sits on this page while text is unsaved. */
const SENTINEL = "gbLeaveGuard";

function historyRecord(): Record<string, unknown> {
  const s = window.history.state;
  return s && typeof s === "object" ? { ...(s as Record<string, unknown>) } : {};
}

function hasSentinel() {
  const s = window.history.state;
  return !!(s && typeof s === "object" && (s as Record<string, unknown>)[SENTINEL]);
}

/** Push a same-URL entry so Back pops it and the router never leaves this page.
 *  React Router reads `idx` from `history.state`, so the sentinel keeps that field. */
function pushSentinel() {
  if (hasSentinel()) return;
  window.history.pushState({ ...historyRecord(), [SENTINEL]: true }, "", window.location.href);
}

function pageHref() {
  return window.location.pathname + window.location.search + window.location.hash;
}

/** Ask before the person leaves a page with text they have not saved (GRPH-3681).
 *
 *  `App.tsx` uses `BrowserRouter`, which is not a data router, so React Router's
 *  `useBlocker` throws there. This guard does the same job by hand:
 *  - while there is unsaved text, a sentinel history entry sits on the current URL, so
 *    Back pops that entry and `BrowserRouter` never accepts a different location;
 *  - a click on a link inside the app is stopped and held as `pending`;
 *  - closing the tab and a reload get the browser's own question (`beforeunload`).
 *  Nothing is written to browser storage. `stay` drops the question; `leave` goes on. */
export function useLeaveGuard(active: boolean) {
  const navigate = useNavigate();
  const location = useLocation();
  const href = location.pathname + location.search + location.hash;
  const pathname = location.pathname;
  const [pending, setPending] = React.useState<null | { kind: "link"; to: string } | { kind: "back" }>(null);
  const bypass = React.useRef(false);
  const activeRef = React.useRef(active);
  activeRef.current = active;
  const hrefRef = React.useRef(href);
  hrefRef.current = href;
  const pathRef = React.useRef(pathname);
  pathRef.current = pathname;

  // Keep the sentinel on top while the page is dirty. A Read/Edit `replace` overwrites
  // the current entry, so this re-pushes when `href` changes. Not during a confirmed leave:
  // the walk back passes this page's older entries (`?view=read`, then the bare path), each a
  // new `href`, and a sentinel pushed then sits in front of the walk and can stop it.
  // Pushing a sentinel while that walk is still going on also cancels the waiting back
  // in jsdom and the page never leaves.
  React.useEffect(() => {
    if (!active || bypass.current) return;
    pushSentinel();
  }, [active, href]);

  // After a save the extra entry would make the first Back a no-op. Drop it.
  React.useEffect(() => {
    if (active || !hasSentinel()) return;
    bypass.current = true;
    const clear = () => {
      window.removeEventListener("popstate", clear);
      bypass.current = false;
    };
    window.addEventListener("popstate", clear);
    window.history.back();
  }, [active]);

  React.useEffect(() => {
    if (!active) return;
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (bypass.current) return;
      e.preventDefault();
      e.returnValue = "";
    };
    const onClick = (e: MouseEvent) => {
      if (bypass.current || e.defaultPrevented || e.button !== 0) return;
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = (e.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null;
      if (!a || (a.target && a.target !== "_self") || a.hasAttribute("download")) return;
      const url = new URL(a.href, window.location.href);
      if (url.origin !== window.location.origin) return;
      // A jump inside this page (a heading link) does not leave it.
      if (url.pathname === pathname && url.hash) return;
      e.preventDefault();
      e.stopPropagation();
      setPending({ kind: "link", to: url.pathname + url.search + url.hash });
    };
    const onPopState = () => {
      if (bypass.current || !activeRef.current) return;
      // Back popped the sentinel (same URL) or, if it was missing, left the page.
      // Put the sentinel back so Stay keeps the person here, then ask.
      if (pageHref() !== hrefRef.current) {
        window.history.pushState({ ...historyRecord(), [SENTINEL]: true }, "", hrefRef.current);
      } else {
        pushSentinel();
      }
      setPending({ kind: "back" });
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    document.addEventListener("click", onClick, true);
    window.addEventListener("popstate", onPopState);
    return () => {
      window.removeEventListener("beforeunload", onBeforeUnload);
      document.removeEventListener("click", onClick, true);
      window.removeEventListener("popstate", onPopState);
    };
  }, [active, pathname]);

  const stay = React.useCallback(() => setPending(null), []);
  const leave = React.useCallback(() => {
    const p = pending;
    setPending(null);
    if (!p) return;
    bypass.current = true;
    if (p.kind === "link") {
      const dest = p.to;
      const go = () => {
        window.removeEventListener("popstate", go);
        navigate(dest);
        bypass.current = false;
      };
      if (hasSentinel()) {
        window.addEventListener("popstate", go);
        window.history.back();
      } else {
        navigate(dest);
        bypass.current = false;
      }
      return;
    }
    // Confirmed Back: skip the sentinel and any leftover same-path entries, and keep
    // the guard off until the address has actually left this page.
    const here = pathRef.current;
    const onPop = () => {
      if (window.location.pathname === here) {
        window.history.back();
        return;
      }
      window.removeEventListener("popstate", onPop);
      bypass.current = false;
    };
    window.addEventListener("popstate", onPop);
    window.history.back();
  }, [pending, navigate]);

  return { pending, stay, leave };
}
