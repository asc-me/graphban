import type { LiveRoom } from "@/lib/types";

import { dispatches, heldLabel, heldRows } from "./liveUtils";

/** The planner strip above the rooms (GRPH-2937): dispatches from delegation records, and
 *  the tickets each drain held back with its reason. A drain that sent no held set reads
 *  "not reported", never "nothing held". */
export function PlannerStrip({ rooms }: { rooms: LiveRoom[] }) {
  const sent = dispatches(rooms);
  const held = rooms.flatMap((r) => heldRows(r.board).map((h) => ({ ...h, project: r.name })));
  return (
    <section aria-label="Planner strip" className="rounded-[11px] border border-line-2 bg-surface-2 p-3.5">
      <div className="grid gap-3 md:grid-cols-2">
        <div>
          <h2 className="text-[13px] font-semibold">Dispatches</h2>
          {sent.length === 0 ? (
            <p className="mt-1 text-[11.5px] text-faint">No open delegations.</p>
          ) : (
            <ul className="mt-1 space-y-0.5">
              {sent.map(({ row, by, project }) => (
                <li key={row.id} data-testid="planner-dispatch" className="text-[11.5px] text-muted">
                  <span className="font-mono text-fg">{row.item}</span> · {by} → {row.requested_tier}{" "}
                  {row.lane} · {row.state} <span className="text-faint">{project}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
        <div>
          <h2 className="text-[13px] font-semibold">Held back</h2>
          {held.length === 0 ? (
            <p className="mt-1 text-[11.5px] text-faint">No drain has posted a held set.</p>
          ) : (
            <ul className="mt-1 space-y-0.5">
              {held.map((h, i) => (
                <li
                  key={`${h.project}:${h.drain}:${h.item ?? i}`}
                  data-testid="planner-held"
                  className="text-[11.5px] text-muted"
                >
                  {h.item === null ? (
                    <>
                      <span className="text-fg-2">{h.drain}</span>: not reported
                    </>
                  ) : (
                    <>
                      <span className="font-mono text-fg">{h.item}</span> {heldLabel(h.kind, h.detail).text}
                      {heldLabel(h.kind, h.detail).kind && (
                        <span className="text-faint"> ({heldLabel(h.kind, h.detail).kind})</span>
                      )}
                    </>
                  )}{" "}
                  <span className="text-faint">{h.project}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </section>
  );
}
