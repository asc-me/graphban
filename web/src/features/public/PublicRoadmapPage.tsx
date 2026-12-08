import { useParams } from "react-router-dom";

import { RoadmapBoard, roadmapIsEmpty, usePublicRoadmap } from "@/features/roadmap/RoadmapBoard";
import { PublicPageShell } from "./PublicPageShell";

export function PublicRoadmapPage() {
  const { token } = useParams<{ token: string }>();
  const roadmap = usePublicRoadmap(token ? `token=${encodeURIComponent(token)}` : null);

  return (
    <PublicPageShell>
      {roadmap !== null && "notFound" in roadmap ? (
        <div className="py-20 text-center">
          <div className="text-[16px] font-semibold text-fg">Not found</div>
          <p className="mt-2 text-[13px] text-muted">
            This roadmap does not exist or is not public.
          </p>
        </div>
      ) : roadmap === null ? (
        <div className="py-20 text-center text-[13px] text-muted">Loading…</div>
      ) : roadmapIsEmpty(roadmap.lanes, roadmap.phases) ? (
        <div className="py-20 text-center">
          <div className="text-[16px] font-semibold text-fg">No roadmap published yet</div>
          <p className="mt-2 text-[13px] text-muted">
            This project has no specs on its roadmap yet.
          </p>
        </div>
      ) : (
        <>
          <div className="mb-6">
            <h1 className="text-title font-bold tracking-tight">Roadmap</h1>
            <p className="mt-1 text-[12px] text-muted">
              Public read-only roadmap. Each spec sits in Now, Next, Later or Shipped by its state.
            </p>
          </div>
          <RoadmapBoard lanes={roadmap.lanes} phases={roadmap.phases} />
        </>
      )}
    </PublicPageShell>
  );
}
