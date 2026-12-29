/** GRPH-3255 — a mind map read as branches that fold. Selecting a branch dims the
 *  others; the selected branch can start a user flow, a logic flow or an architecture
 *  diagram. Reading only: the text stays the source, edited as text or in chat. */

import * as React from "react";

import { dimmedBySelection, hiddenByFolds, type MindMap } from "@/lib/canvas";

import { StartFlowControl, type FlowSource } from "./StartFlowControl";

export function MindMapReader({
  map,
  flowSource,
  header,
}: {
  map: MindMap;
  flowSource?: FlowSource;
  header?: React.ReactNode;
}) {
  const [folded, setFolded] = React.useState<ReadonlySet<string>>(new Set());
  const [selected, setSelected] = React.useState<string | null>(null);
  const hidden = hiddenByFolds(map, folded);
  const dimmed = dimmedBySelection(map, selected);

  function toggleFold(id: string) {
    setFolded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  const renderNode = (id: string): React.ReactNode => {
    if (hidden.has(id)) return null;
    const node = map.byId[id];
    const isFolded = folded.has(id);
    const isSelected = selected === id;
    const isDimmed = dimmed.has(id);
    return (
      <li
        key={id}
        data-testid="mindmap-node"
        data-node-id={id}
        data-dimmed={isDimmed || undefined}
        className={isDimmed ? "opacity-40" : undefined}
      >
        <span className="inline-flex flex-wrap items-center gap-1">
          {node.children.length > 0 ? (
            <button
              type="button"
              data-testid="mindmap-fold"
              aria-label={`${isFolded ? "Unfold" : "Fold"} ${node.label}`}
              aria-expanded={!isFolded}
              onClick={() => toggleFold(id)}
              className="w-4 text-muted hover:text-fg"
            >
              {isFolded ? "▸" : "▾"}
            </button>
          ) : (
            <span className="inline-block w-4" aria-hidden />
          )}
          <button
            type="button"
            data-testid="mindmap-branch"
            aria-pressed={isSelected}
            onClick={() => setSelected(isSelected ? null : id)}
            className={`rounded px-1 text-left hover:bg-surface-4 ${isSelected ? "bg-surface-4 font-semibold text-fg" : ""}`}
          >
            {node.marks.map((mark, i) => {
              let styled: React.ReactNode = mark.text;
              if (mark.italic) styled = <em>{styled}</em>;
              if (mark.bold) styled = <strong>{styled}</strong>;
              return <React.Fragment key={i}>{styled}</React.Fragment>;
            })}
          </button>
          {isSelected && flowSource ? (
            <StartFlowControl projectId={flowSource.projectId} docId={flowSource.docId} branch={node.label} />
          ) : null}
        </span>
        {node.children.length > 0 ? (
          <ul className="ml-5 list-none space-y-1 border-l border-line-2 pl-3">
            {node.children.map(renderNode)}
          </ul>
        ) : null}
      </li>
    );
  };

  return (
    <div data-testid="mindmap-reader" className="my-3 rounded-lg border border-line-2 bg-surface-2 p-3">
      {header}
      {map.nodes.length === 0 ? (
        <p data-testid="mindmap-empty" className="text-[13px] text-muted">The mind map has no branches.</p>
      ) : (
        <ul className="list-none space-y-1 text-[13px] text-fg-2">{map.roots.map(renderNode)}</ul>
      )}
    </div>
  );
}
