import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import * as React from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import type { FlowSource } from "@/features/canvas/StartFlowControl";
import { AssistantPanel } from "@/features/assistant/AssistantPanel";
import { useProjectCtx } from "@/features/ProjectContext";
import {
  api,
  type SpecAlignment,
  type SpecBodyState,
  type SpecContract,
  type SpecDesignSet,
  type SpecReferenceDocument,
  type SpecLibrary,
  type SpecPrdFacts,
  type SpecScreen,
} from "@/lib/api";
import type { CitedBy, CitedByState } from "@/lib/types";
import { cn } from "@/lib/cn";
import { Markdown, serialiseSketch, type BoardMoves, type SketchScene } from "@/lib/markdown";
import {
  keys,
  useItems,
  useLinkContract,
  usePutLinkContract,
  useSpecDesignEvidence,
  useSpecDesignSet,
  useSpecDocument,
  useMyMemberships,
  useSpecLibrary,
  useSpecPreamble,
} from "@/lib/queries";

import { SpecEvidence } from "./SpecEvidence";
import { SpecSecurityReview } from "./SpecSecurityReview";
import { DiagramTextSlot, diagramBlocks, replaceDiagramText } from "./DiagramTextEditor";
import { DIAGRAM_TYPES, HOW_IT_WORKS, drawingFamily, listedType, typeRefusal, withTag } from "./diagramTypes";

const typeLabel = (v: string) => DIAGRAM_TYPES.find((t) => t.value === v)?.label ?? v;

/** Body with every diagram fence except `keep`. Offsets stay valid because later fences go first. */
export function bodyShowingDiagram(body: string, keep: number): string {
  const blocks = diagramBlocks(body);
  if (blocks.length <= 1) return body;
  let out = body;
  for (let i = blocks.length - 1; i >= 0; i--) {
    if (i === keep) continue;
    const b = blocks[i];
    const open = out.lastIndexOf("```", Math.max(0, b.innerStart - 1));
    if (open < 0) continue;
    const closer = out.indexOf("```", b.innerEnd);
    if (closer < 0) continue;
    const nl = out.indexOf("\n", closer);
    const end = nl === -1 ? out.length : nl + 1;
    out = out.slice(0, open) + out.slice(end);
  }
  return out;
}

/** Diagrams that cannot be a spec: idea-only type, or a tag the drawing does not fit. */
export function ideaOnlyDiagrams(body: string): { n: number; type: string; reason: string }[] {
  return diagramBlocks(body).map((b, i) => {
    const type = listedType(b.text, b.lang);
    const family = drawingFamily(b.text, b.lang);
    const misfit = typeRefusal(type, family);
    const ideaOnly = !HOW_IT_WORKS.some((t) => t.value === type);
    const reason = misfit || (ideaOnly ? `${typeLabel(type)} can only be an idea` : "");
    return { n: i + 1, type, reason };
  }).filter((x) => x.reason);
}

export function mentionsIdea(body: string, idea: { id: string; slug: string }): boolean {
  if (body.includes(idea.id)) return true;
  const token = `@doc:${idea.slug}`;
  let at = 0;
  while ((at = body.indexOf(token, at)) !== -1) {
    const next = body[at + token.length] ?? "";
    if (!/[A-Za-z0-9_-]/.test(next)) return true;
    at += token.length;
  }
  return false;
}

/**
 * The Spec reader (GRPH-1319 / GRPH-P66). One reader, five documents: a PRD (the editor in
 * `PrdEditorView`, which keeps its grill / coverage / acceptance / assistant views), the
 * project preamble, the set constraints of one design set, a reference document and the
 * contract on a project link (GRPH-2998). The preamble has an editor (and, on a project with
 * none, a person who may write starts the first one there, GRPH-3157); the constraints get
 * preview and history only. A reference
 * document is read-only here. A contract has one write control (GRPH-3014): the owning
 * project edits it, and the linking project proposes a change, which files a fix on the owner.
 *
 * Color: the approved green (`st-done`) is used for the status `approved` and the word
 * `baseline` on a hash, nowhere else. Every other state word is readable as a word.
 */

export type SpecKind = "PRD" | "Preamble" | "Set constraints" | "Reference" | "Contract" | "Idea" | "Spec";

/**
 * A canvas citation may name the page to return to. Only a page of this site is
 * used: the address is read the way the browser would read it, so `/\other.site`
 * and `//other.site`, which a browser opens as another site, give no way back.
 */
export function diagramBackPath(from: string | null): string | null {
  if (!from || !from.startsWith("/")) return null;
  let url: URL;
  try {
    url = new URL(from, window.location.origin);
  } catch {
    return null;
  }
  if (url.origin !== window.location.origin) return null;
  return `${url.pathname}${url.search}${url.hash}`;
}

/** The reader header: names the document kind; Back returns to Specs. */
export function ReaderHeader({ kind, children }: { kind: SpecKind; children?: React.ReactNode }) {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const back = diagramBackPath(search.get("from"));
  return (
    <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-3 max-md:flex-wrap" data-testid="spec-reader-header">
      <button onClick={() => navigate("/prds")} className="inline-flex items-center gap-1 text-small text-faint hover:text-fg">
        <ArrowLeft size={16} />
        Specs
      </button>
      {back ? (
        <Link to={back} data-testid="spec-way-back" className="text-small text-faint hover:text-fg">
          Back to diagram
        </Link>
      ) : null}
      <span className="rounded border border-control px-1.5 py-px font-mono text-meta uppercase tracking-wide text-muted" data-testid="spec-reader-kind">
        {kind}
      </span>
      {children}
    </div>
  );
}

export function shortHash(h: string): string {
  const bare = h.replace(/^sha256:/, "");
  return bare.slice(0, 12);
}

/** A hash, labeled. `baseline` is the only label drawn in the approved color. */
export function HashChip({ label, hash }: { label: "baseline" | "live" | "hash"; hash: string }) {
  return (
    <span className="inline-flex items-center gap-1 font-mono text-[10.5px]" title={hash} data-testid={`hash-${label}`}>
      <span className={label === "baseline" ? "text-st-done" : "text-faint"}>{label}</span>
      <span className="text-muted-2">{shortHash(hash)}</span>
    </span>
  );
}

/** The detail an ApiError carries, without the JSON wrapper. */
export function errText(e: unknown): string {
  const msg = String((e as Error)?.message ?? e);
  try {
    const parsed = JSON.parse(msg);
    if (typeof parsed?.detail === "string") return parsed.detail;
  } catch {
    // not JSON — the raw text is the message
  }
  return msg;
}

function isNotFound(e: unknown): boolean {
  return (e as { status?: number } | null)?.status === 404;
}

/** Open the reader at the heading the address names (GRPH-3000): `#<sectionAnchor(heading)>`,
 *  the id `Markdown` gives a heading. A search hit and a `@prd:` citation both link that way.
 *  `ready` is false until the body is drawn; the scroll happens once per address. */
export function useOpenAtHeading(ready: boolean) {
  const { hash } = useLocation();
  const done = React.useRef("");
  React.useEffect(() => {
    if (!ready || hash.length < 2 || done.current === hash) return;
    let id = hash.slice(1);
    try {
      id = decodeURIComponent(id);
    } catch {
      // not an encoded id — use it as written
    }
    const el = document.getElementById(id);
    if (!el) return;
    done.current = hash;
    el.scrollIntoView?.({ block: "start" });
  }, [ready, hash]);
}

/** A body that is not `stored` is said, never drawn as a blank document. */
export function BodyView({ state, body, absent, flowSource, boardMoves }: { state: SpecBodyState; body: string | null; absent: string; flowSource?: FlowSource; boardMoves?: BoardMoves }) {
  if (state === "pending") {
    return <p className="text-body text-muted" data-testid="body-pending">The body is pending: the row exists and its text has not landed yet. This is not an empty spec.</p>;
  }
  if (state === "unreadable") {
    return <p className="text-body text-st-blocked" data-testid="body-unreadable">The stored body could not be read back to this row's hash. That is a read failure, not an empty spec.</p>;
  }
  if (state === "absent" || body === null) {
    return <p className="text-body text-muted" data-testid="body-absent">{absent}</p>;
  }
  if (body.trim() === "") {
    return <p className="text-body text-muted" data-testid="body-empty">The stored body is empty, and its hash matches.</p>;
  }
  return <Markdown source={body} flowSource={flowSource} boardMoves={boardMoves} />;
}

function NotFound({ kind, what }: { kind: SpecKind; what: string }) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <ReaderHeader kind={kind} />
      <div className="flex flex-1 items-center justify-center text-[13px] text-muted" data-testid="spec-not-found">
        {what} was not found.
      </div>
    </div>
  );
}

type DocTab = "preview" | "history" | "evidence";

function DocTabs({ tab, onTab, evidence }: { tab: DocTab; onTab: (t: DocTab) => void; evidence?: { projectId: string; slug: string } }) {
  // The Evidence tab shows the number of things to do (GRPH-3464); a failed read shows no number.
  const ev = useSpecDesignEvidence(evidence?.projectId ?? "", evidence?.slug ?? "", !!evidence);
  const todo = ev.data?.todo_count;
  return (
    <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5" data-testid="spec-doc-tabs">
      {((evidence ? ["preview", "history", "evidence"] : ["preview", "history"]) as DocTab[]).map((t) => (
        <button
          key={t}
          data-tab={t}
          onClick={() => onTab(t)}
          className={cn("rounded-md px-2 py-1 text-[11.5px] capitalize", tab === t ? "bg-surface-4 text-fg" : "text-muted hover:text-fg-2")}
        >
          {t}{t === "evidence" && todo ? ` · ${todo}` : ""}
        </button>
      ))}
    </div>
  );
}

// ---------------------------------------------------------------- preamble

export function PreambleReaderView() {
  const { activeId } = useProjectCtx();
  const qc = useQueryClient();
  // `isPending`, not `isLoading`: the read is disabled until the project resolves, and a
  // disabled read is not an answer that the project has no preamble.
  const { data: pre, error, isPending } = useSpecPreamble(activeId);
  const [tab, setTab] = React.useState<DocTab>("preview");
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState("");
  const [cites, setCites] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");
  useOpenAtHeading(!!pre && tab === "preview" && !editing);

  if (isPending) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  if (error && !isNotFound(error)) {
    return <NotFound kind="Preamble" what={`The preamble could not be read (${errText(error)}); it`} />;
  }
  // Only a 404 reaches here without a preamble: the project has none yet (GRPH-3157).
  if (!pre) return <FirstPreamble />;

  function startEdit() {
    if (!pre) return;
    // An unreadable body starts from the sections the ledger holds, said as such below.
    setDraft(pre.body ?? pre.sections.map((s) => (s.heading ? `## ${s.heading}\n${s.text}` : s.text)).join("\n\n"));
    setCites(pre.cites_prd_id ?? "");
    setErr("");
    setEditing(true);
  }

  async function save() {
    setBusy(true);
    setErr("");
    try {
      const out = await api.putPreamble(activeId, draft, cites.trim());
      qc.setQueryData(keys.specPreamble(activeId), out);
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
      setEditing(false);
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="preamble-reader">
      <ReaderHeader kind="Preamble">
        <span className="min-w-0 flex-1 truncate text-[15px] font-semibold">{pre.title || "Preamble"}</span>
        <span className="rounded-md bg-surface-4 px-2 py-1 font-mono text-[10px] text-muted-2" data-testid="preamble-version">
          v{pre.version}
        </span>
        <HashChip label="hash" hash={pre.content_hash} />
        {editing ? (
          <>
            <Button variant="outline" size="sm" onClick={() => setEditing(false)} disabled={busy}>Cancel</Button>
            <Button size="sm" onClick={save} disabled={busy}>{busy ? "Saving…" : "Save"}</Button>
          </>
        ) : (
          <Button variant="outline" size="sm" onClick={startEdit}>Edit</Button>
        )}
      </ReaderHeader>
      <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-2 text-small text-muted">
        {pre.cites_prd_id ? (
          <span>Cites {pre.cites_prd_id}{pre.prd_hash && <> at <HashChip label="baseline" hash={pre.prd_hash} /></>}</span>
        ) : (
          <span data-testid="preamble-cites-none">Cites no PRD</span>
        )}
        <div className="ml-auto"><DocTabs tab={tab} onTab={setTab} /></div>
      </div>
      {err && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{err}</p>}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {pre.stale_sets.length > 0 && (
          <div className="mb-4 rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="preamble-stale-sets">
            <div className="mb-1 text-small text-fg-2">
              Design sets that pinned an older preamble version are stale until they are compiled again:
            </div>
            {pre.stale_sets.map((s) => (
              <div key={s.id} className="font-mono text-small text-muted">
                {s.id} · {s.prd_id} · pinned v{s.preamble_version} · {s.status === "stale" ? `stale (${s.stale_reason})` : s.status}
              </div>
            ))}
          </div>
        )}
        {editing ? (
          <div className="space-y-2">
            <label className="flex items-center gap-2 text-small text-muted">
              Cites PRD
              <input value={cites} onChange={(e) => setCites(e.target.value)} className="rounded border border-control bg-surface-2 px-2 py-0.5 font-mono text-small text-fg-2 outline-none" />
            </label>
            {pre.body_state !== "stored" && (
              <p className="text-small text-muted">Starting from the sections the ledger holds; the stored text did not read back to its hash.</p>
            )}
            <DiagramTextSlot body={draft} onBody={setDraft} inset>
              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                spellCheck={false}
                data-testid="preamble-editor"
                className="h-[60vh] w-full resize-none rounded-lg border border-control bg-surface/40 p-3 font-mono text-body text-fg-2 outline-none"
              />
            </DiagramTextSlot>
          </div>
        ) : tab === "preview" ? (
          <BodyView state={pre.body_state} body={pre.body} absent="No preamble text has been written." />
        ) : (
          <div className="space-y-1.5" data-testid="preamble-history">
            {[...pre.history].reverse().map((h) => (
              <div key={h.version} className="flex items-center gap-2 rounded-[10px] border border-control bg-surface-2 p-2.5">
                <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">v{h.version}</span>
                <HashChip label="hash" hash={h.content_hash} />
                <span className="font-mono text-[10px] text-faint">{h.created_by}</span>
                {h.governing && <span className="ml-auto font-mono text-[9px] uppercase text-fg-2">current</span>}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

/** What the preamble is for, said where a person is about to write the first one. */
export const PREAMBLE_PURPOSE =
  "The preamble says what this app is for and what it is not for. Design prompts and agents read it.";

/** Whether the signed-in person may write `projectId`: true, false, or null while unknown.
 *  Mirrors `authz.can_write` (a membership with access `write`). */
export function useCanWriteProject(projectId: string): boolean | null {
  const { data, isError } = useMyMemberships();
  if (isError) return false;
  if (!data) return null;
  return data.some((m) => m.project_id === projectId && m.access === "write");
}

/** A project with no preamble (GRPH-3157). A person who may write gets an empty editor that
 *  saves version 1; the cited PRD may stay empty. Anyone else is told there is none. */
function FirstPreamble() {
  const { activeId } = useProjectCtx();
  const qc = useQueryClient();
  const canWrite = useCanWriteProject(activeId);
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState("");
  const [cites, setCites] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [err, setErr] = React.useState("");

  if (canWrite === null) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  if (!canWrite) {
    return (
      <div className="flex h-full min-h-0 flex-col">
        <ReaderHeader kind="Preamble" />
        <div className="flex flex-1 items-center justify-center text-[13px] text-muted" data-testid="spec-not-found">
          No preamble in this project.
        </div>
      </div>
    );
  }

  async function save() {
    setBusy(true);
    setErr("");
    try {
      const out = await api.putPreamble(activeId, draft, cites.trim());
      qc.setQueryData(keys.specPreamble(activeId), out);
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="preamble-first">
      <ReaderHeader kind="Preamble">
        <span className="min-w-0 flex-1 truncate text-[15px] font-semibold">No preamble yet</span>
        {editing ? (
          <>
            <Button variant="outline" size="sm" onClick={() => setEditing(false)} disabled={busy}>Cancel</Button>
            <Button size="sm" onClick={save} disabled={busy || !draft.trim()}>{busy ? "Saving…" : "Save"}</Button>
          </>
        ) : (
          <Button size="sm" onClick={() => setEditing(true)} data-testid="preamble-write">Write the preamble</Button>
        )}
      </ReaderHeader>
      <p className="flex-none border-b border-line px-5 py-2 text-small text-muted" data-testid="preamble-purpose">{PREAMBLE_PURPOSE}</p>
      {err && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{err}</p>}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {editing ? (
          <div className="space-y-2">
            <label className="flex items-center gap-2 text-small text-muted">
              Cites PRD (optional)
              <input value={cites} onChange={(e) => setCites(e.target.value)} data-testid="preamble-cites" className="rounded border border-control bg-surface-2 px-2 py-0.5 font-mono text-small text-fg-2 outline-none" />
            </label>
            <DiagramTextSlot body={draft} onBody={setDraft} inset>
              <textarea
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                spellCheck={false}
                data-testid="preamble-editor"
                className="h-[60vh] w-full resize-none rounded-lg border border-control bg-surface/40 p-3 font-mono text-body text-fg-2 outline-none"
              />
            </DiagramTextSlot>
          </div>
        ) : (
          <p className="text-body text-muted" data-testid="no-preamble">No preamble in this project. Saving one makes it version 1.</p>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- reference document

const hasText = (sections: SpecReferenceDocument["sections"]) => sections.some((s) => s.heading || s.text.trim());

/** A reference body. `stored` is the text as written. A row whose sections do not rebuild its
 *  hash still holds those sections, so they are drawn under a line that says what they are;
 *  a pending body, or a row with nothing in it, is said and never drawn as a blank page. */
export function ReferenceBody({ doc, flowSource, boardMoves }: { doc: SpecReferenceDocument; flowSource?: FlowSource; boardMoves?: BoardMoves }) {
  if (doc.body_state === "unreadable" && hasText(doc.sections)) {
    const rebuilt = doc.sections.map((s) => (s.heading ? `## ${s.heading}\n\n${s.text}` : s.text)).join("\n\n");
    return (
      <div data-testid="body-sections">
        <p className="mb-4 text-small text-muted" data-testid="body-unreadable">
          These are the sections this row holds. They do not rebuild the row's hash, so the spacing or a heading may
          differ from the text as written.
        </p>
        <Markdown source={rebuilt} flowSource={flowSource} boardMoves={boardMoves} />
      </div>
    );
  }
  return <BodyView state={doc.body_state} body={doc.body} absent="No text has been written for this reference document." flowSource={flowSource} boardMoves={boardMoves} />;
}

/** The type menu on one diagram (GRPH-3272): changes that block's `%% type:` tag. A type the
 *  drawing does not fit is shown, cannot be chosen, and says why. Off when the version is locked. */
function TypeMenu({ doc, block, index, total, editable, onChange }: {
  doc: SpecReferenceDocument; block: { text: string; lang: string }; index: number; total: number;
  editable: boolean; onChange: (index: number, t: string) => void;
}) {
  const family = drawingFamily(block.text, block.lang);
  const current = listedType(block.text, block.lang);
  const locked = doc.status === "approved";
  const why = DIAGRAM_TYPES.map((t) => ({ t, reason: typeRefusal(t.value, family) })).filter((x) => x.reason);
  const n = index + 1;
  return (
    <div className="flex flex-wrap items-start gap-3 border-b border-line px-5 py-2 text-small text-muted" data-testid="type-menu">
      <label className="flex items-center gap-2">
        {total > 1 ? `Type of diagram ${n}` : "Type"}
        <select
          aria-label={total > 1 ? `Diagram type ${n}` : "Diagram type"}
          value={current}
          disabled={!editable}
          onChange={(e) => onChange(index, e.target.value)}
          className="rounded border border-control bg-surface-2 px-2 py-1 text-fg"
        >
          {DIAGRAM_TYPES.map((t) => (
            <option key={t.value} value={t.value} disabled={!!typeRefusal(t.value, family) && t.value !== current}>{t.label}</option>
          ))}
        </select>
      </label>
      {locked && <span data-testid="type-menu-locked">Locked. The type cannot change on a locked version.</span>}
      {!locked && !editable && <span>The type changes on the newest idea only.</span>}
      {why.length > 0 && (
        <details className="w-full" data-testid="type-menu-details">
          <summary className="cursor-pointer select-none text-faint hover:text-fg-2">Why some types are unavailable</summary>
          <ul className="mt-1 space-y-0.5" data-testid="type-menu-why">
            {why.map(({ t, reason }) => <li key={t.value}>{reason}</li>)}
          </ul>
        </details>
      )}
    </div>
  );
}

// ---------------------------------------------------------------- reading one spec (GRPH-3273)

export type SpecVersionState = "idea" | "draft" | "approved" | "live" | "superseded";

/** Which of the five states the version shown is in. A live version is the one the library
 *  names live; an approved version that is not live and sits under a live one is superseded. */
export function specVersionState(doc: SpecReferenceDocument, lib: SpecLibrary | undefined): SpecVersionState {
  const named = doc.version_state;
  if (named === "idea" || named === "draft" || named === "approved" || named === "live" || named === "superseded") {
    return named;
  }
  const status = doc.status ?? "idea";
  if (status === "idea" || status === "draft") return status;
  const entry = lib?.specs?.find((s) => s.slug === doc.slug);
  if (entry?.live?.id === doc.id) return "live";
  if (entry?.live && !entry.newer.some((n) => n.id === doc.id)) return "superseded";
  return "approved";
}

/** One tab for each diagram in a document, each naming its type. */
export function DiagramTabs({ body, current, onSelect }: { body: string; current: number; onSelect: (i: number) => void }) {
  const blocks = diagramBlocks(body);
  if (blocks.length === 0) return null;
  return (
    <div role="tablist" aria-label="Diagrams" className="flex flex-none flex-wrap items-center gap-1 border-b border-line px-5 py-1.5" data-testid="diagram-tabs">
      {blocks.map((b, i) => (
        <button
          key={b.index}
          id={`diagram-tab-${i}`}
          role="tab"
          aria-selected={i === current}
          aria-controls="diagram-tabpanel"
          onClick={() => onSelect(i)}
          data-testid="diagram-tab"
          className={cn("rounded-md px-2 py-1 text-[11.5px]", i === current ? "bg-surface-4 text-fg" : "text-muted hover:text-fg-2")}
        >
          Diagram {i + 1} · {typeLabel(listedType(b.text, b.lang))}
        </button>
      ))}
    </div>
  );
}

/** A line diff of two texts: common lines are kept, the rest are `-` (only in a) or `+` (only in b). */
export function lineDiff(a: string, b: string): { op: " " | "-" | "+"; text: string }[] {
  const x = a.split("\n");
  const y = b.split("\n");
  const t: number[][] = Array.from({ length: x.length + 1 }, () => new Array(y.length + 1).fill(0));
  for (let i = x.length - 1; i >= 0; i--) {
    for (let j = y.length - 1; j >= 0; j--) {
      t[i][j] = x[i] === y[j] ? t[i + 1][j + 1] + 1 : Math.max(t[i + 1][j], t[i][j + 1]);
    }
  }
  const out: { op: " " | "-" | "+"; text: string }[] = [];
  let i = 0;
  let j = 0;
  while (i < x.length && j < y.length) {
    if (x[i] === y[j]) { out.push({ op: " ", text: x[i] }); i++; j++; }
    else if (t[i + 1][j] >= t[i][j + 1]) { out.push({ op: "-", text: x[i++] }); }
    else { out.push({ op: "+", text: y[j++] }); }
  }
  while (i < x.length) out.push({ op: "-", text: x[i++] });
  while (j < y.length) out.push({ op: "+", text: y[j++] });
  return out;
}

const fence = (b: { text: string; lang: string }) => `\`\`\`${b.lang}\n${b.text}\n\`\`\``;

/** Compare any two versions of a spec: the text diff, and both drawings where a diagram changed. */
export function VersionCompare({ projectId, history, shownId }: {
  projectId: string; history: SpecReferenceDocument["history"]; shownId: string;
}) {
  const ordered = [...history].reverse();
  const label = (h: SpecReferenceDocument["history"][number]) => h.spec_version || `v${h.version}`;
  const shownAt = history.findIndex((h) => h.id === shownId);
  const other = shownAt > 0 ? history[shownAt - 1] : history[shownAt + 1];
  const [fromId, setFromId] = React.useState(other?.id ?? "");
  const [toId, setToId] = React.useState(history.find((h) => h.id === shownId)?.id ?? history[0]?.id ?? "");
  const [result, setResult] = React.useState<{ a: SpecReferenceDocument; b: SpecReferenceDocument } | null>(null);
  const [err, setErr] = React.useState("");
  const [busy, setBusy] = React.useState(false);

  async function compare() {
    setBusy(true);
    setErr("");
    try {
      const [a, b] = await Promise.all([api.specDocument(projectId, fromId), api.specDocument(projectId, toId)]);
      setResult({ a, b });
    } catch (e) {
      setResult(null);
      setErr(errText(e));
    } finally {
      setBusy(false);
    }
  }

  const unread = result && (result.a.body === null || result.b.body === null);
  const diff = result && !unread ? lineDiff(result.a.body ?? "", result.b.body ?? "") : [];
  const ba = result?.a.body ? diagramBlocks(result.a.body) : [];
  const bb = result?.b.body ? diagramBlocks(result.b.body) : [];
  const changed = result && !unread
    ? Array.from({ length: Math.max(ba.length, bb.length) }, (_, i) => i).filter((i) => ba[i]?.text !== bb[i]?.text)
    : [];

  return (
    <div className="mb-4 space-y-3 rounded-[10px] border border-line-2 bg-surface-2 p-3" data-testid="version-compare">
      <div className="flex flex-wrap items-center gap-2 text-small text-muted">
        <label className="flex items-center gap-1">Compare
          <select aria-label="Compare from" value={fromId} onChange={(e) => setFromId(e.target.value)} className="rounded border border-control bg-surface px-2 py-1 text-fg">
            {ordered.map((h) => <option key={h.id} value={h.id}>{label(h)}</option>)}
          </select>
        </label>
        <label className="flex items-center gap-1">with
          <select aria-label="Compare to" value={toId} onChange={(e) => setToId(e.target.value)} className="rounded border border-control bg-surface px-2 py-1 text-fg">
            {ordered.map((h) => <option key={h.id} value={h.id}>{label(h)}</option>)}
          </select>
        </label>
        <Button size="sm" variant="outline" onClick={compare} disabled={busy || !fromId || !toId || fromId === toId} data-testid="compare-run">
          {busy ? "Comparing…" : "Compare"}
        </Button>
      </div>
      {err && <p className="text-small text-st-blocked" role="alert">{err}</p>}
      {unread && <p className="text-small text-st-blocked" data-testid="compare-unreadable">One of these versions has no readable text, so it cannot be compared.</p>}
      {result && !unread && (
        <>
          <pre className="max-h-80 overflow-auto rounded border border-line bg-surface/40 p-2 font-mono text-small" data-testid="compare-text-diff">
            {diff.map((d, i) => (
              <div key={i} data-op={d.op} className={d.op === "+" ? "text-st-done" : d.op === "-" ? "text-st-blocked" : "text-muted"}>
                {d.op} {d.text}
              </div>
            ))}
          </pre>
          {changed.length === 0 ? (
            <p className="text-small text-muted" data-testid="compare-no-drawing-change">No drawing changed between these versions.</p>
          ) : changed.map((i) => (
            <div key={i} className="grid grid-cols-2 gap-3" data-testid="compare-drawings">
              <div>
                <div className="mb-1 font-mono text-[10px] uppercase text-faint">Diagram {i + 1} · {result.a.spec_version || `v${result.a.version}`}</div>
                {ba[i] ? <Markdown source={fence(ba[i])} /> : <p className="text-small text-muted">Not in this version.</p>}
              </div>
              <div>
                <div className="mb-1 font-mono text-[10px] uppercase text-faint">Diagram {i + 1} · {result.b.spec_version || `v${result.b.version}`}</div>
                {bb[i] ? <Markdown source={fence(bb[i])} /> : <p className="text-small text-muted">Not in this version.</p>}
              </div>
            </div>
          ))}
        </>
      )}
    </div>
  );
}

/** What an idea can do. One made only of types that can become a spec offers "Link to a PRD"
 *  and "Accept as built". An idea with an idea-only diagram offers neither, and names it. */
export function IdeaActions({ doc, projectId, canAct }: { doc: SpecReferenceDocument; projectId: string; canAct: boolean }) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [accepting, setAccepting] = React.useState(false);
  const [commit, setCommit] = React.useState("");
  const [err, setErr] = React.useState("");
  const blocks = doc.body ? diagramBlocks(doc.body) : [];
  const onlyIdea = doc.body ? ideaOnlyDiagrams(doc.body) : [];
  const lib = useSpecLibrary(projectId);
  const [linking, setLinking] = React.useState(false);
  const [prdId, setPrdId] = React.useState("");
  const draftPrds = (lib.data?.prds ?? []).filter((p) => p.status === "draft" || p.status === "review");
  if (onlyIdea.length > 0) {
    return (
      <p className="border-b border-line px-5 py-2 text-small text-muted" data-testid="idea-only-note">
        This idea cannot be linked to a PRD or accepted as built: {onlyIdea.map((x) => `diagram ${x.n} is ${typeLabel(x.type)} (${x.reason})`).join(", ")}.
        Draw it again as a typed diagram (user flow, auth flow, logic flow, architecture or data model) to make it a spec.
      </p>
    );
  }
  if (blocks.length === 0 || !canAct) return null;

  async function accept() {
    setErr("");
    try {
      const out = await api.acceptSpec(projectId, doc.slug ?? "", commit.trim());
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
      qc.invalidateQueries({ queryKey: keys.specDocument(projectId, doc.id) });
      setAccepting(false);
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      setErr(errText(e));
    }
  }

  async function link() {
    setErr("");
    try {
      const out = await api.linkSpec(projectId, doc.slug ?? "", prdId);
      qc.invalidateQueries({ queryKey: keys.specLibrary(projectId) });
      qc.invalidateQueries({ queryKey: keys.specDocument(projectId, doc.id) });
      qc.invalidateQueries({ queryKey: keys.specPrd(projectId, prdId) });
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      setErr(errText(e));
    }
  }

  return (
    <div className="flex flex-none flex-wrap items-center gap-2 border-b border-line px-5 py-2 text-small text-muted" data-testid="idea-actions">
      {linking ? (
        <>
          <select aria-label="PRD to link" value={prdId} onChange={(e) => setPrdId(e.target.value)}
            className="rounded border border-control bg-surface-2 px-2 py-0.5 text-small text-fg-2">
            <option value="">Choose a PRD</option>
            {draftPrds.map((p) => <option key={p.id} value={p.id}>{p.title || p.id}</option>)}
          </select>
          <Button size="sm" onClick={link} disabled={!prdId} data-testid="idea-link-confirm">Link</Button>
          <Button size="sm" variant="ghost" onClick={() => setLinking(false)}>Cancel</Button>
        </>
      ) : (
        <Button size="sm" variant="outline" onClick={() => setLinking(true)} data-testid="idea-link-prd">Link to a PRD</Button>
      )}
      {accepting ? (
        <>
          <input aria-label="Commit the idea was written against" value={commit} onChange={(e) => setCommit(e.target.value)}
            placeholder="commit" className="rounded border border-control bg-surface-2 px-2 py-0.5 font-mono text-small text-fg-2 outline-none" />
          <Button size="sm" onClick={accept} disabled={!commit.trim()} data-testid="idea-accept-confirm">Accept</Button>
          <Button size="sm" variant="ghost" onClick={() => setAccepting(false)}>Cancel</Button>
        </>
      ) : (
        <Button size="sm" variant="outline" onClick={() => setAccepting(true)} data-testid="idea-accept">Accept as built</Button>
      )}
      {err && <span role="alert" className="text-st-blocked">{err}</span>}
    </div>
  );
}

const STACK_WORD: Record<string, string> = {
  stale: "The Stack map could not be refreshed when this PRD was approved, so the last snapshot was used.",
  none: "No Stack map snapshot existed when this PRD was approved, so no version is recorded.",
};

/** A linked draft that holds an idea-only diagram: the PRD cannot be approved yet. */
function DraftRow({ projectId, id, slug }: { projectId: string; id: string; slug: string }) {
  const { data: doc } = useSpecDocument(projectId, id);
  const bad = doc?.body ? ideaOnlyDiagrams(doc.body) : [];
  return (
    <>
      <Link to={`/prds/documents/${encodeURIComponent(id)}`} className="text-accent hover:underline">Open draft</Link>
      {bad.length > 0 && (
        <span className="text-st-blocked" role="alert" data-testid="spec-draft-blocked">
          This PRD cannot be approved yet: {slug} holds {bad.map((x) => `diagram ${x.n} (${typeLabel(x.type)}: ${x.reason})`).join(", ")}.
        </span>
      )}
    </>
  );
}

/** The specs a PRD changes, the specs it relies on and the ideas its text mentions, each under
 *  its own heading. A draft opens in the existing editors; an approved version opens read-only. */
export function PrdSpecsPanel({ projectId, facts, body }: { projectId: string; facts?: SpecPrdFacts; body?: string | null }) {
  const lib = useSpecLibrary(projectId);
  const specs = facts?.specs ?? [];
  const drafts = facts?.drafts ?? [];
  const libSpecs = lib.data?.specs ?? [];
  const mentioned = (lib.data?.ideas ?? []).filter((i) => !!body && mentionsIdea(body, i));
  const rows = (relation: "changes" | "relies") => specs.filter((s) => s.relation === relation);
  const idOf = (s: (typeof specs)[number]) => {
    if (s.project !== projectId) return null;
    if (s.id) return s.id;
    const e = libSpecs.find((x) => x.slug === s.slug);
    if (!e || !s.version) return null;
    if (e.live?.spec_version === s.version) return e.live.id;
    const n = e.newer.find((x) => x.spec_version === s.version);
    return n?.id ?? null;
  };
  const changeCount = rows("changes").length + drafts.length;
  const section = (title: string, tid: string, relation: "changes" | "relies") => (
    <div data-testid={tid}>
      <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">{title} · {relation === "changes" ? changeCount : rows(relation).length}</div>
      {relation === "changes" && drafts.map((d) => (
        <div key={d.id} className="flex flex-wrap items-center gap-2" data-testid="prd-spec-draft">
          <span className="font-mono text-meta">{d.slug} {d.spec_version}</span>
          <DraftRow projectId={projectId} id={d.id} slug={d.slug} />
        </div>
      ))}
      {rows(relation).length === 0 && (relation !== "changes" || drafts.length === 0) ? <p className="text-muted">None.</p> : (
        <ul className="space-y-1">
          {rows(relation).map((s) => {
            const at = idOf(s);
            const approved = s.version_state === "approved" || s.version_state === "live" || s.version_state === "superseded";
            return (
              <li key={`${s.project}:${s.slug}:${s.version ?? ""}`} className="flex flex-wrap items-center gap-2" data-testid="prd-spec-row">
                <span className="font-mono text-meta">{s.slug}{s.version ? ` ${s.version}` : ""}</span>
                {s.project !== projectId && <span className="text-muted">in {s.project}, read-only here</span>}
                {s.stack_state && STACK_WORD[s.stack_state] && (
                  <span className="text-muted" data-testid={`spec-stack-${s.stack_state}`}>{STACK_WORD[s.stack_state]}</span>
                )}
                {at && approved && (
                  <>
                    <Link to={`/prds/documents/${encodeURIComponent(at)}`} className="text-accent hover:underline">Open</Link>
                    <span className="text-muted" data-testid="spec-readonly-note">
                      Read-only: an approved version does not change. Change it with a new PRD that changes this spec, or accept a corrected idea.
                    </span>
                  </>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
  return (
    <div className="flex-none space-y-3 border-b border-line px-5 py-2 text-small" data-testid="prd-specs">
      {section("Specs this PRD changes", "prd-specs-changes", "changes")}
      {section("Specs this PRD relies on", "prd-specs-relies", "relies")}
      <div data-testid="prd-specs-ideas">
        <div className="mb-1 font-mono text-[10px] uppercase tracking-wide text-faint">Ideas this PRD mentions · {mentioned.length}</div>
        {mentioned.length === 0 ? <p className="text-muted">None.</p> : (
          <ul className="space-y-1">
            {mentioned.map((i) => (
              <li key={i.id}>
                <Link to={`/prds/documents/${encodeURIComponent(i.id)}`} className="text-accent hover:underline">{i.title || i.slug}</Link>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

/** One reference document, read-only (GRPH-2998). The History tab lists every version of the
 *  title; opening one shows that version at its own id. A system spec also says its lifecycle
 *  (GRPH-3261): idea, draft or locked, with its `major.minor` number instead of the row
 *  counter. A server that sends no lifecycle is read as an idea, as before. */
export function ReferenceReaderView() {
  const { docId = "" } = useParams();
  const { activeId } = useProjectCtx();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data: doc, error, isLoading } = useSpecDocument(activeId, docId);
  const [tab, setTab] = React.useState<DocTab>("preview");
  // Board moves collected for one save (GRPH-3256): every changed save is a new version,
  // so a drag never writes on its own. Keyed by the fence's diagram index.
  const [moves, setMoves] = React.useState<Record<number, SketchScene>>({});
  const [saving, setSaving] = React.useState(false);
  const [saveErr, setSaveErr] = React.useState("");
  const [diagramSelection, setDiagramSelection] = React.useState<{ index: number } | null>(null);
  const [draftBody, setDraftBody] = React.useState("");
  const [draftPane, setDraftPane] = React.useState<"preview" | "chat">("preview");
  const lib = useSpecLibrary(activeId);
  const canWrite = useCanWriteProject(activeId);
  useOpenAtHeading(!!doc && tab === "preview");
  React.useEffect(() => { setMoves({}); setSaveErr(""); setDiagramSelection(null); setDraftPane("preview"); }, [docId]);
  React.useEffect(() => { if (doc?.body) setDraftBody(doc.body); }, [doc?.id, doc?.body]);
  // Each activation creates a selection, even when the tab is already active.
  // Opening a document defaults to the first tab without requesting a scroll.
  // The tab panel also holds the prose `bodyShowingDiagram` keeps in front of the fence.
  // Scrolling the panel puts that lead-in at the top and leaves the drawing below the fold.
  React.useEffect(() => {
    if (!diagramSelection) return;
    const panel = document.getElementById("diagram-tabpanel");
    const drawing = panel?.querySelector<HTMLElement>(
      "[data-testid='diagram-canvas'], [data-testid='sequence-reader'], [data-testid='mindmap-reader'], [data-testid='mermaid-diagram'], [data-testid='board-reader'], [data-testid='diagram-block'], [data-testid='diagram-editor'], [data-testid='mermaid-pending']",
    );
    drawing?.scrollIntoView?.({ block: "start" });
  }, [diagramSelection]);

  if (isLoading || !activeId) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  const spec = doc?.kind === "system_spec";
  const state = spec ? (doc?.status ?? "idea") : "";
  const locked = state === "approved";
  if (!doc) {
    return <NotFound kind="Reference" what={error && !isNotFound(error) ? `Reference document ${docId} could not be read (${errText(error)}); it` : `Reference document ${docId}`} />;
  }
  const newest = doc.history.find((h) => h.current);
  // Two PRDs can draft one locked spec. `current` is the newest row of the whole spec,
  // so this PRD's own newest draft is the one that may be edited.
  const newestOfThisPrd = doc.prd_id
    ? [...doc.history].reverse().find((h) => h.prd_id === doc.prd_id
      && (h.version_state === "draft" || h.status === "draft"))
    : undefined;
  // The chat on a draft edits THIS draft (GRPH-3389). An approved change saves a new version;
  // open this PRD's newest draft, not `current`, which can be another PRD's row.
  const draftApplied = async () => {
    await qc.invalidateQueries({ queryKey: keys.specDocument(activeId, doc.id) });
    qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
    if (doc.prd_id) qc.invalidateQueries({ queryKey: keys.specPrd(activeId, doc.prd_id) });
    const fresh = await api.specDocument(activeId, doc.id);
    const own = [...fresh.history].reverse().find((h) => h.prd_id === doc.prd_id
      && (h.version_state === "draft" || h.status === "draft"));
    if (own && own.id !== doc.id) navigate(`/prds/documents/${own.id}`);
  };
  const specNumber = spec && doc.spec_version ? doc.spec_version : "";
  // A position can be saved only on the newest idea whose stored text is shown. A locked
  // version, a PRD's draft, an older version, a reference document or a body that is not
  // stored gets no drag at all: a move that is silently lost is the defect (GRPH-3256).
  const canSavePositions = spec && state === "idea" && doc.body_state === "stored"
    && !!doc.body && !!doc.slug && newest?.id === doc.id;
  const canEditDraft = spec && state === "draft" && canWrite === true && doc.body_state === "stored"
    && !!doc.body && !!doc.slug && !!doc.prd_id
    && (newestOfThisPrd ? newestOfThisPrd.id === doc.id : newest?.id === doc.id);
  const blocks = doc.body ? diagramBlocks(doc.body) : [];
  const shownTab = Math.min(diagramSelection?.index ?? 0, Math.max(0, blocks.length - 1));
  const boardMoves: BoardMoves = canSavePositions
    ? (index, scene) => setMoves((prev) => ({ ...prev, [blocks.length > 1 ? shownTab : index]: scene }))
    : "off";

  async function savePositions() {
    if (!doc || !doc.slug || !doc.body) return;
    setSaving(true);
    setSaveErr("");
    try {
      let body = doc.body;
      for (const [index, scene] of Object.entries(moves)) {
        body = replaceDiagramText(body, Number(index), serialiseSketch(scene));
      }
      const out = await api.putIdea(activeId, {
        slug: doc.slug, title: doc.title, body, base: doc.spec_version ?? "",
      });
      qc.invalidateQueries({ queryKey: keys.specDocument(activeId, doc.id) });
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
      setMoves({});
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      // A refused save (a newer version is there) keeps the moves: the person can read
      // the newer version and save again without dragging everything back.
      setSaveErr(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function saveDraft() {
    if (!doc || !doc.slug || !doc.prd_id) return;
    setSaving(true);
    setSaveErr("");
    try {
      const out = await api.putDraft(activeId, {
        slug: doc.slug, title: doc.title, body: draftBody, prd_id: doc.prd_id, base: doc.spec_version ?? "",
      });
      qc.invalidateQueries({ queryKey: keys.specDocument(activeId, doc.id) });
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
      if (doc.prd_id) qc.invalidateQueries({ queryKey: keys.specPrd(activeId, doc.prd_id) });
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      setSaveErr(errText(e));
    } finally {
      setSaving(false);
    }
  }

  async function saveType(index: number, type: string) {
    if (!doc || !doc.slug || !doc.body) return;
    setSaveErr("");
    try {
      // Unsaved board positions go in the same write: opening the new version would
      // otherwise clear `moves` and drop the drag with no word (GRPH-3272 bounce).
      let body = doc.body;
      for (const [i, scene] of Object.entries(moves)) {
        body = replaceDiagramText(body, Number(i), serialiseSketch(scene));
      }
      const block = diagramBlocks(body)[index];
      if (!block) return;
      body = replaceDiagramText(body, index, withTag(block.text, type));
      const out = await api.putIdea(activeId, { slug: doc.slug, title: doc.title, body, base: doc.spec_version ?? "" });
      qc.invalidateQueries({ queryKey: keys.specDocument(activeId, doc.id) });
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
      setMoves({});
      navigate(`/prds/documents/${out.id}`);
    } catch (e) {
      setSaveErr(errText(e));
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="reference-reader">
      <ReaderHeader kind={spec ? (state === "idea" ? "Idea" : "Spec") : "Reference"}>
        <span className="min-w-0 flex-1 truncate text-[15px] font-semibold">{doc.title || (spec ? (state === "idea" ? "Idea" : "Spec") : "Reference document")}</span>
        <span className="rounded-md bg-surface-4 px-2 py-1 font-mono text-[10px] text-muted-2" data-testid="reference-version">
          {specNumber || `v${doc.version}`}
        </span>
        <HashChip label="hash" hash={doc.content_hash} />
        {spec && doc.status && (
          <span className="rounded border border-control px-1.5 py-px font-mono text-meta uppercase tracking-wide text-muted" data-testid="spec-lifecycle">
            {locked ? "locked" : state}
          </span>
        )}
        {spec && doc.status && (
          <span className="font-mono text-meta uppercase tracking-wide text-fg-2" data-testid="spec-version-state">
            {specVersionState(doc, lib.data)}
          </span>
        )}
        {canSavePositions && Object.keys(moves).length > 0 && (
          <Button size="sm" onClick={savePositions} disabled={saving} data-testid="save-positions">
            {saving ? "Saving…" : "Save positions"}
          </Button>
        )}
        {canEditDraft && (
          <Button size="sm" onClick={saveDraft} disabled={saving || draftBody === doc.body} data-testid="save-draft">
            {saving ? "Saving…" : "Save draft"}
          </Button>
        )}
      </ReaderHeader>
      <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-2 text-small text-muted">
        <span data-testid="reference-note">
          {!spec ? "Read-only. A reference document is context for a spec and is never the spec."
            : state === "generated" ? "Generated. The current Stack map; nobody edits it."
            : state === "draft" ? `Draft${doc.prd_id ? ` of ${doc.prd_id}` : ""}. Locks when its PRD is approved.`
            : locked ? "Locked. Approved text that does not change; a later PRD opens a new draft from it."
            : "Idea. Agents never build from an idea."}
        </span>
        {newest && newest.id !== doc.id && (
          <span data-testid="reference-older">This is {specNumber || `v${doc.version}`}. The newest version is {spec && newest.spec_version ? newest.spec_version : `v${newest.version}`}.</span>
        )}
        <div className="ml-auto"><DocTabs tab={tab} onTab={setTab} evidence={spec && doc.slug && specVersionState(doc, lib.data) === "live" ? { projectId: activeId, slug: doc.slug } : undefined} /></div>
      </div>
      {saveErr && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{saveErr}</p>}
      {spec && doc.body_state === "stored" && doc.body && !canEditDraft && (
        <DiagramTabs body={doc.body} current={shownTab} onSelect={(index) => setDiagramSelection({ index })} />
      )}
      {spec && state === "idea" && doc.body_state === "stored" && (
        <IdeaActions doc={doc} projectId={activeId} canAct={canWrite === true && canSavePositions} />
      )}
      {spec && doc.body_state === "stored" && doc.body && !canEditDraft && blocks[shownTab] && (
        <TypeMenu key={blocks[shownTab].index} doc={doc} block={blocks[shownTab]} index={shownTab} total={blocks.length}
          editable={canSavePositions} onChange={saveType} />
      )}
      <div data-testid="spec-reader-body" className={cn("min-h-0 flex-1 overflow-y-auto p-5", tab === "preview" && canEditDraft && "flex flex-col")}>
        {tab === "preview" ? (
          canEditDraft ? (
            <div className="flex min-h-0 flex-1 flex-col" data-testid="draft-editors">
              <DiagramTextSlot body={draftBody} onBody={setDraftBody} inset>
                <div className="grid min-h-0 flex-1 grid-cols-2">
                  <textarea
                    value={draftBody}
                    onChange={(e) => setDraftBody(e.target.value)}
                    spellCheck={false}
                    aria-label="Draft source"
                    data-testid="draft-source"
                    className="min-h-[50vh] resize-none border-r border-control bg-surface/40 p-3 font-mono text-body text-fg-2 outline-none"
                  />
                  <div className={cn("flex min-h-0 flex-col p-3", draftPane === "preview" && "overflow-y-auto")}>
                    <div className="mb-2 flex flex-none gap-1">
                      <button type="button" data-testid="draft-pane-preview" onClick={() => setDraftPane("preview")}
                        className={cn("rounded-md px-2 py-1 text-small", draftPane === "preview" ? "bg-surface-4 text-fg" : "text-muted")}>Visual</button>
                      <button type="button" data-testid="draft-pane-chat" onClick={() => setDraftPane("chat")}
                        className={cn("rounded-md px-2 py-1 text-small", draftPane === "chat" ? "bg-surface-4 text-fg" : "text-muted")}>Chat</button>
                    </div>
                    {draftPane === "preview" ? (
                      <Markdown source={draftBody} onChange={setDraftBody} />
                    ) : (
                      <div className="flex min-h-0 flex-1 flex-col">
                        {draftBody !== doc.body ? (
                          <p className="text-small text-st-blocked" data-testid="draft-chat-unsaved">
                            You have unsaved changes in this draft. Save the draft first: a chat edit opens a new version and would drop them.
                          </p>
                        ) : (
                          <AssistantPanel entityType="document" entityId={doc.id} projectId={activeId} onApplied={draftApplied} />
                        )}
                      </div>
                    )}
                  </div>
                </div>
              </DiagramTextSlot>
            </div>
          ) : (
          <div className="space-y-6" role={spec && blocks.length > 1 ? "tabpanel" : undefined}
            id={spec && blocks.length > 1 ? "diagram-tabpanel" : undefined}
            aria-labelledby={spec && blocks.length > 1 ? `diagram-tab-${shownTab}` : undefined}>
            <ReferenceBody key={doc.id} doc={spec && doc.body && blocks.length > 1 ? { ...doc, body: bodyShowingDiagram(doc.body, shownTab) } : doc}
              flowSource={{ projectId: activeId, docId: doc.id }} boardMoves={boardMoves} />
            {spec && doc.slug && <SpecSecurityReview projectId={activeId} slug={doc.slug} />}
            <CitedByList citedBy={doc.cited_by} state={doc.cited_by_state} />
          </div>
          )
        ) : tab === "evidence" ? (
          <SpecEvidence projectId={activeId} slug={doc.slug ?? ""} title={doc.title} body={doc.body ?? ""}
            specVersion={doc.spec_version ?? ""} canWrite={canWrite === true} />
        ) : (
          <div className="space-y-1.5" data-testid="reference-history">
            {spec && doc.history.length > 1 && <VersionCompare projectId={activeId} history={doc.history} shownId={doc.id} />}
            {[...doc.history].reverse().map((h) => (
              <div key={h.id} className="flex items-center gap-2 rounded-[10px] border border-control bg-surface-2 p-2.5" data-testid="reference-history-row">
                <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">{spec && h.spec_version ? h.spec_version : `v${h.version}`}</span>
                {spec && (h.version_state || h.status) && (
                  <span className="font-mono text-[9px] uppercase text-faint" data-testid="spec-history-state">{h.version_state || (h.status === "approved" ? "approved" : h.status)}</span>
                )}
                <HashChip label="hash" hash={h.content_hash} />
                <span className="font-mono text-[10px] text-faint">{h.created_by}</span>
                <span className="ml-auto flex items-center gap-2 font-mono text-[9px] uppercase">
                  {h.current && <span className="text-fg-2">current</span>}
                  {h.id === doc.id ? (
                    <span className="text-muted">shown</span>
                  ) : (
                    <button className="uppercase text-muted hover:text-fg" onClick={() => { setTab("preview"); navigate(`/prds/documents/${h.id}`); }}>
                      Open
                    </button>
                  )}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- contract

/** A contract body as the link read returns it. That read has no body state: it says whether
 *  a contract is attached, and why not. So "none attached" and "attached, no text returned"
 *  are each said, and neither is drawn as a blank contract. */
export function ContractBody({ contract }: { contract: SpecContract }) {
  if (!contract.attached) {
    return (
      <p className="text-body text-muted" data-testid="contract-absent">
        No contract is attached to this link: {contract.reason || "the read gave no reason"}. That is not an empty contract.
      </p>
    );
  }
  if (contract.body === null || contract.body.trim() === "") {
    return (
      <p className="text-body text-st-blocked" data-testid="body-unreadable">
        A contract is attached to this link, but the read returned no text for it. That is a read failure, not an empty contract.
      </p>
    );
  }
  return <Markdown source={contract.body} />;
}

/** The one write control on a contract (GRPH-3014). The owning project sees an editor that
 *  stores a new version. The linking project sees "Propose a change": its text is filed as a
 *  fix on the owner and no version is stored, so the reply's filed item is named. */
export function ContractWriter({ contract, owner, linkId }: { contract: SpecContract; owner: boolean; linkId: string }) {
  const { activeId } = useProjectCtx();
  const put = usePutLinkContract(activeId, linkId);
  const [open, setOpen] = React.useState(false);
  const [text, setText] = React.useState("");
  const [done, setDone] = React.useState<string | null>(null);
  const label = owner ? (contract.attached ? "Edit contract" : "Write contract") : "Propose a change";

  if (!open) {
    return (
      <div className="mb-4" data-testid={owner ? "contract-editor" : "contract-propose"}>
        <Button
          type="button"
          size="sm"
          onClick={() => {
            setText(contract.body ?? "");
            setDone(null);
            setOpen(true);
          }}
        >
          {label}
        </Button>
        {done && <p className="mt-2 text-small text-muted" role="status" data-testid="contract-write-result">{done}</p>}
      </div>
    );
  }
  return (
    <form
      className="mb-4 space-y-2"
      data-testid={owner ? "contract-editor" : "contract-propose"}
      onSubmit={(e) => {
        e.preventDefault();
        if (!text.trim()) return;
        put.mutate(text, {
          onSuccess: (r) => {
            setOpen(false);
            setDone(r.filed ? `${r.reason}: filed ${r.filed.id} on ${r.filed.project_id}.` : `${r.reason}.`);
          },
        });
      }}
    >
      <p className="text-small text-muted">
        {owner
          ? "Saving stores a new version of the contract on this project."
          : `This project does not own the contract. Sending files your text as a fix on ${contract.project_id ?? "the owning project"}; the contract changes only when that project writes it.`}
      </p>
      <textarea
        aria-label={owner ? "Contract text" : "Proposed contract text"}
        className="h-64 w-full rounded-[9px] border border-control bg-surface-2 p-3 font-mono text-[12px] text-fg outline-none"
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={!text.trim() || put.isPending}>
          {owner ? "Save version" : "Send proposal"}
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
      {put.isError && (
        <p className="text-body text-red-500" role="alert">
          {owner ? "Could not save the contract" : "Could not send the proposal"}: {errText(put.error)}
        </p>
      )}
    </form>
  );
}

/** The contract on one project link (GRPH-2998). Either end of the link reads the same body.
 *  The owner edits it; the linking side proposes a change (GRPH-3014). */
export function ContractReaderView() {
  const { linkId = "" } = useParams();
  const { activeId } = useProjectCtx();
  const { data: contract, error, isLoading } = useLinkContract(activeId, linkId);
  const [tab, setTab] = React.useState<DocTab>("preview");
  useOpenAtHeading(!!contract && tab === "preview");

  if (isLoading || !activeId) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  if (!contract) {
    return <NotFound kind="Contract" what={error && !isNotFound(error) ? `The contract on link ${linkId} could not be read (${errText(error)}); it` : `The contract on link ${linkId}`} />;
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="contract-reader">
      <ReaderHeader kind="Contract">
        <span className="min-w-0 flex-1 truncate text-[15px] font-semibold">
          Contract <span className="font-mono text-small text-faint">on link {contract.link_id ?? linkId}</span>
        </span>
        {contract.version !== null && (
          <span className="rounded-md bg-surface-4 px-2 py-1 font-mono text-[10px] text-muted-2" data-testid="contract-version">
            v{contract.version}
          </span>
        )}
        {contract.content_hash && <HashChip label="hash" hash={contract.content_hash} />}
      </ReaderHeader>
      <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-2 text-small text-muted">
        <span data-testid="contract-owner">
          {contract.project_id === null
            ? "The read did not say which project owns the contract."
            : contract.project_id === activeId
              ? "This project owns the contract."
              : `${contract.project_id} owns the contract; this project reads it through the link.`}
        </span>
        <div className="ml-auto"><DocTabs tab={tab} onTab={setTab} /></div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {tab === "preview" ? (
          <>
            {contract.project_id !== null && (
              <ContractWriter contract={contract} owner={contract.project_id === activeId} linkId={contract.link_id ?? linkId} />
            )}
            <ContractBody contract={contract} />
          </>
        ) : (
          <div className="space-y-1.5" data-testid="contract-history">
            {contract.attached && contract.version !== null ? (
              <>
                <div className="flex items-center gap-2 rounded-[10px] border border-control bg-surface-2 p-2.5" data-testid="contract-history-row">
                  <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">v{contract.version}</span>
                  {contract.content_hash && <HashChip label="hash" hash={contract.content_hash} />}
                  <span className="ml-auto font-mono text-[9px] uppercase text-fg-2">governing</span>
                </div>
                <p className="text-small text-muted" data-testid="contract-history-note">
                  The link read returns the governing version only. Earlier versions are kept on the owning project and are not listed here.
                </p>
              </>
            ) : (
              <p className="text-body text-muted" data-testid="contract-history-none">No contract is attached to this link, so there is no version to list.</p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------- set constraints

export const PROMPT_WORD: Record<SpecScreen["prompt"], string> = {
  none: "no prompt yet",
  compiled: "compiled, not accepted",
  accepted: "accepted prompt",
  stale: "stale",
};

export function SetConstraintsReaderView() {
  const { setId = "" } = useParams();
  const [search] = useSearchParams();
  const screenQ = search.get("screen") ?? "";
  const qc = useQueryClient();
  const { activeId } = useProjectCtx();
  const { data: ds, error, isLoading } = useSpecDesignSet(setId);
  const [tab, setTab] = React.useState<DocTab>("preview");
  const [busy, setBusy] = React.useState<string | null>(null);
  const [err, setErr] = React.useState("");

  if (isLoading) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  if (!ds) {
    return <NotFound kind="Set constraints" what={error && !isNotFound(error) ? `Design set ${setId} could not be read (${errText(error)}); it` : `Design set ${setId}`} />;
  }

  async function run(what: string, fn: () => Promise<SpecDesignSet>) {
    setBusy(what);
    setErr("");
    try {
      qc.setQueryData(keys.specDesignSet(setId), await fn());
      qc.invalidateQueries({ queryKey: keys.specLibrary(activeId) });
    } catch (e) {
      setErr(errText(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="constraints-reader">
      <ReaderHeader kind="Set constraints">
        <span className="min-w-0 flex-1 truncate text-[15px] font-semibold">
          {ds.id} <span className="font-mono text-small text-faint">for {ds.prd_id}</span>
        </span>
        {ds.constraints_hash && <HashChip label="hash" hash={ds.constraints_hash} />}
        <Button variant="outline" size="sm" disabled title="Set constraints are not hand-edited here" data-testid="constraints-edit">
          Edit
        </Button>
      </ReaderHeader>
      <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-2 text-small text-muted">
        <span data-testid="constraints-note">
          A spec is not accepted. It shows whether it aligns to its linked PRD.
        </span>
        <div className="ml-auto"><DocTabs tab={tab} onTab={setTab} /></div>
      </div>
      {err && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{err}</p>}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {tab === "preview" ? (
          <div className="space-y-5">
            <AlignmentPanel alignment={ds.alignment} />
            <BodyView state={ds.body_state} body={ds.body} absent="No set constraints have been written for this set." />
            <DesignSetScreens ds={ds} busy={busy} current={screenQ} onCompile={(screen) => run(`compile:${screen}`, () => api.compileScreen(setId, screen))} />
          </div>
        ) : (
          <div className="space-y-1.5" data-testid="constraints-history">
            {ds.history.length === 0 && <p className="text-body text-muted">These constraints have never been accepted.</p>}
            {[...ds.history].reverse().map((h, i) => (
              <div key={i} className="flex items-center gap-2 rounded-[10px] border border-control bg-surface-2 p-2.5">
                <HashChip label="hash" hash={h.constraints_hash} />
                <span className="text-small text-fg-2">accepted by {h.person}</span>
                <span className="ml-auto font-mono text-[9px] uppercase text-muted">{h.current ? "current" : "superseded"}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

const yesNo = (b: boolean) => (b ? "yes" : "no");

/** The set's alignment to its linked PRD, read from the payload. Never an accept gate. */
export function AlignmentPanel({ alignment }: { alignment?: SpecAlignment | null }) {
  if (!alignment) {
    return (
      <div className="rounded-[10px] border border-line-2 bg-surface-2 p-3 text-small text-muted" data-testid="alignment">
        <span data-testid="alignment-unavailable">Alignment is not available yet.</span>{" "}
        <span data-testid="alignment-approved">Not approved to build.</span>
      </div>
    );
  }
  const row = (label: string, id: string, value: React.ReactNode) => (
    <div className="flex gap-2">
      <span className="w-44 flex-none text-faint">{label}</span>
      <span className="text-fg-2" data-testid={id}>{value}</span>
    </div>
  );
  return (
    <div className="space-y-1 rounded-[10px] border border-line-2 bg-surface-2 p-3 text-small" data-testid="alignment">
      {row("Linked PRD", "alignment-prd", alignment.linked_prd ?? "none linked")}
      {row("PRD passed its gates", "alignment-prd-passed", yesNo(alignment.prd_passed))}
      {row("Gaps", "alignment-gaps", alignment.gaps.length === 0 ? "none" : (
        <ul>{alignment.gaps.map((g) => <li key={g}>{g}</li>)}</ul>
      ))}
      {row("Functionally complete", "alignment-complete", yesNo(alignment.functionally_complete))}
      {row("Approved to build", "alignment-approved", alignment.approved_to_build ? "Approved to build" : "Not approved to build")}
    </div>
  );
}

/** Each screen: its prompt state and whether a compile is refused.
 *  `current` is the screen named by `?screen=` when Specs opened this set. */
export function DesignSetScreens({ ds, busy, onCompile, current }: {
  ds: SpecDesignSet;
  busy?: string | null;
  onCompile?: (screen: string) => void;
  current?: string;
}) {
  return (
    <div data-testid="design-set-screens">
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
        Screens · set {ds.status}{ds.status === "stale" && ds.stale_reason ? ` (${ds.stale_reason})` : ""}
      </div>
      {ds.screens.length === 0 && <p className="text-body text-muted">This set lists no screens yet.</p>}
      <div className="space-y-1.5">
        {ds.screens.map((s) => {
          const on = !!current && current === s.screen;
          return (
            <div
              key={s.screen}
              className={cn(
                "flex items-center gap-2 rounded-[10px] border bg-surface-2 px-3 py-2",
                on ? "border-control-hover" : "border-line-2",
              )}
              data-testid="design-screen"
              data-screen={s.screen}
              data-current={on ? "true" : undefined}
              aria-current={on ? "true" : undefined}
            >
              <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{s.screen}</span>
              <span className="font-mono text-[10.5px] text-muted" data-testid="screen-prompt">{PROMPT_WORD[s.prompt]}</span>
              {s.compile_refused.length > 0 ? (
                <span className="font-mono text-[10.5px] text-muted" data-testid="screen-compile">
                  compile refused: {s.compile_refused.join("; ")}
                </span>
              ) : onCompile ? (
                <Button size="sm" variant="outline" disabled={!!busy} onClick={() => onCompile(s.screen)} data-testid="screen-compile">
                  {busy === `compile:${s.screen}` ? "Compiling…" : "Compile"}
                </Button>
              ) : null}
            </div>
          );
        })}
      </div>
      {ds.constraints_accepted && ds.screens.some((s) => s.prompt === "stale") && (
        <p className="mt-2 text-small text-muted" data-testid="stale-until-compiled">
          Accepting the constraints does not refresh a stale prompt: it stays stale until it is compiled again.
        </p>
      )}
    </div>
  );
}

/** The PRD's design set, summarized for the PRD reader, with Open design set. */
export function DesignSetSummary({ ds }: { ds: SpecDesignSet }) {
  const navigate = useNavigate();
  const n = (p: SpecScreen["prompt"]) => ds.screens.filter((s) => s.prompt === p).length;
  return (
    <div className="flex items-center gap-2 text-small text-muted" data-testid="prd-design-set">
      <span>Design set {ds.id} · {ds.status}</span>
      <span data-testid="prd-design-set-counts">
        {n("accepted")} accepted · {n("stale")} stale · {n("none")} no prompt yet{n("compiled") ? ` · ${n("compiled")} compiled, not accepted` : ""}
      </span>
      <button className="text-fg-2 underline-offset-2 hover:underline" onClick={() => navigate(`/prds/constraints/${ds.id}`)}>
        Open design set
      </button>
    </div>
  );
}

/** The PRD's linked items, with done ones hideable. */
/** The reference documents filed against one PRD (GRPH-2999), each linking to the read-only
 *  reader. Read from the Specs list, whose reference rows name their PRD by key. A list that
 *  could not load says so; it does not read as "none". */
export function PrdReferenceDocuments({ projectId, prdId }: { projectId: string; prdId: string }) {
  const lib = useSpecLibrary(projectId);
  const rows = (lib.data?.documents_other ?? []).filter((d) => d.kind === "reference" && d.prd_id === prdId);
  return (
    <div data-testid="prd-reference-documents">
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
        Reference documents · {lib.data ? rows.length : "…"}
      </div>
      {lib.isError ? (
        <p className="text-body text-st-blocked">Reference documents could not be loaded.</p>
      ) : !lib.data ? (
        <p className="text-body text-muted">Loading…</p>
      ) : rows.length === 0 ? (
        <p className="text-body text-muted">No reference documents are filed against this PRD.</p>
      ) : (
        <div className="space-y-1">
          {rows.map((d) => (
            <Link
              key={d.id}
              to={`/prds/documents/${encodeURIComponent(d.id)}`}
              data-testid={`prd-reference-${d.id}`}
              className="flex items-center gap-2 text-small hover:underline"
            >
              <span className="w-[72px] flex-none font-mono text-[10px] text-faint">v{d.version}</span>
              <span className="min-w-0 flex-1 truncate text-accent">{d.title}</span>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}

const CITE_KIND: Record<CitedBy["source_kind"], string> = {
  prd: "PRD", item: "Item", preamble: "Preamble", reference: "Reference", contract: "Contract",
};

function citedByHref(c: CitedBy): string | null {
  if (c.source_kind === "prd") return `/prds/${encodeURIComponent(c.source_id)}`;
  if (c.source_kind === "reference") return `/prds/documents/${encodeURIComponent(c.source_id)}`;
  if (c.source_kind === "preamble") return "/prds/preamble";
  return null;
}

/** What cites this document (GRPH-3008), from the stored citation table. The PRD editor and
 *  the reference reader show the same list. A null list is "not built yet", never "nothing
 *  cites it"; an older server that sends no field shows nothing at all. */
export function CitedByList({ citedBy, state }: { citedBy: CitedBy[] | null | undefined; state: CitedByState | undefined }) {
  if (state === undefined) return null;
  const rows = citedBy ?? [];
  return (
    <div data-testid="cited-by">
      <div className="mb-2 font-mono text-[10px] uppercase tracking-wide text-faint">
        Cited by · {state === "built" ? rows.length : "…"}
      </div>
      {state !== "built" || citedBy == null ? (
        <p className="text-body text-muted" data-testid="cited-by-not-built">
          The citation index is being built. What cites this is not known yet.
        </p>
      ) : rows.length === 0 ? (
        <p className="text-body text-muted" data-testid="cited-by-empty">Nothing cites this.</p>
      ) : (
        <div className="space-y-1">
          {rows.map((c) => {
            const href = citedByHref(c);
            const label = (
              <>
                <span className="w-[72px] flex-none font-mono text-[10px] text-faint">{CITE_KIND[c.source_kind]}</span>
                <span className="min-w-0 flex-1 truncate">
                  <span className={href ? "text-accent" : "text-fg-2"}>{c.title || c.source_id}</span>
                  <span className="ml-2 font-mono text-[10px] text-muted">{c.token}</span>
                </span>
              </>
            );
            const key = `${c.source_kind}:${c.source_id}:${c.token}`;
            return href ? (
              <Link key={key} to={href} data-testid="cited-by-row" className="flex items-center gap-2 text-small hover:underline">{label}</Link>
            ) : (
              <div key={key} data-testid="cited-by-row" className="flex items-center gap-2 text-small">{label}</div>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function LinkedItemsList({ projectId, linked }: { projectId: string; linked: string[] }) {
  const { data: items = [] } = useItems(projectId);
  const [hideDone, setHideDone] = React.useState(false);
  const rows = items.filter((it) => linked.includes(it.id));
  const shown = hideDone ? rows.filter((it) => it.status !== "done") : rows;
  return (
    <div data-testid="prd-linked-items">
      <div className="mb-2 flex items-center gap-2">
        <span className="font-mono text-[10px] uppercase tracking-wide text-faint">Linked items · {linked.length}</span>
        <label className="ml-auto flex items-center gap-1.5 text-small text-muted">
          <input type="checkbox" checked={hideDone} onChange={(e) => setHideDone(e.target.checked)} data-testid="hide-done" />
          Hide done
        </label>
      </div>
      {linked.length === 0 ? (
        <p className="text-body text-muted">No items are linked to this PRD.</p>
      ) : shown.length === 0 && hideDone && rows.length === linked.length ? (
        <p className="text-body text-muted" data-testid="all-done">Every linked item is done.</p>
      ) : (
        <div className="space-y-1">
          {shown.map((it) => (
            <div key={it.id} className="flex items-center gap-2 text-small">
              <span className="w-[72px] flex-none font-mono text-[10px] text-faint">{it.id}</span>
              <span className="min-w-0 flex-1 truncate text-fg-2">{it.title}</span>
              <span className="font-mono text-[10px] text-muted">{it.status}</span>
            </div>
          ))}
          {rows.length < linked.length && (
            <p className="text-small text-muted">{linked.length - rows.length} linked id(s) are not in this project's item list.</p>
          )}
        </div>
      )}
    </div>
  );
}
