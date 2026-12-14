import * as React from "react";

import { RoadmapBoard, roadmapIsEmpty, usePublicRoadmap } from "./RoadmapBoard";

/** Public, read-only roadmap for the shareable link: /embed/roadmap */
export function EmbedRoadmapPage() {
  const qs = React.useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    // Prefer the unguessable share token; `project` stays as a self-host fallback.
    const token = params.get("token");
    const project = params.get("project");
    return token
      ? `token=${encodeURIComponent(token)}`
      : project
        ? `project_id=${encodeURIComponent(project)}`
        : "";
  }, []);
  const roadmap = usePublicRoadmap(qs);

  return (
    <div className="mx-auto max-w-5xl px-6 py-10">
      <div className="mb-6 flex items-center gap-2.5">
        <div
          className="flex h-7 w-7 items-center justify-center rounded-[7px]"
          style={{ background: "linear-gradient(150deg,#c6f24e,#8fd12e)" }}
        >
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none">
            <path d="M3 2v12M3 4h8M3 8h6M3 12h9" stroke="#0a0c0e" strokeWidth="1.8" strokeLinecap="round" />
          </svg>
        </div>
        <div>
          <div className="text-[15px] font-bold tracking-tight">Graphban Roadmap</div>
          <div className="font-mono text-[10px] tracking-[0.6px] text-faint">PUBLIC · READ ONLY</div>
        </div>
      </div>
      {roadmap === null ? (
        <div className="p-8 text-center text-[13px] text-muted">Loading…</div>
      ) : "notFound" in roadmap ? (
        <div className="p-8 text-center text-[13px] text-muted">This roadmap does not exist or is not public.</div>
      ) : roadmapIsEmpty(roadmap.lanes, roadmap.phases) ? (
        <div className="p-8 text-center text-[13px] text-muted">Nothing on the roadmap yet.</div>
      ) : (
        <RoadmapBoard lanes={roadmap.lanes} phases={roadmap.phases} />
      )}
    </div>
  );
}
