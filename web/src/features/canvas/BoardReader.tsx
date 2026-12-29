/** GRPH-3255 — a freeform board read as notes, named sections and drawing, and nothing
 *  else in the first version. Notes can be dragged; a section can be opened to fill the
 *  view, and a section can start a user flow, a logic flow or an architecture diagram.
 *  Drag positions live in this reader's state: saving them is GRPH-3256. */

import * as React from "react";

import { moveNote, readBoard, sectionScene } from "@/lib/canvas";
import { SketchDrawing, type CitationVerdict, type CitationView, type SketchScene } from "@/lib/markdown";

import { StartFlowControl, type FlowSource } from "./StartFlowControl";

export function BoardReader({
  scene,
  flowSource,
  citationVerdicts,
  citations,
}: {
  scene: SketchScene;
  flowSource?: FlowSource;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
}) {
  const board = readBoard(scene);
  const [openId, setOpenId] = React.useState<string | null>(null);
  const [moved, setMoved] = React.useState<Record<string, { x: number; y: number }>>({});
  let withMoved = scene;
  for (const [id, pos] of Object.entries(moved)) {
    if (scene.shapes.some((s) => s.id === id)) withMoved = moveNote(withMoved, id, pos.x, pos.y);
  }
  const open = board.sections.find((s) => s.id === openId) ?? null;
  const shown = open ? sectionScene(withMoved, open) : withMoved;

  return (
    <div data-testid="board-reader" className="my-3">
      {board.sections.length > 0 ? (
        <div className="mb-1 flex flex-wrap items-center gap-1 text-[12px]" data-testid="board-sections">
          {open ? (
            <>
              <button
                type="button"
                data-testid="board-back"
                onClick={() => setOpenId(null)}
                className="rounded border border-control px-2 py-0.5"
              >
                Back to board
              </button>
              <span className="text-muted" data-testid="board-open-name">{open.label}</span>
              {flowSource ? (
                <StartFlowControl projectId={flowSource.projectId} docId={flowSource.docId} branch={open.label} />
              ) : null}
            </>
          ) : (
            board.sections.map((section) => (
              <button
                key={section.id}
                type="button"
                data-testid="board-section-open"
                data-section-id={section.id}
                onClick={() => setOpenId(section.id)}
                className="rounded border border-control px-2 py-0.5"
              >
                Open {section.label}
              </button>
            ))
          )}
        </div>
      ) : null}
      <SketchDrawing
        scene={shown}
        citationVerdicts={citationVerdicts}
        citations={citations}
        draggable="notes"
        onCommit={(id, patch) => {
          if (patch.x === undefined || patch.y === undefined) return;
          setMoved((prev) => ({ ...prev, [id]: { x: patch.x as number, y: patch.y as number } }));
        }}
      />
    </div>
  );
}
