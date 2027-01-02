import * as React from "react";

import type { LinkPage, LinkPageClause, LinkPageTurn } from "@/lib/api";

import "./link-page.css";

const STATE_WORDS: Record<string, { word: string; cls: string }> = {
  agreed: { word: "Agreed", cls: "text-green-500" },
  open: { word: "Being agreed", cls: "text-amber-500" },
  needs_person: { word: "Needs a person", cls: "text-red-500" },
};

function who(page: LinkPage, side: LinkPageTurn["side"]): string {
  if (side === "person") return "A person";
  return (side === "from" ? page.from_project : page.to_project).name;
}

/** The clauses with a count, each opening to show its turns. A turn that arrives later slides in. */
export function LinkClauses({ page }: { page: LinkPage }) {
  const seen = React.useRef<Set<number> | null>(null);
  const fresh = new Set<number>();
  const all = page.clauses.flatMap((c) => c.turns.map((t) => t.id));
  if (seen.current === null) seen.current = new Set(all);
  else for (const id of all) if (!seen.current.has(id)) fresh.add(id);
  React.useEffect(() => {
    // Once painted, a turn is no longer new on the next render.
    const t = window.setTimeout(() => { for (const id of all) seen.current?.add(id); }, 1500);
    return () => window.clearTimeout(t);
  });

  if (page.clauses.length === 0) return null;
  return (
    <section aria-label="Clauses" data-testid="link-clauses">
      <h2 className="text-[15px] font-medium text-fg">Clauses</h2>
      <p className="mb-2 text-[12px] text-faint" data-testid="link-clauses-count">
        {page.clauses_agreed} of {page.clauses.length} agreed
      </p>
      <ul className="divide-y divide-line-2 rounded-[11px] border border-line-2 bg-surface-2">
        {page.clauses.map((c: LinkPageClause) => {
          const st = STATE_WORDS[c.state] ?? { word: c.state, cls: "text-muted" };
          return (
            <li key={c.id} data-testid={`link-clause-${c.id}`} className="px-3 py-2">
              <details>
                <summary className="flex cursor-pointer flex-wrap items-baseline gap-x-3 gap-y-1">
                  <span className="min-w-0 flex-1 break-words text-[13px] text-fg">{c.text}</span>
                  <span className={`text-[12px] font-medium ${st.cls}`} data-testid={`link-clause-state-${c.id}`}>{st.word}</span>
                </summary>
                <ol className="mt-2 space-y-2 border-l border-line-2 pl-3">
                  {c.turns.length === 0 && <li className="text-[12px] text-faint">No turns yet</li>}
                  {c.turns.map((t) => (
                    <li key={t.id} data-testid={`link-turn-${t.id}`} className={fresh.has(t.id) ? "lp-new" : undefined}>
                      <div className="text-[12px] text-muted">
                        <span className="font-medium text-fg-2">{who(page, t.side)}</span> {t.verb}
                      </div>
                      {t.text && <div className="lp-text break-words text-[13px] text-fg">{t.text}</div>}
                      {t.reason && <div className="lp-text break-words text-[12px] text-faint">{t.reason}</div>}
                    </li>
                  ))}
                </ol>
              </details>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
