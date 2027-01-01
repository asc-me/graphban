import * as React from "react";
import { useLocation, useNavigate } from "react-router-dom";

/** Ask before the person leaves a page with text they have not saved (GRPH-3681).
 *
 *  `App.tsx` uses `BrowserRouter`, which is not a data router, so React Router's
 *  `useBlocker` throws there. This guard does the same job by hand:
 *  - a click on a link inside the app is stopped and held as `pending`;
 *  - Back (`popstate`) is undone and held as `pending`;
 *  - closing the tab and a reload get the browser's own question (`beforeunload`).
 *  Nothing is written to browser storage. `stay` drops the question; `leave` goes on. */
export function useLeaveGuard(active: boolean) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const [pending, setPending] = React.useState<null | { kind: "link"; to: string } | { kind: "back" }>(null);
  const bypass = React.useRef(false);
  const undoing = React.useRef(false);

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
      if (bypass.current) return;
      if (undoing.current) {
        undoing.current = false;
        return;
      }
      // Put the address back where it was, then ask.
      undoing.current = true;
      window.history.go(1);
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
    if (p.kind === "link") navigate(p.to);
    else window.history.go(-1);
    // The guard stays off for this navigation only.
    setTimeout(() => { bypass.current = false; }, 0);
  }, [pending, navigate]);

  return { pending, stay, leave };
}
