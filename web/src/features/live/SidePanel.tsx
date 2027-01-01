import * as React from "react";

import { AgentChat } from "@/components/shell/AgentSidebar";
import { useProjectCtx } from "@/features/ProjectContext";
import { useConfig } from "@/lib/queries";
import { projectPath, rememberProjectTag } from "@/lib/routes";
import type { AlertRow, LiveFeed, LiveRoom } from "@/lib/types";

import { AlertsList, outsideNeedsPerson } from "./AlertsList";
import { LiveStreamPanel } from "./LiveStream";
import "./live.css";

/** The panel keeps a gap below its bottom edge so it never touches the window edge. */
const PANEL_BOTTOM_GAP = 16;
const PANEL_HEIGHT_VAR = "--live-side-panel-height";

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
  tab: SideTab;
  selectTab: (next: SideTab) => void;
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

/** Room clicks and tab controls share the same selection and storage. */
export function useSideTab() {
  const [tab, setTab] = React.useState<SideTab>(storedTab);

  function selectTab(next: SideTab) {
    setTab(next);
    try {
      window.localStorage.setItem(TAB_KEY, next);
    } catch {
      // A browser that refuses storage still switches the tab for this visit.
    }
  }

  return { tab, selectTab };
}

/**
 * At wide widths the panel is sticky beside the rooms, so its height must follow the space
 * actually left below its top edge (GRPH-3619). Below lg the CSS keeps the old rule: never
 * taller than the window, alerts scroll inside it.
 */
function useSidePanelHeight(ref: React.RefObject<HTMLElement | null>) {
  React.useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    let frame = 0;
    const update = () => {
      frame = 0;
      const top = el.getBoundingClientRect().top;
      const height = Math.max(0, Math.floor(window.innerHeight - top - PANEL_BOTTOM_GAP));
      el.style.setProperty(PANEL_HEIGHT_VAR, `${height}px`);
    };
    const schedule = () => {
      if (frame) return;
      if (typeof window.requestAnimationFrame === "function") {
        frame = window.requestAnimationFrame(update);
      } else {
        frame = window.setTimeout(update, 0);
      }
    };
    update();

    // Anything above the panel that changes the layout moves its top edge: observe the
    // ancestors' size, the scroll container's contents, and the window itself.
    const resize = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(schedule);
    if (resize) {
      for (let node = el.parentElement; node; node = node.parentElement) resize.observe(node);
    }
    let scroller: HTMLElement | null = null;
    for (let node = el.parentElement; node; node = node.parentElement) {
      const overflowY = window.getComputedStyle(node).overflowY;
      if (overflowY === "auto" || overflowY === "scroll") {
        scroller = node;
        break;
      }
    }
    const mutations =
      typeof MutationObserver === "undefined"
        ? null
        : new MutationObserver((records) => {
            // Changes inside the panel cannot move its top edge.
            if (records.some((r) => !el.contains(r.target))) schedule();
          });
    if (mutations) {
      mutations.observe(scroller ?? document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["class", "style", "hidden"],
        characterData: true,
      });
    }
    window.addEventListener("resize", schedule);
    // Capture catches the inner scroll container as well as the window.
    window.addEventListener("scroll", schedule, true);

    return () => {
      if (resize) resize.disconnect();
      if (mutations) mutations.disconnect();
      window.removeEventListener("resize", schedule);
      window.removeEventListener("scroll", schedule, true);
      if (frame) {
        if (typeof window.cancelAnimationFrame === "function") window.cancelAnimationFrame(frame);
        else window.clearTimeout(frame);
      }
      el.style.removeProperty(PANEL_HEIGHT_VAR);
    };
  }, [ref]);
}

/**
 * The Live side panel (GRPH-2941, GRPH-3524, PRD GRPH-P164 "Ask and Stream tabs"): the filter's
 * alerts in their own scrolling area, then Ask Graphban and Stream as two tabs sharing one
 * space below them. Alerts take at most half the panel when they are long, and only their own
 * height when they are short, so the spare room goes to the tabs. The chat and the stream fill
 * that tab area and scroll inside it; the tab row does not move when the tab changes. The
 * selected tab is remembered, and the chat stays mounted so text typed in it survives a trip
 * to Stream and back. Clicking a ticket in a room selects Stream filtered to that ticket, and
 * "Show everything" clears the filter. Its height follows the space left below its top edge
 * at wide widths (GRPH-3619).
 */
export function SidePanel({
  rooms,
  alerts,
  feed,
  servedAt,
  trackerTo,
  filterLabel,
  projectId,
  tab,
  selectTab,
  ticket,
  onClearTicket,
  onShowRoom,
}: SidePanelProps) {
  const { projects } = useProjectCtx();
  const { data: config } = useConfig();
  const hosted = config?.hosted_mode ?? false;
  const panelRef = React.useRef<HTMLElement>(null);
  useSidePanelHeight(panelRef);
  const tabRefs = React.useRef<Record<SideTab, HTMLButtonElement | null>>({
    ask: null,
    stream: null,
  });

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
      ref={panelRef}
      aria-label="Side panel"
      className="live-side-panel flex min-h-0 flex-col gap-4 lg:sticky lg:top-4"
    >
      {/* Long alerts stop at half the panel and scroll. Short alerts stay their own height
          so the unused part of that half goes to the tabs (GRPH-3524). */}
      <div
        data-testid="side-panel-alerts"
        className="max-h-[50%] min-h-0 shrink-0 overflow-y-auto"
      >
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
      <div className="flex min-h-0 flex-1 flex-col">
        <div
          role="tablist"
          aria-label="Side panel views"
          className="flex flex-none items-center gap-2"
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
                  ? "rounded-lg border border-control bg-surface-3 px-2.5 py-1 text-body font-medium text-fg"
                  : "px-2.5 py-1 text-body text-muted hover:text-fg-2"
              }
            >
              {t.label}
            </button>
          ))}
        </div>
        <div className="mt-3 flex min-h-0 flex-1 flex-col">
          <div
            role="tabpanel"
            id="live-side-panel-ask"
            aria-labelledby="live-side-tab-ask"
            hidden={tab !== "ask"}
            className="min-h-0 flex-1"
          >
            <section
              aria-label="Chat"
              className="flex h-full min-h-0 flex-col overflow-hidden rounded-[11px] border border-line-2 bg-surface-2"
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
            className="min-h-0 flex-1"
          >
            <section
              aria-label="Stream"
              className="flex h-full min-h-0 flex-col overflow-hidden rounded-[11px] border border-line-2 bg-surface-2 p-3.5"
            >
              <h2 className="shrink-0 text-[13px] font-semibold">Stream</h2>
              <p className="mt-0.5 shrink-0 text-[11.5px] text-muted">
                Agent, tool, ticket and time. Click a ticket id to narrow it.
              </p>
              <div className="mt-2 flex min-h-0 flex-1 flex-col">
                <LiveStreamPanel
                  feed={feed}
                  servedAt={servedAt}
                  trackerTo={trackerTo}
                  focusId={null}
                  focusLabel={null}
                  ticket={ticket}
                  onClearTicket={onClearTicket}
                  fill
                />
              </div>
            </section>
          </div>
        </div>
      </div>
    </aside>
  );
}
