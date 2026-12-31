import { AgentChat } from "@/components/shell/AgentSidebar";
import { useProjectCtx } from "@/features/ProjectContext";
import { useConfig } from "@/lib/queries";
import { projectPath, rememberProjectTag } from "@/lib/routes";
import type { AlertRow, LiveFeed, LiveRoom } from "@/lib/types";

import { AlertsList, outsideNeedsPerson } from "./AlertsList";
import { LiveStreamPanel } from "./LiveStream";

interface SidePanelProps {
  rooms: LiveRoom[];
  alerts: AlertRow[];
  feed: LiveFeed | undefined;
  servedAt: string;
  trackerTo: string;
  /** The filter's label, or null for "All projects" — then the chat is not filtered. */
  filterLabel: string | null;
  /** The project the chat and stream read: the filter's project. */
  projectId?: string;
  ticket: string | null;
  onClearTicket: () => void;
  /** Bring a ticket's room into view and mark that ticket for a moment. */
  onShowRoom?: (projectId: string, ticketId: string) => void;
}

/**
 * The Live side panel (GRPH-2941, PRD GRPH-P144 "Live side panel"): the filter's alerts in two
 * groups, the stream of events with a ticket filter, and the existing project chat scoped to
 * the filter. One filter drives rooms, planner strip, alerts, stream and chat together.
 */
export function SidePanel({
  rooms,
  alerts,
  feed,
  servedAt,
  trackerTo,
  filterLabel,
  projectId,
  ticket,
  onClearTicket,
  onShowRoom,
}: SidePanelProps) {
  const { projects } = useProjectCtx();
  const { data: config } = useConfig();
  const hosted = config?.hosted_mode ?? false;
  const tagOf = (projectId: string) => projects.find((p) => p.id === projectId)?.tag ?? null;
  const triageHref = (projectId: string, itemId: string) => {
    const tag = tagOf(projectId);
    const base = hosted && tag ? projectPath(tag, "triage") : "/triage";
    return `${base}?item=${encodeURIComponent(itemId)}`;
  };
  return (
    <aside aria-label="Side panel" className="space-y-4">
      <AlertsList
        rooms={rooms}
        alerts={alerts}
        triageHref={triageHref}
        onTriageClick={(projectId) => {
          const tag = tagOf(projectId);
          if (tag) rememberProjectTag(tag);
        }}
        onShowRoom={onShowRoom}
      />
      <section
        aria-label="Stream"
        className="rounded-[11px] border border-line-2 bg-surface-2 p-3.5"
      >
        <h2 className="text-[13px] font-semibold">Stream</h2>
        <p className="mt-0.5 text-[11.5px] text-muted">
          Agent, tool, ticket and time. Click a ticket id to narrow it.
        </p>
        <div className="mt-2">
          <LiveStreamPanel
            feed={feed}
            servedAt={servedAt}
            trackerTo={trackerTo}
            focusId={null}
            focusLabel={null}
            ticket={ticket}
            onClearTicket={onClearTicket}
          />
        </div>
      </section>
      <section
        aria-label="Chat"
        className="h-96 overflow-hidden rounded-[11px] border border-line-2 bg-surface-2"
      >
        <AgentChat
          projectId={projectId}
          scope={
            filterLabel
              ? {
                  label: filterLabel,
                  outside: outsideNeedsPerson(rooms, alerts),
                }
              : undefined
          }
        />
      </section>
    </aside>
  );
}
