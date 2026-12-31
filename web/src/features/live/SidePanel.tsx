import * as React from "react";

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

type SideTab = "ask" | "stream";

const TABS: { id: SideTab; label: string }[] = [
  { id: "ask", label: "Ask Graphban" },
  { id: "stream", label: "Stream" },
];

/** The tab the side panel remembered across reloads (GRPH-3524). Ask Graphban is first. */
const TAB_KEY = "graphban.live.sidePanel.tab";

function storedTab(): SideTab {
  try {
    return window.localStorage.getItem(TAB_KEY) === "stream" ? "stream" : "ask";
  } catch {
    return "ask";
  }
}

/**
 * The Live side panel (GRPH-2941, GRPH-3524, PRD GRPH-P164 "Ask and Stream tabs"): the filter's
 * alerts in their own scrolling area, then Ask Graphban and Stream as two tabs sharing one
 * space below them. The alerts scroll on their own so both tabs stay on screen in a short
 * window; the selected tab is remembered, and the chat stays mounted so text typed in it
 * survives a trip to Stream and back. Clicking a ticket in a room selects Stream filtered to
 * that ticket, and "Show everything" clears the filter.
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
  const [tab, setTab] = React.useState<SideTab>(storedTab);
  const tabRefs = React.useRef<Record<SideTab, HTMLButtonElement | null>>({
    ask: null,
    stream: null,
  });

  function selectTab(next: SideTab) {
    setTab(next);
    try {
      window.localStorage.setItem(TAB_KEY, next);
    } catch {
      // A browser that refuses storage still switches the tab for this visit.
    }
  }

  // A ticket chosen in a room is shown in the stream, so bring that tab forward. The effect
  // runs on a change of ticket, so the person can still switch back to Ask Graphban after.
  React.useEffect(() => {
    if (!ticket) return;
    setTab("stream");
    try {
      window.localStorage.setItem(TAB_KEY, "stream");
    } catch {
      // Ignore a refused write; the selected tab still changes.
    }
  }, [ticket]);

  function onTabKeyDown(e: React.KeyboardEvent<HTMLButtonElement>, id: SideTab) {
    const order = TABS.map((t) => t.id);
    const i = order.indexOf(id);
    let next: SideTab | null = null;
    if (e.key === "ArrowRight") next = order[(i + 1) % order.length]!;
    else if (e.key === "ArrowLeft") next = order[(i - 1 + order.length) % order.length]!;
    else if (e.key === "Home") next = order[0]!;
    else if (e.key === "End") next = order[order.length - 1]!;
    if (!next) return;
    e.preventDefault();
    selectTab(next);
    tabRefs.current[next]?.focus();
  }

  const tagOf = (projectId: string) => projects.find((p) => p.id === projectId)?.tag ?? null;
  const triageHref = (projectId: string, itemId: string) => {
    const tag = tagOf(projectId);
    const base = hosted && tag ? projectPath(tag, "triage") : "/triage";
    return `${base}?item=${encodeURIComponent(itemId)}`;
  };
  return (
    <aside
      aria-label="Side panel"
      className="flex flex-col gap-4 lg:sticky lg:top-4 lg:h-[calc(100vh-10rem)]"
    >
      <div data-testid="side-panel-alerts" className="overflow-y-auto lg:min-h-0 lg:flex-1">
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
      </div>
      <div className="flex flex-none flex-col">
        <div
          role="tablist"
          aria-label="Side panel views"
          className="flex flex-none items-center gap-4 border-b border-line px-1"
        >
          {TABS.map((t) => (
            <button
              key={t.id}
              ref={(el) => {
                tabRefs.current[t.id] = el;
              }}
              id={`live-side-tab-${t.id}`}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              aria-controls={`live-side-panel-${t.id}`}
              tabIndex={tab === t.id ? 0 : -1}
              onClick={() => selectTab(t.id)}
              onKeyDown={(e) => onTabKeyDown(e, t.id)}
              className={
                tab === t.id
                  ? "-mb-px border-b-2 border-accent px-1 pb-1.5 text-body font-medium text-fg"
                  : "-mb-px border-b-2 border-transparent px-1 pb-1.5 text-body text-muted hover:text-fg-2"
              }
            >
              {t.label}
            </button>
          ))}
        </div>
        <div
          role="tabpanel"
          id="live-side-panel-ask"
          aria-labelledby="live-side-tab-ask"
          hidden={tab !== "ask"}
          className="pt-3"
        >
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
        </div>
        <div
          role="tabpanel"
          id="live-side-panel-stream"
          aria-labelledby="live-side-tab-stream"
          hidden={tab !== "stream"}
          className="pt-3"
        >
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
        </div>
      </div>
    </aside>
  );
}
