/** GRPH-3255 — a freeform board read as notes, named sections and drawing, and nothing
 *  else in the first version. Notes can be dragged; a section can be opened to fill the
 *  view, and a section can start a user flow, a logic flow or an architecture diagram.
 *  A drag writes through `onMove` when the caller owns the document text (GRPH-3256);
 *  without it the position lives in this reader's state alone. */

import * as React from "react";

import { moveNote, readBoard, sectionScene } from "@/lib/canvas";
import { SketchDrawing, type CitationVerdict, type CitationView, type SketchScene } from "@/lib/markdown";

import { StartFlowControl, type FlowSource } from "./StartFlowControl";

export function BoardReader({
  scene,
  flowSource,
  citationVerdicts,
  citations,
  onMove,
}: {
  scene: SketchScene;
  flowSource?: FlowSource;
  citationVerdicts?: Readonly<Record<string, CitationVerdict>>;
  citations?: CitationView[];
  /** Writes a dragged note's position into the document text (GRPH-3256). The text
   *  stays the source: the caller re-renders with the moved scene, and a write it
   *  refuses leaves the note where it was. Absent: the drag is reader-local. */
  onMove?: (id: string, x: number, y: number) => void;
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
          const x = patch.x as number;
          const y = patch.y as number;
          if (onMove) onMove(id, x, y);
          else setMoved((prev) => ({ ...prev, [id]: { x, y } }));
        }}
      />
    </div>
  );
}
