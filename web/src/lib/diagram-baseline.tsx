import { Link, useLocation } from "react-router-dom";

import { cn } from "@/lib/cn";
import { projectPath, tagFromPath } from "@/lib/routes";

/** The rebaseline action on the PRD that holds this diagram.
 *  A `/p/:tag/` page keeps the tag; a flat route stays flat. */
export function rebaselineHref(prdId: string, pathname?: string): string {
  const path = pathname ?? (typeof window === "undefined" ? "/" : window.location.pathname);
  const tag = tagFromPath(path);
  const sub = `prds/${encodeURIComponent(prdId)}#request-rebaseline`;
  return tag ? projectPath(tag, sub) : `/${sub}`;
}

/** What an editor says when an approved PRD's diagram cannot change.
 *  The link is the rebaseline action, not a second copy of the body. */
export function DiagramBaselineRefusal({ prdId, className }: { prdId: string; className?: string }) {
  const { pathname } = useLocation();
  return (
    <p data-testid="diagram-baseline-refusal" className={cn("my-2 text-[13px] text-fg-2", className)}>
      This diagram is part of the approved PRD&apos;s frozen baseline. The PRD needs a{" "}
      <Link to={rebaselineHref(prdId, pathname)} data-testid="diagram-rebaseline" className="underline">
        rebaseline
      </Link>
      .
    </p>
  );
}
