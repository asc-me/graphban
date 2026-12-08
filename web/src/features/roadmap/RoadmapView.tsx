import { Check, Link2 } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { PlannerEmpty, PlannerError, RoadmapBoardSkeleton } from "@/components/planner/PlannerStates";
import { PlaceHeader } from "@/components/shell/PlaceHeader";
import { Button, buttonVariants } from "@/components/ui/button";
import { useProjectCtx } from "@/features/ProjectContext";
import { cn } from "@/lib/cn";
import { copyText } from "@/lib/clipboard";
import { useRoadmap, useRoadmapLanes } from "@/lib/queries";

import { normalizeLanes, RoadmapBoard, roadmapIsEmpty } from "./RoadmapBoard";

export function RoadmapView() {
  const { activeId } = useProjectCtx();
  // Lanes are placed on read from PRD state; both reads refetch on focus and every minute,
  // so a changed item status moves its card with nobody editing the roadmap (GRPH-2347).
  const lanesQ = useRoadmapLanes(activeId);
  const phasesQ = useRoadmap(activeId);
  const lanes = normalizeLanes(lanesQ.data);
  const phases = Array.isArray(phasesQ.data) ? phasesQ.data : [];
  const isLoading = lanesQ.isLoading || phasesQ.isLoading;
  // The lanes are the board; a failed milestone read only drops the Milestones band.
  const isError = lanesQ.isError;
  const [copied, setCopied] = React.useState(false);
  // A public link to an empty roadmap shares nothing: offer it once there is a card (GRPH-2328).
  const hasCards = !roadmapIsEmpty(lanes, phases);

  async function copyPublic() {
    const url = `${window.location.origin}/embed/roadmap?project=${encodeURIComponent(activeId)}`;
    if (!(await copyText(url))) return;
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <PlaceHeader
        viewName="Roadmap"
        purpose="Each spec sits in Now, Next, Later or Shipped by its state. Hover a card for the rule that placed it."
        action={
          hasCards ? (
            <Button variant="outline" size="sm" onClick={copyPublic}>
              {copied ? <Check size={13} className="text-accent" /> : <Link2 size={13} />}
              {copied ? "Copied public link" : "Copy public link"}
            </Button>
          ) : undefined
        }
      />
      <div className="min-h-0 flex-1 overflow-y-auto p-6">
        {isLoading ? (
          <RoadmapBoardSkeleton columns={4} />
        ) : isError ? (
          <PlannerError title="Roadmap unavailable" onRetry={() => { void lanesQ.refetch(); void phasesQ.refetch(); }} />
        ) : !hasCards ? (
          <PlannerEmpty
            title="Nothing on the roadmap yet"
            description="The roadmap shows where this project's plan stands, built from each spec in Specs as it moves from draft to shipped."
            action={
              <Link to="/prds/new" className={cn(buttonVariants({ size: "sm" }))}>
                Write a PRD
              </Link>
            }
          />
        ) : (
          <RoadmapBoard lanes={lanes} phases={phases} />
        )}
      </div>
    </div>
  );
}
