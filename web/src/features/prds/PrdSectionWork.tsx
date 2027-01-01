import { useQuery } from "@tanstack/react-query";
import * as React from "react";
import { Link } from "react-router-dom";

import { api } from "@/lib/api";
import { useItems } from "@/lib/queries";
import type { Prd, PrdCoverageSection } from "@/lib/types";

/** What was built for each section, beside the section's heading on the reading page
 *  (GRPH-3684). The numbers come from the call the Coverage tab makes, matched by the section
 *  name the server returns; whether a section is framing is the server's `implementable`, never
 *  worked out from the text here. Before approval there is nothing to show. */

export function usePrdSectionWork(prd: Prd) {
  const shown = prd.status === "approved" || prd.status === "closed";
  const q = useQuery({
    queryKey: ["prd-coverage", prd.id],
    queryFn: () => api.prdCoverage(prd.id),
    enabled: shown,
  });
  const [open, setOpen] = React.useState<string | null>(null);
  const sections: PrdCoverageSection[] = shown && !q.isError && q.data ? q.data.sections ?? [] : [];
  const sectionFor = (text: string) => sections.find((s) => s.section === text && s.implementable);
  return { shown, q, open, setOpen, sectionFor };
}

export function chipText(s: PrdCoverageSection): string {
  return s.item_count > 0 ? `${s.done} of ${s.item_count} done` : "no items yet";
}

export function SectionChip({ section, active, onOpen }: { section: PrdCoverageSection; active: boolean; onOpen: () => void }) {
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-expanded={active}
      data-testid="prd-section-chip"
      data-section={section.section}
      className="rounded-md border border-control bg-surface-2 px-2 py-0.5 font-mono text-[10.5px] text-muted hover:text-fg"
    >
      {chipText(section)}
    </button>
  );
}

/** One line in the facts while coverage is loading or when it could not be read. */
export function CoverageLine({ state }: { state: { shown: boolean; q: { isLoading: boolean; isError: boolean; refetch: () => unknown } } }) {
  if (!state.shown) return null;
  if (state.q.isError) {
    return (
      <p className="text-small text-muted" data-testid="prd-coverage-line">
        Coverage could not be read.{" "}
        <button type="button" className="text-accent underline" onClick={() => state.q.refetch()} data-testid="prd-coverage-retry">Retry</button>
      </p>
    );
  }
  if (state.q.isLoading) return <p className="text-small text-muted" data-testid="prd-coverage-line">Loading coverage…</p>;
  return null;
}

/** The section's items at the side, over the facts. Escape or Close hands focus back to the chip. */
export function SectionWorkPanel({ prd, section, onClose }: { prd: Prd; section: PrdCoverageSection; onClose: () => void }) {
  const items = useItems(prd.project_id);
  const closeRef = React.useRef<HTMLButtonElement>(null);
  React.useEffect(() => { closeRef.current?.focus({ preventScroll: true }); }, [section.section]);
  const ids = new Set(section.item_ids ?? []);
  const rows = (items.data ?? []).filter((it) => ids.has(it.id));
  return (
    <div
      role="dialog"
      aria-label={`Items for ${section.section}`}
      data-testid="prd-section-panel"
      onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); onClose(); } }}
      className="flex flex-col gap-2 overflow-y-auto border border-line-2 bg-surface-2 p-3 text-small shadow-lg max-md:fixed max-md:inset-x-0 max-md:bottom-0 max-md:z-30 max-md:max-h-[55vh] max-md:rounded-t-lg md:absolute md:inset-0 md:z-10 md:rounded-lg"
    >
      <div className="flex items-center gap-2">
        <span className="min-w-0 flex-1 font-semibold [overflow-wrap:anywhere]">{section.section}</span>
        <button ref={closeRef} type="button" onClick={onClose} className="text-accent underline" data-testid="prd-section-close">Close</button>
      </div>
      {items.isLoading ? (
        <p className="text-muted">Loading items…</p>
      ) : items.isError ? (
        <p className="text-muted">Items could not be read.</p>
      ) : rows.length === 0 ? (
        <p className="text-muted">No items yet.</p>
      ) : (
        <ul className="space-y-1">
          {rows.map((it) => (
            <li key={it.id} className="flex items-center gap-2" data-testid="prd-section-item">
              <Link to={`/tracker?select=${encodeURIComponent(it.id)}`} className="w-[72px] flex-none font-mono text-[10px] text-accent underline">{it.id}</Link>
              <span className="min-w-0 flex-1 truncate text-fg-2">{it.title}</span>
              <span className="font-mono text-[10px] text-muted">{it.status}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
