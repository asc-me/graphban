import { Building2, ChevronDown, LogOut, Megaphone, Search, UserRound } from "lucide-react";
import * as React from "react";
import { useNavigate } from "react-router-dom";

import { Avatar } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { AlertsBell } from "@/components/shell/AlertsBell";
import { useAuth } from "@/features/auth/AuthContext";
import { useOptionalProjectId } from "@/features/ProjectContext";
import { ReportIssueDialog } from "@/features/reports/ReportIssueDialog";
import { useApiKeys, useMcpTools } from "@/lib/queries";
import { countWorkingKeys } from "@/lib/workingKeys";

export const TOP_BAR_JUMP_PLACEHOLDER = "Jump to a page, item, or PRD…";

export function TopBar({
  agentOpen,
  onToggleAgent,
  onOpenPalette,
  setupChip,
}: {
  agentOpen: boolean;
  onToggleAgent: () => void;
  onOpenPalette: () => void;
  /** `Finish setup n/N` (GRPH-P67 D8): shown until the quick start is finished. */
  setupChip?: { done: number; total: number; onOpen: () => void };
}) {
  const { user, logout } = useAuth();
  const projectId = useOptionalProjectId();
  // No number until the list has loaded and a project is known. A 0 before that
  // would be the loading state wearing a count (GRPH-2698).
  const { data: keys, isSuccess: keysLoaded } = useApiKeys();
  const working = keysLoaded && projectId ? countWorkingKeys(keys ?? [], projectId) : null;
  const { data: mcp, isError: mcpError, error: mcpErr } = useMcpTools();
  const navigate = useNavigate();
  const liveTools = mcp?.live ?? 0;
  const [reportOpen, setReportOpen] = React.useState(false);

  return (
    <header className="flex h-14 flex-none items-center gap-2 border-b border-line bg-header px-3 backdrop-blur-md md:gap-4 md:px-5">
      <div className="flex items-center gap-2.5">
        <LogoMark />
        <div className="hidden leading-none md:block">
          <div className="text-[15px] font-bold tracking-tight">Graphban</div>
          <div className="mt-0.5 font-mono text-meta uppercase text-faint">
            Agent memory · linear execution
          </div>
        </div>
      </div>

      <div className="hidden h-6 w-px bg-line-2 md:block" />

      <div className="relative min-w-0 max-w-[340px] flex-1">
        <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-muted opacity-60" />
        <input
          readOnly
          aria-label="Jump to"
          placeholder={TOP_BAR_JUMP_PLACEHOLDER}
          onFocus={(e) => {
            e.target.blur();
            onOpenPalette();
          }}
          className="h-[34px] w-full cursor-pointer rounded-[9px] border border-control bg-surface-2 pl-9 pr-3 text-[13px] md:pr-12 outline-none transition-colors focus:border-control-hover focus:bg-surface-3"
        />
        <button
          type="button"
          aria-label="Open command palette"
          onClick={onOpenPalette}
          className="absolute right-2.5 top-1/2 hidden -translate-y-1/2 rounded-[5px] md:block border border-control px-1.5 py-0.5 font-mono text-[10px] text-faint-2 hover:border-control-hover hover:text-faint"
        >
          ⌘K
        </button>
      </div>

      <div className="hidden flex-1 md:block" />

      {setupChip && (
        <button
          type="button"
          onClick={setupChip.onOpen}
          aria-label={`Finish setup, ${setupChip.done} of ${setupChip.total} steps done`}
          className={`${user ? "hidden md:flex" : "flex"} items-center gap-1.5 rounded-lg border border-[rgba(198,242,78,0.35)] bg-[rgba(198,242,78,0.06)] px-2.5 py-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-accent outline-none transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus [@media(hover:hover)_and_(pointer:fine)]:hover:bg-[rgba(198,242,78,0.12)]`}
        >
          Finish setup {setupChip.done}/{setupChip.total}
        </button>
      )}

      {mcpError ? (
        // A failed read never keeps the last good count (GRPH-1547): say unavailable, and why.
        <div
          data-testid="mcp-chip"
          data-state="unavailable"
          title={mcpErr instanceof Error ? mcpErr.message : String(mcpErr)}
          className="hidden items-center gap-1.5 rounded-lg border border-line px-2.5 md:flex py-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-muted"
        >
          <span className="h-1.5 w-1.5 rounded-full bg-muted" />
          MCP · unavailable
          <span className="sr-only"> — {mcpErr instanceof Error ? mcpErr.message : String(mcpErr)}</span>
        </div>
      ) : (
        <div data-testid="mcp-chip" data-state="live" className="hidden items-center gap-1.5 rounded-lg border border-[#1c2620] md:flex bg-[rgba(95,208,122,0.05)] px-2.5 py-1.5 font-mono text-[10.5px] uppercase tracking-[0.08em] text-st-done">
          <span className="blink h-1.5 w-1.5 rounded-full bg-st-done shadow-[0_0_8px_#5fd07a]" />
          MCP · {liveTools} tools live
          {working !== null && (
            <span
              className="text-muted-2"
              data-testid="working-keys-count"
              title="Working keys for this project and All projects"
            >
              · {working} working keys
            </span>
          )}
        </div>
      )}

      {user && <AlertsBell />}

      <Button variant="agent" size="sm" onClick={onToggleAgent} aria-pressed={agentOpen} data-tour="agent">
        <BrainIcon />
        <span className="sr-only md:not-sr-only">Agent</span>
      </Button>

      <div className="hidden h-6 w-px bg-line-2 md:block" />

      {user && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button
              aria-label={user.name}
              className="flex h-9 items-center gap-2 rounded-full border border-control bg-surface py-0.5 pl-0.5 pr-2 transition-colors hover:border-control-hover"
            >
              <Avatar initials={user.initials} color={user.avatar} color2={user.avatar2} pattern={user.avatar_pattern} size={28} />
              <ChevronDown size={12} className="text-faint" />
            </button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-[250px]">
            <div className="flex items-center gap-3 px-2 pb-3 pt-2">
              <Avatar initials={user.initials} color={user.avatar} color2={user.avatar2} pattern={user.avatar_pattern} size={38} />
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold">{user.name}</div>
                <div className="truncate font-mono text-small text-muted">@{user.handle}</div>
              </div>
            </div>
            {/* Below md the setup and MCP chips leave the bar and live here (GRPH-3609). */}
            {(
              <div className="md:hidden">
                <DropdownMenuSeparator />
                {setupChip && (
                  <DropdownMenuItem onSelect={() => setupChip.onOpen()}>
                    Finish setup {setupChip.done}/{setupChip.total}
                  </DropdownMenuItem>
                )}
                <DropdownMenuItem data-testid="mcp-menu-item">
                  {mcpError ? "MCP · unavailable" : `MCP · ${liveTools} tools live`}
                </DropdownMenuItem>
              </div>
            )}
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => navigate("/profile")}>
              <UserRound size={14} className="text-muted" />
              Profile
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={() => navigate("/profile#organizations")}>
              <Building2 size={14} className="text-muted" />
              Organizations
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => setReportOpen(true)}>
              <Megaphone size={14} className="text-muted" />
              Report an issue
            </DropdownMenuItem>
            <DropdownMenuItem onSelect={() => logout()}>
              <LogOut size={14} className="text-muted" />
              Sign out
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
      <ReportIssueDialog open={reportOpen} onOpenChange={setReportOpen} />
    </header>
  );
}

function LogoMark() {
  return (
    <div
      className="flex h-[26px] w-[26px] items-center justify-center rounded-[7px]"
      style={{
        background: "linear-gradient(150deg,#c6f24e,#8fd12e)",
        boxShadow: "0 0 0 1px rgba(198,242,78,.35),0 6px 18px rgba(198,242,78,.18)",
      }}
    >
      <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
        <path d="M3 2v12M3 4h8M3 8h6M3 12h9" stroke="#0a0c0e" strokeWidth="1.8" strokeLinecap="round" />
      </svg>
    </div>
  );
}

export function BrainIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none">
      <path
        d="M8 1.5c-2 0-3.2 1.4-3.2 3 0 .8.3 1.4.7 1.9-1 .5-1.7 1.5-1.7 2.8 0 1.9 1.4 3.3 3.2 3.3M8 1.5c2 0 3.2 1.4 3.2 3 0 .8-.3 1.4-.7 1.9 1 .5 1.7 1.5 1.7 2.8 0 1.9-1.4 3.3-3.2 3.3M8 1.5v11"
        stroke="#a78bfa"
        strokeWidth="1.3"
        strokeLinecap="round"
      />
    </svg>
  );
}
