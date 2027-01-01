import * as React from "react";

import { AgentFace } from "@/components/kit/AgentFace";
import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { TicketChip } from "@/components/kit/TicketChip";
import { TicketStatus } from "@/components/kit/TicketStatus";
import { cn } from "@/lib/cn";

/** Remembered in the browser (GRPH-3526): a closed legend stays closed across a reload. */
export const LEGEND_CLOSED_KEY = "gb_live_legend_closed";

function loadClosed(): boolean {
  try {
    return window.localStorage.getItem(LEGEND_CLOSED_KEY) === "1";
  } catch {
    return false;
  }
}

function saveClosed(closed: boolean): void {
  try {
    if (closed) window.localStorage.setItem(LEGEND_CLOSED_KEY, "1");
    else window.localStorage.removeItem(LEGEND_CLOSED_KEY);
  } catch {
    // Storage disabled: the legend still opens and closes for this visit.
  }
}

const FACE_SHAPES = [
  { vendor: "claude", model: "opus", label: "Claude" },
  { vendor: "codex", model: "gpt-5", label: "GPT" },
  { vendor: "agy", model: "gemini-3", label: "Gemini" },
  { vendor: "gbagent", model: "", label: "Other" },
];

/**
 * The legend of Live's marks (GRPH-3526, PRD GRPH-P164 "Project chips and header"):
 * face shapes for model families, issue colours on ticket faces, waiting, needs you, bounces,
 * the unstick agent and the escalation agent. Every mark is the real kit component the rooms
 * draw, so the legend cannot drift from what is on the floor. It can be closed, and the
 * closed state is remembered in this browser.
 */
export function LiveLegend({ className }: { className?: string }) {
  const [closed, setClosed] = React.useState(loadClosed);
  function toggle() {
    setClosed((was) => {
      const next = !was;
      saveClosed(next);
      return next;
    });
  }
  return (
    <div data-testid="live-legend" className={cn("flex min-w-0 flex-wrap items-center gap-2", className)}>
      <button
        type="button"
        onClick={toggle}
        aria-expanded={!closed}
        aria-controls="live-legend-body"
        aria-label="Legend"
        title={closed ? "Show legend" : "Hide legend"}
        className={cn(
          "rounded-lg border border-control px-2 py-0.5 font-mono text-meta uppercase tracking-wide text-muted hover:border-control-hover hover:text-fg-2",
          !closed && "border-transparent text-faint",
        )}
      >
        <span aria-hidden="true">{closed ? "▸ Legend" : "▾"}</span>
        {!closed && <span className="sr-only">Legend</span>}
      </button>
      {!closed && (
        <div
          id="live-legend-body"
          role="region"
          aria-label="Legend"
          className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5 text-small text-muted-2"
        >
          <span data-testid="legend-face-shapes" className="contents">
            <span className="sr-only">Face shapes: </span>
            {FACE_SHAPES.map((f) => (
              <span key={f.label} data-testid="legend-face-shape" className="inline-flex items-center gap-1.5">
                <ThemedAgentFace vendor={f.vendor} model={f.model} size={14} />
                <span>{f.label}</span>
              </span>
            ))}
          </span>
          <span data-testid="legend-ticket-colors" className="contents">
            <span className="sr-only">Ticket colors: </span>
            <span data-testid="legend-ticket-color" className="inline-flex items-center gap-1.5">
              <ThemedAgentFace vendor="claude" model="opus" issueType="feature" size={14} eyes />
              <span>Feature</span>
            </span>
            <span data-testid="legend-ticket-color" className="inline-flex items-center gap-1.5">
              <ThemedAgentFace vendor="claude" model="opus" issueType="bug" size={14} eyes />
              <span>Bug</span>
            </span>
            <span data-testid="legend-ticket-color" className="inline-flex items-center gap-1.5">
              <ThemedAgentFace
                vendor="claude"
                model="opus"
                color="var(--color-faint)"
                size={14}
                eyes
              />
              <span>Chore</span>
            </span>
          </span>
          <span data-testid="legend-waiting" className="inline-flex items-center gap-1.5">
            <TicketStatus state="queued" compact />
            <span>
              <span className="sr-only">waiting </span>queued at a stage
            </span>
          </span>
          <span data-testid="legend-needs-you" className="inline-flex items-center gap-1.5">
            <TicketStatus state="blocked_needs_you" compact />
            <span>held, needs you</span>
          </span>
          <span data-testid="legend-bounced" className="inline-flex items-center gap-1.5">
            <TicketChip bounces={2} className="border-0 bg-transparent px-0 py-0" />
            <span>bounced back</span>
          </span>
          <span data-testid="legend-unstick" className="inline-flex items-center gap-1.5">
            <AgentFace variant="unstick" vendor="undeclared" model="undeclared" size={15} working />
            <span>unstick agent, sent by the drain</span>
          </span>
          <span data-testid="legend-escalation" className="inline-flex items-center gap-1.5">
            <AgentFace variant="escalation" vendor="undeclared" model="undeclared" size={15} />
            <span>escalation agent, a frontier model</span>
          </span>
        </div>
      )}
    </div>
  );
}
