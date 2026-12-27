import { ArrowDown, ArrowUp, Github, GripVertical, MoreHorizontal } from "lucide-react";
import * as React from "react";

import { AgentFace } from "@/components/kit/AgentFace";
import { TicketStatus, type TicketStatusState } from "@/components/kit/TicketStatus";
import { Dot } from "@/components/ui/badge";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/cn";
import { UNDECLARED } from "@/lib/modelFamily";
import { filedFromSentence } from "./ItemDetailPanel";
import { LineBadges, NeedsLine, type LineInfo } from "./LineBadges";
import { QuestionStateBadge } from "./QuestionStateBadge";
import { ReporterAvatar } from "./TrackerBoard";
import { CHECK_COLOR, PR_STATE_COLOR, STATUS_META, STATUS_ORDER } from "@/lib/meta";
import { relTime } from "@/lib/relTime";
import type { Item, Status } from "@/lib/types";

/** The Tags cell's width in px; the header slot and the row share it. */
export const TAGS_CELL_PX = 168;
const TAG_GAP_PX = 6; // gap-1.5
/** A chip's width: font-mono 10px runs ~6px a glyph, rounded up; px-1.5 each side and a 1px border. */
function chipPx(label: string): number {
  return Math.ceil(label.length * 6.2) + 14;
}

/**
 * The tags that fit the cell whole, and how many were dropped (GRPH-2208). A tag that does
 * not fit is dropped, never clipped, and a "+N" chip counts what was dropped — the chip's own
 * width is reserved before it is decided that a tag fits.
 */
export function fitTags(tags: string[], budget = TAGS_CELL_PX): { shown: string[]; hidden: number } {
  for (let k = tags.length; k >= 0; k--) {
    const hidden = tags.length - k;
    const widths = tags.slice(0, k).map(chipPx);
    if (hidden > 0) widths.push(chipPx(`+${hidden}`));
    const total = widths.reduce((a, w) => a + w, 0) + Math.max(0, widths.length - 1) * TAG_GAP_PX;
    if (total <= budget) return { shown: tags.slice(0, k), hidden };
  }
  return { shown: [], hidden: tags.length };
}

/** "#42" for an issue/PR URL, else the hostname. */
function ghRef(url: string): string {
  const m = url.match(/\/(?:issues|pull)\/(\d+)/);
  if (m) return `#${m[1]}`;
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return "link";
  }
}

/**
 * The kit Ticket Status for a tracker row (GRPH-2942), or null when the kit has no honest word.
 *
 * Five statuses map one to one. Blocked is decided by the server's `question_state`
 * (GRPH-P75 D1), never by who holds the row: `response_needed` waits on a person,
 * `checking` is being handled. A blocked row with neither — a dependency, merge or deploy
 * wait — claims neither, so it returns null and the row says plain "blocked" (PlainBlocked).
 */
export function rowTicketState(item: Pick<Item, "status" | "question_state">): TicketStatusState | null {
  switch (item.status) {
    case "in_progress":
      return "working";
    case "review":
      return "in_review";
    case "next":
      return "next";
    case "backlog":
      return "queued";
    case "done":
      return "done";
    case "blocked":
      if (item.question_state === "response_needed") return "blocked_needs_you";
      if (item.question_state === "checking") return "blocked_unstick";
      return null;
  }
}

/**
 * A blocked row that waits on neither a person nor an agent's check. The kit's Ticket Status
 * (PRD-144) has only "blocked (unstick on it)" and "blocked (needs you)", and this row is
 * neither, so it gets the tracker's own word with a still square mark: stopped, never pulsing.
 */
function PlainBlocked() {
  return (
    <span
      data-testid="row-blocked-plain"
      className="inline-flex flex-none items-center gap-1.5 whitespace-nowrap text-xs text-st-blocked"
    >
      <span aria-hidden="true" className="h-2 w-2 rounded-[1px] bg-current" />
      <span>blocked</span>
    </span>
  );
}

/** What clicking the ring does: the next stage of the flow; Blocked rejoins at In Progress. */
export function nextStatus(s: Status): Status {
  if (s === "blocked") return "in_progress";
  if (s === "done") return "done";
  return STATUS_ORDER[STATUS_ORDER.indexOf(s) + 1];
}

/**
 * The List view's column header (GRPH-2141). Its slots carry the same widths as
 * ItemRow's so each label sits over its column.
 */
export function ItemListHeader() {
  const th = "flex-none font-mono text-[10px] uppercase tracking-wide text-faint-2";
  return (
    <div
      role="row"
      data-testid="item-list-header"
      className="sticky top-0 z-[1] flex h-[30px] items-center gap-3 border-b border-l-2 border-line/70 border-l-transparent bg-surface px-4"
    >
      <span className="w-[14px] flex-none" aria-hidden />
      <span role="columnheader" className={cn(th, "w-[18px]")} title="Status">
        <span className="sr-only">Status</span>
      </span>
      <span role="columnheader" className={cn(th, "w-16")}>Key</span>
      <span role="columnheader" className={cn(th, "min-w-0 flex-1")}>Title</span>
      <span role="columnheader" className={cn(th, "w-[168px] text-right")}>Tags</span>
      <span role="columnheader" className={cn(th, "w-[48px] text-right")}>Effort</span>
      <span role="columnheader" className={cn(th, "w-[104px] text-right")}>Owner</span>
      <span role="columnheader" className={cn(th, "w-[52px] text-right")}>Updated</span>
      <span role="columnheader" className={cn(th, "w-[22px]")} title="Reporter">
        <span className="sr-only">Reporter</span>
      </span>
      <span className="w-7 flex-none" aria-hidden />
    </div>
  );
}

export function ItemRow({
  item,
  selected,
  onSelect,
  onStatus,
  onMoveUp,
  onMoveDown,
  canMoveUp,
  canMoveDown,
  dragHandlers,
  dragging,
  dragOver,
  lineInfo,
}: {
  lineInfo?: LineInfo;
  item: Item;
  selected: boolean;
  onSelect: () => void;
  onStatus: (s: Status) => void;
  onMoveUp: () => void;
  onMoveDown: () => void;
  canMoveUp: boolean;
  canMoveDown: boolean;
  dragHandlers: {
    onDragStart: (e: React.DragEvent) => void;
    onDragEnter: (e: React.DragEvent) => void;
    onDragEnd: (e: React.DragEvent) => void;
    onDragOver: (e: React.DragEvent) => void;
  };
  dragging: boolean;
  dragOver: boolean;
}) {
  return (
    <div
      draggable
      {...dragHandlers}
      onClick={onSelect}
      aria-selected={selected}
      className={cn(
        "group relative flex cursor-pointer items-center gap-3 border-b border-line/70 h-[45px] px-4 transition-colors",
        selected
          ? "border-l-2 border-l-accent bg-surface-3 pl-[calc(1rem-2px)]"
          : "border-l-2 border-l-transparent hover:bg-surface/60",
        dragging && "opacity-40",
        dragOver && "border-t-2 border-t-accent",
      )}
    >
      <GripVertical
        size={14}
        className="flex-none text-faint-2"
      />

      <button
        type="button"
        aria-label={`Status: ${STATUS_META[item.status].label}`}
        title={`${STATUS_META[item.status].label} — click to advance`}
        onClick={(e) => {
          e.stopPropagation();
          const next = nextStatus(item.status);
          if (next !== item.status) onStatus(next);
        }}
        className="flex size-[18px] flex-none items-center justify-center rounded-full border-2"
        style={{ borderColor: STATUS_META[item.status].color }}
      >
        <span
          className="size-1.5 rounded-full"
          style={{ background: item.status === "backlog" ? "transparent" : STATUS_META[item.status].color }}
        />
      </button>

      <span className="w-16 flex-none font-mono text-small text-faint">{item.id}</span>

      <span className="flex min-w-0 flex-1 items-center gap-2.5">
        {(() => {
          const state = rowTicketState(item);
          return state ? (
            <TicketStatus state={state} className="flex-none whitespace-nowrap" />
          ) : (
            <PlainBlocked />
          );
        })()}
        <span className="min-w-0 truncate text-[13.5px] text-fg-2">{item.title}</span>
        {item.filed_from && (
          <span
            data-testid="filed-from-row"
            className="min-w-0 max-w-[40%] flex-none truncate font-mono text-[10px] text-faint"
            title={filedFromSentence(item.filed_from)}
          >
            {filedFromSentence(item.filed_from)}
          </span>
        )}
        <NeedsLine needs={lineInfo?.needs} className="flex-none whitespace-nowrap" />
        <QuestionStateBadge state={item.question_state} />
        <LineBadges item={item} {...lineInfo} />

        {item.fidelity === "high" && (
          <span
            className="flex-none rounded-md border border-[#3a2f1a] bg-[rgba(224,179,74,0.08)] px-1.5 py-0.5 font-mono text-[9px] uppercase tracking-wide text-[#e0b34a]"
            title="High fidelity — needs a prototype before it can be specced"
          >
            proto
          </span>
        )}
        {item.pr && (
          <span
            className="flex flex-none items-center gap-1 font-mono text-[10px]"
            style={{ color: PR_STATE_COLOR[item.pr.state] ?? "#8b949e" }}
            title={`PR #${item.pr.number} · ${item.pr.state} · checks ${item.pr.checks}`}
          >
            #{item.pr.number}
            <span
              className="h-1.5 w-1.5 rounded-full"
              style={{ background: CHECK_COLOR[item.pr.checks] ?? "#8b949e" }}
            />
          </span>
        )}

        {item.github_url && !item.pr && (
          <a
            href={item.github_url}
            target="_blank"
            rel="noreferrer noopener"
            onClick={(e) => e.stopPropagation()}
            className="flex flex-none items-center gap-1 font-mono text-[10px] text-muted hover:text-fg"
            title={`Linked: ${item.github_url}`}
          >
            <Github size={11} />
            {ghRef(item.github_url)}
          </a>
        )}
      </span>

      <div className="flex w-[168px] flex-none items-center justify-end gap-1.5 overflow-hidden" data-testid="row-tags">
        {(() => {
          const { shown, hidden } = fitTags(item.tags);
          const chip =
            "flex-none whitespace-nowrap rounded-md border border-line-2 bg-surface-2 px-1.5 py-0.5 font-mono text-[10px] text-muted";
          return (
            <>
              {shown.map((t) => (
                <span key={t} data-testid="row-tag" className={chip}>
                  {t}
                </span>
              ))}
              {hidden > 0 && (
                <span
                  data-testid="row-tag-more"
                  className={chip}
                  title={item.tags.slice(shown.length).join(", ")}
                >
                  +{hidden}
                </span>
              )}
            </>
          );
        })()}
      </div>

      <span className="flex w-[48px] flex-none justify-end">
        {item.effort > 0 && (
          <span
            className="whitespace-nowrap rounded-md bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2"
            title="effort"
          >
            {item.effort} pts
          </span>
        )}
      </span>

      <span className="flex w-[104px] flex-none justify-end">
        {item.claimed_by ? (
          <span
            className="flex min-w-0 items-center gap-1 rounded-md border border-[rgba(198,242,78,0.3)] bg-[rgba(198,242,78,0.06)] px-1.5 py-0.5 font-mono text-meta text-accent"
            title={`Claimed by ${item.claimed_by}`}
          >
            <span className="blink h-1.5 w-1.5 flex-none rounded-full bg-accent" />
            <AgentFace
              size={12}
              vendor={item.holder?.vendor ?? UNDECLARED}
              model={item.holder?.model ?? UNDECLARED}
              name={item.claimed_by}
            />
            <span className="max-w-[64px] truncate">{item.claimed_by}</span>
          </span>
        ) : item.assignee ? (
          <span
            className="max-w-full truncate rounded-md border border-line-2 px-1.5 py-0.5 font-mono text-meta text-muted"
            title={`Assigned to ${item.assignee}`}
          >
            {item.assignee}
          </span>
        ) : (
          <span className="flex-none rounded-md border border-line px-1.5 py-0.5 font-mono text-meta text-faint-2">
            unassigned
          </span>
        )}
      </span>

      <span
        data-testid="row-updated"
        className="w-[52px] flex-none whitespace-nowrap text-right font-mono text-[10px] text-faint-2"
        title={item.updated_at || undefined}
      >
        {relTime(item.updated_at) ?? ""}
      </span>

      <span className="flex w-[22px] flex-none">
        {item.reporter?.avatar && (
          <ReporterAvatar name={item.reporter.name} color={item.reporter.avatar} size={22} />
        )}
      </span>

      <div className="w-7 flex-none opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100" onClick={(e) => e.stopPropagation()}>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button
              type="button"
              aria-label={`Actions for ${item.id}`}
              className="flex size-7 items-center justify-center rounded-md text-faint hover:bg-surface-3 hover:text-fg"
            >
              <MoreHorizontal size={14} />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem disabled={!canMoveUp} onSelect={onMoveUp}>
              <ArrowUp size={14} className="text-muted" />
              Move up
            </DropdownMenuItem>
            <DropdownMenuItem disabled={!canMoveDown} onSelect={onMoveDown}>
              <ArrowDown size={14} className="text-muted" />
              Move down
            </DropdownMenuItem>
            {STATUS_ORDER.filter((st) => st !== item.status).map((st) => (
              <DropdownMenuItem key={st} onSelect={() => onStatus(st)}>
                <Dot color={STATUS_META[st].color} />
                Set {STATUS_META[st].label}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </div>
  );
}
