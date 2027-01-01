import type { LiveRoom } from "@/lib/types";
import { cn } from "@/lib/cn";

import { roomTickets, ticketUrgency } from "./liveUtils";

/** A room needs a person when any of its tickets says so — the same rule Room uses. */
function needsPerson(room: LiveRoom): boolean {
  return roomTickets(room.board, room.unheld).some((t) => ticketUrgency(t) === "needs_you");
}

interface ProjectChipsProps {
  /** Every room in the filter, including hidden ones — a hidden chip can bring its room back. */
  rooms: LiveRoom[];
  visibleRooms: LiveRoom[];
  hidden: Set<string>;
  onToggle: (projectId: string) => void;
  onShowAll: () => void;
}

/**
 * Project chips below the header (GRPH-3525, PRD GRPH-P164 "Project chips and header"):
 * one chip per project in the filter shows or hides its room. Ends are fully round, as
 * the live-floor picture draws them. The chip reports its state with aria-pressed, keeps
 * the needs-you square while its room is hidden, and says "needs a person" in text a
 * screen reader can hear — the square itself is only the mark. "Show all" appears
 * whenever any room is hidden. This replaces the old "Hidden:" row.
 */
export function ProjectChips({ rooms, visibleRooms, hidden, onToggle, onShowAll }: ProjectChipsProps) {
  const anyHidden = rooms.some((r) => hidden.has(r.project_id));
  const visibleIds = new Set(visibleRooms.map((r) => r.project_id));
  return (
    <div data-testid="project-chips" className="flex flex-wrap items-center gap-2">
      <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Projects</span>
      <div role="group" aria-label="Project chips" className="flex flex-wrap items-center gap-1.5">
        {rooms.map((r) => {
          const hiddenRoom = !visibleIds.has(r.project_id);
          return (
            <button
              key={r.project_id}
              type="button"
              aria-pressed={!hiddenRoom}
              onClick={() => onToggle(r.project_id)}
              title={hiddenRoom ? `Show ${r.name}` : `Hide ${r.name}`}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-full border px-2 py-1 text-[12px]",
                hiddenRoom
                  ? "border-control text-muted"
                  : "border-control text-fg-2 hover:border-control-hover",
              )}
            >
              {needsPerson(r) && (
                <span
                  data-testid="project-chip-needs-you"
                  aria-hidden="true"
                  className="h-2 w-2 rounded-[1px] bg-st-needs_you"
                />
              )}
              <span className={cn(hiddenRoom && "opacity-60")}>{r.name}</span>
              {needsPerson(r) && <span className="sr-only">needs a person</span>}
            </button>
          );
        })}
      </div>
      {anyHidden && (
        <button
          type="button"
          onClick={onShowAll}
          className="rounded-lg border border-control px-2 py-1 text-[11.5px] text-muted hover:border-control-hover hover:text-fg-2"
        >
          Show all
        </button>
      )}
    </div>
  );
}
