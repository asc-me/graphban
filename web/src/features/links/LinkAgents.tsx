import { AgentFace } from "@/components/kit/AgentFace";
import type { LinkPage } from "@/lib/api";

import "./link-page.css";

/** Two agent cards, one per project: the face, the project, model and machine, and what it is doing. */
export function LinkAgents({ page }: { page: LinkPage }) {
  return (
    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2" data-testid="link-agents">
      {page.agents.map((a) => {
        const project = a.project_id === page.from_project.id ? page.from_project : page.to_project;
        return (
          <div
            key={a.side}
            data-testid={`link-agent-${a.side}`}
            data-its-turn={a.its_turn ? "true" : "false"}
            className="min-w-0 rounded-[11px] border border-line-2 bg-surface-2 p-3"
          >
            <div className="flex items-center gap-3">
              <span className={a.its_turn ? "lp-turn-face" : undefined} data-testid={a.its_turn ? "link-agent-blink" : undefined}>
                <AgentFace vendor="" model={a.model} size={32} eyes working={a.its_turn} />
              </span>
              <div className="min-w-0">
                <div className="truncate text-[14px] font-medium text-fg">{project.name}</div>
                <div className="truncate text-[12px] text-faint">
                  {a.model || "model not chosen yet"}
                  {a.machine ? ` · ${a.machine}` : ""}
                </div>
              </div>
            </div>
            <div className="mt-2 flex items-center gap-2 text-[13px] text-muted" data-testid={`link-agent-doing-${a.side}`}>
              <span>{a.doing}</span>
              {a.its_turn && (
                <span className="lp-dots text-fg" data-testid="link-agent-dots" aria-hidden="true">
                  <span /><span /><span />
                </span>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}
