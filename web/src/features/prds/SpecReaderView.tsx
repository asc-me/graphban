import { useQueryClient } from "@tanstack/react-query";
import { ArrowLeft } from "lucide-react";
import * as React from "react";
import { Link, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";

import { Button } from "@/components/ui/button";
import type { FlowSource } from "@/features/canvas/StartFlowControl";
import { useProjectCtx } from "@/features/ProjectContext";
import {
  api,
  type SpecAlignment,
  type SpecBodyState,
  type SpecContract,
  type SpecDesignSet,
  type SpecReferenceDocument,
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
  useSpecDesignSet,
  useSpecDocument,
  useMyMemberships,
  useSpecLibrary,
  useSpecPreamble,
} from "@/lib/queries";

import { AssistantPanel } from "@/features/assistant/AssistantPanel";
import { DiagramTextSlot, diagramBlocks, replaceDiagramText } from "./DiagramTextEditor";
import { DIAGRAM_TYPES, drawingFamily, listedType, typeRefusal, withTag } from "./diagramTypes";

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
    <div className="flex flex-none items-center gap-3 border-b border-line px-5 py-3" data-testid="spec-reader-header">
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

type DocTab = "preview" | "history" | "chat";

function DocTabs({ tab, onTab, chat = false }: { tab: DocTab; onTab: (t: DocTab) => void; chat?: boolean }) {
  return (
    <div className="flex items-center gap-1 rounded-lg border border-line-2 bg-surface-2 p-0.5" data-testid="spec-doc-tabs">
      {((chat ? ["preview", "history", "chat"] : ["preview", "history"]) as DocTab[]).map((t) => (
        <button
          key={t}
          data-tab={t}
          onClick={() => onTab(t)}
          className={cn("rounded-md px-2 py-1 text-[11.5px] capitalize", tab === t ? "bg-surface-4 text-fg" : "text-muted hover:text-fg-2")}
        >
          {t}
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
      <ul className="space-y-0.5" data-testid="type-menu-why">
        {why.map(({ t, reason }) => <li key={t.value}>{reason}</li>)}
      </ul>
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
  useOpenAtHeading(!!doc && tab === "preview");
  React.useEffect(() => { setMoves({}); setSaveErr(""); }, [docId]);

  if (isLoading || !activeId) return <div className="flex h-full items-center justify-center text-[13px] text-muted">Loading…</div>;
  const spec = doc?.kind === "system_spec";
  const state = spec ? (doc?.status ?? "idea") : "";
  const locked = state === "approved";
  if (!doc) {
    return <NotFound kind="Reference" what={error && !isNotFound(error) ? `Reference document ${docId} could not be read (${errText(error)}); it` : `Reference document ${docId}`} />;
  }
  const newest = doc.history.find((h) => h.current);
  // A spec draft opens in the chat editor, and the chat edits THIS draft — its target is the
  // draft document, never the PRD body (GRPH-3389). An approved change saves a new draft
  // version, so the reader reloads and opens the newest one.
  const chatOnDraft = spec && state === "draft" && !!doc.prd_id;
  const draftApplied = async () => {
    await qc.invalidateQueries({ queryKey: keys.specDocument(activeId, doc.id) });
    const fresh = await api.specDocument(activeId, doc.id);
    const head = fresh.history.find((h) => h.current);
    if (head && head.id !== doc.id) navigate(`/prds/documents/${head.id}`);
  };
  const specNumber = spec && doc.spec_version ? doc.spec_version : "";
  // A position can be saved only on the newest idea whose stored text is shown. A locked
  // version, a PRD's draft, an older version, a reference document or a body that is not
  // stored gets no drag at all: a move that is silently lost is the defect (GRPH-3256).
  const canSavePositions = spec && state === "idea" && doc.body_state === "stored"
    && !!doc.body && !!doc.slug && newest?.id === doc.id;
  const boardMoves: BoardMoves = canSavePositions
    ? (index, scene) => setMoves((prev) => ({ ...prev, [index]: scene }))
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
        {canSavePositions && Object.keys(moves).length > 0 && (
          <Button size="sm" onClick={savePositions} disabled={saving} data-testid="save-positions">
            {saving ? "Saving…" : "Save positions"}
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
        <div className="ml-auto"><DocTabs tab={tab} onTab={setTab} chat={chatOnDraft} /></div>
      </div>
      {saveErr && <p className="mx-5 mt-2 text-small text-st-blocked" data-testid="spec-error">{saveErr}</p>}
      {spec && doc.body_state === "stored" && doc.body && diagramBlocks(doc.body).map((block, index, all) => (
        <TypeMenu key={block.index} doc={doc} block={block} index={index} total={all.length}
          editable={canSavePositions} onChange={saveType} />
      ))}
      <div className="min-h-0 flex-1 overflow-y-auto p-5">
        {tab === "chat" && chatOnDraft ? (
          <div className="h-full min-h-[320px]" data-testid="spec-draft-chat">
            <AssistantPanel entityType="document" entityId={doc.id} projectId={activeId} onApplied={draftApplied} />
          </div>
        ) : tab === "preview" || tab === "chat" ? (
          <div className="space-y-6">
            <ReferenceBody key={doc.id} doc={doc} flowSource={{ projectId: activeId, docId: doc.id }} boardMoves={boardMoves} />
            <CitedByList citedBy={doc.cited_by} state={doc.cited_by_state} />
          </div>
        ) : (
          <div className="space-y-1.5" data-testid="reference-history">
            {[...doc.history].reverse().map((h) => (
              <div key={h.id} className="flex items-center gap-2 rounded-[10px] border border-control bg-surface-2 p-2.5" data-testid="reference-history-row">
                <span className="rounded bg-surface-4 px-1.5 py-0.5 font-mono text-[10px] text-muted-2">{spec && h.spec_version ? h.spec_version : `v${h.version}`}</span>
                {spec && h.status && (
                  <span className="font-mono text-[9px] uppercase text-faint" data-testid="spec-history-state">{h.status === "approved" ? "locked" : h.status}</span>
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
