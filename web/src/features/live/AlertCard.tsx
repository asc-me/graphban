import { Link } from "react-router-dom";

import { AgentFace } from "@/components/kit/AgentFace";
import { STAGE_LABEL } from "@/components/kit/StageStrip";
import { cn } from "@/lib/cn";
import type { LiveStage } from "@/lib/types";

export interface AlertCardProps {
  /** A card that needs a person, or one an agent is handling in the unstick colour. */
  variant: "person" | "handled";
  projectLabel: string;
  projectTag?: string | null;
  stage?: LiveStage | null;
  askedBy?: string | null;
  question: string;
  /** Why the ticket is waiting. */
  reason?: string | null;
  /** A recommended answer, shown as text; accepting it happens in Triage. */
  recommendation?: string | null;
  /** The alert's question in Triage, in the alert's own project. */
  triageHref?: string | null;
  onTriageClick?: () => void;
  /** Present only when the alert names a ticket. */
  onShowRoom?: (() => void) | null;
  /** The agent already handling the ticket, for a handled card. */
  handledBy?: string | null;
  className?: string;
}

/**
 * One alert card (GRPH-3523, PRD GRPH-P164 "Alert cards"): project and stage, who raised it,
 * the question, the reason it is waiting, and, when one exists, the recommended answer as
 * text. A person's card offers "Answer in Triage" and "Show room" (only with a ticket); an
 * alert being handled is in the unstick colour, names the agent and says there is nothing to
 * do yet. There is no control here that accepts a recommendation.
 */
export function AlertCard({
  variant,
  projectLabel,
  projectTag,
  stage,
  askedBy,
  question,
  reason,
  recommendation,
  triageHref,
  onTriageClick,
  onShowRoom,
  handledBy,
  className,
}: AlertCardProps) {
  const person = variant === "person";
  const tone = person ? "text-st-needs_you" : "text-st-unstick";
  // A handled card names the agent who holds the ticket. No name is not "an agent".
  const handler = handledBy?.trim() || null;
  return (
    <article
      data-testid="alert-card"
      data-variant={variant}
      className={cn(
        "flex flex-col gap-[7px] rounded-[10px] border px-[11px] py-2.5",
        person
          ? "border-st-needs_you/45 bg-st-needs_you/5"
          : "border-st-unstick/40 bg-st-unstick/5",
        className,
      )}
    >
      <header className="flex flex-wrap items-baseline gap-x-2 gap-y-[3px]">
        <span className="font-mono text-small leading-normal">
          <span data-testid="alert-card-project" className={tone} title={projectTag ?? undefined}>
            {projectLabel}
          </span>
          {stage && (
            <>
              {" · "}
              <span data-testid="alert-card-stage" className={tone}>
                {STAGE_LABEL[stage]}
              </span>
            </>
          )}
        </span>
        <span data-testid="alert-card-asker" className="font-mono text-[10.5px] text-muted">
          raised by {askedBy?.trim() || "not reported"}
        </span>
      </header>
      <p
        data-testid="alert-card-question"
        className="line-clamp-2 text-body leading-[1.45] text-fg"
      >
        {question}
      </p>
      {reason && (
        <p data-testid="alert-card-reason" className="font-mono text-[10.5px] text-muted">
          {reason}
        </p>
      )}
      {recommendation && (
        <div
          data-testid="alert-recommendation"
          className="rounded-md border border-line-2 bg-surface-1 px-2 py-1 text-[12px] leading-[1.45] text-fg-2"
        >
          <span className="text-muted">Recommended: </span>
          {recommendation}
        </div>
      )}
      {!person && handler && (
        <div
          data-testid="alert-handled"
          className="flex items-center gap-1.5 text-[12px] leading-[1.45] text-st-unstick"
        >
          <AgentFace variant="unstick" vendor="undeclared" model="undeclared" size={15} working />
          <span>
            <span className="font-medium">{handler}</span> is working this.
            Nothing for you to do yet.
          </span>
        </div>
      )}
      {(person && triageHref) || onShowRoom ? (
        <div className="flex flex-wrap items-center gap-1.5">
          {person && triageHref && (
            <Link
              to={triageHref}
              onClick={onTriageClick}
              data-testid="alert-answer-in-triage"
              className="rounded-md border border-st-in_progress/50 px-2.5 py-1 text-[12px] text-st-in_progress hover:bg-st-in_progress/10"
            >
              Answer in Triage
            </Link>
          )}
          {onShowRoom && (
            <button
              type="button"
              onClick={onShowRoom}
              data-testid="alert-show-room"
              className="px-1 text-[12px] text-[#b7bfc7] underline underline-offset-[3px] hover:text-fg"
            >
              Show room
            </button>
          )}
        </div>
      ) : null}
    </article>
  );
}
