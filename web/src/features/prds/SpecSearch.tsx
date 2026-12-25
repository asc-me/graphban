import * as React from "react";
import { Link } from "react-router-dom";

import { Input } from "@/components/ui/input";
import type { SpecSearchHit, SpecSearchKind } from "@/lib/api";
import { sectionAnchor } from "@/lib/markdown";
import { useSpecSearch } from "@/lib/queries";

import { errText } from "./SpecReaderView";

/**
 * The Specs page search box (GRPH-3000). It reads `GET /specs/search`, the REST form of
 * `search_docs`: full text, not the id-and-title filter beside it. PRD baselines and draft
 * PRDs are searched by default. The preamble, reference documents and contracts are searched
 * only when their box is ticked, and every hit names its kind, so a reference document or a
 * contract is never read as the spec. A hit opens its reader at the heading it matched.
 */

type Scope = "prds" | "preamble" | "reference" | "contract";

const SCOPES: { id: Scope; label: string; kinds: SpecSearchKind[] }[] = [
  { id: "prds", label: "PRDs", kinds: ["prd", "draft"] },
  { id: "preamble", label: "Preamble", kinds: ["preamble"] },
  { id: "reference", label: "Reference documents", kinds: ["reference"] },
  { id: "contract", label: "Contracts", kinds: ["contract"] },
];

/** The kind of a hit, in words. A PRD hit says whether the text is the baseline or a draft. */
export function hitKindLabel(hit: SpecSearchHit): string {
  if (hit.kind === "prd") return hit.status === "baseline" ? "PRD baseline" : `PRD ${hit.status}`;
  if (hit.kind === "preamble") return "Preamble";
  if (hit.kind === "reference") return "Reference document";
  if (hit.kind === "contract") return "Contract";
  return hit.kind.replace(/_/g, " ");
}

/** The reader route for a hit, at its heading. Null for a kind with no reader route here. */
export function hitHref(hit: SpecSearchHit): string | null {
  const at = hit.heading ? `#${sectionAnchor(hit.heading)}` : "";
  if (hit.kind === "prd") {
    const id = hit.prd_key || hit.prd_id;
    return id ? `/prds/${encodeURIComponent(id)}${at}` : null;
  }
  if (hit.kind === "preamble") return `/prds/preamble${at}`;
  if (hit.kind === "reference" && hit.document_id) return `/prds/documents/${encodeURIComponent(hit.document_id)}${at}`;
  if (hit.kind === "contract" && hit.link_id) return `/prds/contracts/${encodeURIComponent(hit.link_id)}${at}`;
  return null;
}

const SNIPPET = 220;

/** The matching text, cut around the first query word it contains. */
export function snippet(text: string, q: string): string {
  const flat = text.replace(/\s+/g, " ").trim();
  if (flat.length <= SNIPPET) return flat;
  const low = flat.toLowerCase();
  const found = (q.toLowerCase().match(/\w+/g) ?? []).map((w) => low.indexOf(w)).filter((i) => i >= 0);
  const start = Math.max(0, (found.length ? Math.min(...found) : 0) - 60);
  return (start > 0 ? "…" : "") + flat.slice(start, start + SNIPPET) + (start + SNIPPET < flat.length ? "…" : "");
}

function useDebounced<T>(value: T, ms: number): T {
  const [held, setHeld] = React.useState(value);
  React.useEffect(() => {
    const t = setTimeout(() => setHeld(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return held;
}

export function SpecSearch({ projectId }: { projectId: string }) {
  const [text, setText] = React.useState("");
  const [scopes, setScopes] = React.useState<Scope[]>(["prds"]);
  const q = useDebounced(text.trim(), 200);
  const kinds = SCOPES.filter((s) => scopes.includes(s.id)).flatMap((s) => s.kinds);
  const search = useSpecSearch(projectId, q, kinds);
  const typing = text.trim() !== "";

  function toggle(id: Scope) {
    setScopes((cur) => (cur.includes(id) ? cur.filter((s) => s !== id) : [...cur, id]));
  }

  let results: React.ReactNode = null;
  if (typing && kinds.length === 0) {
    results = <p className="text-small text-muted" data-testid="spec-search-no-kind">Tick at least one kind to search.</p>;
  } else if (typing && search.isError) {
    results = <p className="text-small text-st-blocked" data-testid="spec-search-error">Search failed: {errText(search.error)}</p>;
  } else if (typing && (!search.data || q !== text.trim())) {
    results = <p className="text-small text-muted" data-testid="spec-search-loading">Searching…</p>;
  } else if (typing && search.data) {
    const hits = search.data.results;
    results =
      hits.length === 0 ? (
        <p className="text-small text-muted" data-testid="spec-search-empty">
          No spec text matches{search.data.note ? ` (${search.data.note})` : ""}.
        </p>
      ) : (
        <>
          <ul className="space-y-1.5" aria-label="Search hits">
            {hits.map((hit, i) => (
              <li key={`${hit.source_id}-${hit.heading}-${i}`}>
                <Hit hit={hit} q={q} />
              </li>
            ))}
          </ul>
          {search.data.text_matches_cut > 0 && (
            <p className="mt-1.5 text-small text-muted" data-testid="spec-search-cut">
              {search.data.text_matches_cut} more text match{search.data.text_matches_cut === 1 ? " was" : "es were"} left out.
            </p>
          )}
        </>
      );
  }

  return (
    <div data-testid="spec-search">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <Input
          type="search"
          className="min-w-[220px] flex-1"
          aria-label="Search spec text"
          placeholder="Search the text of specs"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        <fieldset className="flex flex-wrap items-center gap-x-3 gap-y-1 text-small text-muted">
          <legend className="sr-only">Kinds to search</legend>
          {SCOPES.map((s) => (
            <label key={s.id} className="inline-flex items-center gap-1.5">
              <input type="checkbox" checked={scopes.includes(s.id)} onChange={() => toggle(s.id)} />
              {s.label}
            </label>
          ))}
        </fieldset>
      </div>
      {results && (
        <section className="mt-2.5" aria-label="Search results" data-testid="spec-search-results">
          {results}
        </section>
      )}
    </div>
  );
}

function Hit({ hit, q }: { hit: SpecSearchHit; q: string }) {
  const href = hitHref(hit);
  const id = hit.kind === "prd" ? hit.prd_key || hit.prd_id : hit.kind === "contract" ? hit.link_id : hit.document_id;
  const body = (
    <>
      <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span className="font-mono text-[10px] uppercase tracking-wide text-faint" data-testid="spec-hit-kind">
          {hitKindLabel(hit)}
        </span>
        {id && <span className="font-mono text-[10px] text-muted-2">{id}</span>}
        {hit.title && <span className="min-w-0 truncate text-[13px] text-fg-2">{hit.title}</span>}
      </span>
      <span className="mt-0.5 block text-[13px] font-medium text-fg" data-testid="spec-hit-heading">
        {hit.heading || "Before the first heading"}
      </span>
      <span className="mt-0.5 block text-small text-muted" data-testid="spec-hit-text">
        {snippet(hit.text, q)}
      </span>
    </>
  );
  const cls = "block w-full rounded-[12px] border border-control bg-surface-2 px-3 py-2 text-left";
  if (!href) {
    return <div className={cls} data-testid="spec-hit">{body}</div>;
  }
  return (
    <Link to={href} className={`${cls} hover:border-control-hover`} data-testid="spec-hit">
      {body}
    </Link>
  );
}
