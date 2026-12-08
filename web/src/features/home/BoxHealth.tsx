import * as React from "react";

import { cn } from "@/lib/cn";

type Registry = { add: (id: string) => void; remove: (id: string) => void };
const BoxHealthContext = React.createContext<Registry | null>(null);

/**
 * The one "Box health" line (GRPH-2344). HTTPS trust, the machine report and the agent
 * connection are notices about the box, not about the project's work, so they collapse into
 * a single line with a count; clicking it opens the individual notices.
 * Notices stay mounted while collapsed, so their polling and counts do not depend on it.
 */
export function BoxHealth({ children, defaultOpen = false }: { children: React.ReactNode; defaultOpen?: boolean }) {
  const [ids, setIds] = React.useState<string[]>([]);
  const [open, setOpen] = React.useState(defaultOpen);
  const registry = React.useMemo<Registry>(
    () => ({
      add: (id) => setIds((cur) => (cur.includes(id) ? cur : [...cur, id])),
      remove: (id) => setIds((cur) => cur.filter((x) => x !== id)),
    }),
    [],
  );
  return (
    <BoxHealthContext.Provider value={registry}>
      <div data-testid="box-health" data-count={ids.length} className={cn(!ids.length && "hidden")}>
        <button
          type="button"
          data-testid="box-health-toggle"
          aria-expanded={open}
          aria-controls="box-health-notices"
          onClick={() => setOpen((v) => !v)}
          className="mb-4 flex w-full items-center gap-2 rounded-lg border border-control p-3 text-left text-[13px] text-fg-2"
        >
          <span className="font-semibold">Box health</span>
          <span data-testid="box-health-count" className="rounded-full bg-surface-3 px-2 text-[12px] tabular-nums">
            {ids.length}
          </span>
          <span className="ml-auto text-[12px] text-muted">{open ? "Hide" : "Show"}</span>
        </button>
        <div id="box-health-notices" data-testid="box-health-notices" hidden={!open}>
          {children}
        </div>
      </div>
    </BoxHealthContext.Provider>
  );
}

/**
 * Wraps one box notice. It throws outside <BoxHealth>, so a banner rendered anywhere else
 * fails at once instead of quietly restoring a second banner stack.
 */
export function BoxNotice({ id, children }: { id: string; children: React.ReactNode }) {
  const registry = React.useContext(BoxHealthContext);
  if (!registry) throw new Error(`Box notice "${id}" must render inside <BoxHealth>`);
  React.useEffect(() => {
    registry.add(id);
    return () => registry.remove(id);
  }, [registry, id]);
  return <>{children}</>;
}
