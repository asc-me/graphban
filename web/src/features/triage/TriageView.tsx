import { useQueryClient } from "@tanstack/react-query";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Info } from "lucide-react";
import { Link, useLocation, useSearchParams } from "react-router-dom";

import { FETCH_FAILED, PlannerError, TriageQueueSkeleton } from "@/components/planner/PlannerStates";
import { useProjectCtx } from "@/features/ProjectContext";
import { tagFromPath } from "@/lib/routes";
import { errorDetail } from "@/lib/errors";
import { keys, useArbiter, useMaintenanceLine, useSetArbiterMode, useSetArbiterStandards, useTriageFeed, useTriageWatch } from "@/lib/queries";
import type { DrainNote as DrainNoteData, TriageFeedRow } from "@/lib/types";

import { ThemedAgentFace } from "@/components/kit/BotThemePanel";
import { useReducedMotion } from "@/components/kit/shapes";
import "@/components/kit/kit.css";
import { NEEDS_YOU_GROUP_LABEL, NO_FILTERS, SaysSameNeeded, VIEWS, WORK_WORD, acceptableRuling, actionsFor, answerTextAction, answeredMetaCopy, askerAnswer, askerDiffers, duplicateHintCopy, filtersActive, formatAge, inView, matchesFilters, rowTitle, type TriageAction, type TriageFilters, type Undo } from "./actions";
import { DrainNote } from "./DrainNote";
import { TriageBot, workFace, askerMove, leaveMs, type LeaveMode } from "./motion";
import { RulingsSummary } from "./RulingsSummary";
import { OPEN_ANSWER_EVENT, TriageDetail, sourceHref } from "./TriageDetail";
import type { TriageView as TriageViewId } from "@/lib/types";

/**
 * Triage — one keyboard-driven queue across bugs, requests, blockers and collisions
 * (GRPH-1148, PRD-60 D11). Per-project: collision clustering reasons over one project's code
 * graph only.
 *
 * Three states are kept apart on purpose, because each reads as "nothing waiting" if merged:
 * still loading, a source that did not answer (`failed_sources`), and a queue that is truly
 * clear. Only the last may say "Triage clear".
 */

interface Processed {
  row: TriageFeedRow;
  result: string;
  undo: Undo;
  command?: string;
  drain?: DrainNoteData;
  /** The item an accepted bug became: the Processed line links to it (GRPH-1700). */
  itemId?: string;
}

const KIND_TEXT: Record<string, string> = {
  blocker: "text-st-blocked",
  collision: "text-st-review",
  answered: "text-st-done",
};
const kindText = (r: TriageFeedRow) => KIND_TEXT[r.kind] ?? "text-muted";

/** A question the arbiter has not finished and has not handed back. */
function questionUnresolved(row: TriageFeedRow | null | undefined): boolean {
  const d = row?.kind === "blocker" ? row.decision : undefined;
  return !!d && !d.rulings?.length && !d.arbiter_left_to_person;
}

function watchSettled(q: { isSuccess: boolean; isError: boolean; isFetching: boolean }): boolean {
  return q.isSuccess || (q.isError && !q.isFetching);
}

/** The open ticket's decision from a newer read of the feed. The queue itself is left as listed.
 *  A successful read that omits the row, or no longer carries a blocker decision, drops the old
 *  one — keeping it would keep reporting the arbiter's previous status and leave its answer
 *  controls live. A failed read stays on the listed decision: unread, not none. */
function overlayDecision(
  listed: TriageFeedRow | null,
  watch: { isSuccess: boolean; dataUpdatedAt: number; data?: { rows: TriageFeedRow[] } },
  feedUpdatedAt: number,
  decisionPending: boolean,
  openedLater: boolean,
): TriageFeedRow | null {
  if (!listed) return listed;
  if (decisionPending && listed.kind === "blocker") return { ...listed, decision: undefined };
  if (listed.kind !== "blocker" || !listed.decision) return listed;
  if (!watch.isSuccess || (watch.dataUpdatedAt <= feedUpdatedAt && !openedLater)) return listed;
  const fresh = watch.data?.rows.find((r) => r.id === listed.id);
  if (fresh?.kind === "blocker" && fresh.decision) return { ...listed, decision: fresh.decision };
  return { ...listed, decision: undefined };
}

const kindWord = (r: TriageFeedRow) =>
  r.kind === "prd_link" ? "PRD link"
    : r.kind === "project_link" ? "Project link"
      : r.kind[0].toUpperCase() + r.kind.slice(1);

/** The arbiter switch (GRPH-3110): off until a project owner or admin turns it on, and shown only to them.
 * While on, a question that reaches a person gets an agent's recommended answer beside it; the alert is not
 * delayed, and the person still decides. */
export function ArbiterSwitch({ projectId }: { projectId: string }) {
  const q = useArbiter(projectId);
  const set = useSetArbiterMode(projectId);
  const setStd = useSetArbiterStandards(projectId);
  if (!q.data?.can_change) return null;
  const on = q.data.on;
  const mode = q.data.mode ?? (on ? "on" : "off");
  const std = !!q.data.standards;
  return (
    <span className="flex max-w-full flex-wrap items-center gap-2" data-testid="arbiter-switch">
      {/* GRPH-3424: the same three-way setting as the Arbiter page. */}
      <span role="group" aria-label="Arbiter recommends answers to questions handed to a person"
        title="While on, an agent recommends an answer to each question handed to a person. The person still decides."
        className="flex max-w-full flex-wrap items-center gap-1">
        <span className="text-[13px] text-fg-2">Arbiter: <strong data-testid="arbiter-now">{on ? "on" : "off"}</strong></span>
        {(["follow", "on", "off"] as const).map((m) => (
          <button key={m} type="button" aria-pressed={mode === m} disabled={set.isPending}
            onClick={() => set.mutate(m)}
            className={`h-auto min-h-[34px] max-w-full whitespace-normal break-words rounded-[6px] border px-2 py-0.5 text-left text-[12px] ${mode === m ? "border-fg bg-surface-3" : "border-control bg-surface-2"} text-fg-2 hover:text-fg disabled:opacity-60`}>
            {m === "follow" ? "Follow server" : m === "on" ? "On" : "Off"}
          </button>
        ))}
      </span>
      {/* GRPH-3200: a separate switch, off by default (Graphban works offline by default). */}
      <button
        type="button"
        role="switch"
        aria-checked={std}
        aria-label="Look up industry standards"
        title="While on, the arbiter may web-search for industry standards on a question the project's own record does not settle. It never opens pages, and the project's own decisions come first."
        data-testid="arbiter-standards-switch"
        disabled={setStd.isPending}
        onClick={() => setStd.mutate(!std)}
        className="h-auto min-h-[34px] max-w-full whitespace-normal break-words rounded-[6px] border border-control bg-surface-2 px-2 py-0.5 text-left text-[12px] text-fg-2 hover:text-fg disabled:opacity-60"
      >
        Look up industry standards: <strong>{std ? "on" : "off"}</strong>
      </button>
      {set.isError && <span className="text-small text-red-500">{errorDetail(set.error, "Could not save")}</span>}
      {setStd.isError && <span className="text-small text-red-500">{errorDetail(setStd.error, "Could not save")}</span>}
    </span>
  );
}

/** The tag and left edge a row wears. A question wears its state, not "Blocker". */
function tagOf(r: TriageFeedRow): { word: string; text: string } {
  if (r.kind === "blocker" && r.question_state === "response_needed")
    return { word: "Response Needed", text: "text-st-review" };
  if (r.kind === "blocker" && r.question_state === "checking")
    return { word: "Checking context", text: "text-muted" };
  return { word: kindWord(r), text: kindText(r) };
}

/** A meta fragment the server's rank_reason already states. "blocks GRPH-1353" restates
 *  "blocks 1 ticket" (triage.py); "needs a decision" restates "a question for you". */
function repeatsRank(part: string, rank: string | undefined): boolean {
  if (!rank) return false;
  const reason = rank.trim().toLowerCase();
  const fact = part.trim().toLowerCase();
  if (fact === reason) return true;
  if (/^blocks \d+ tickets?$/.test(reason) && fact.startsWith("blocks ")) return true;
  return reason === "a question for you" && fact === "needs a decision";
}

/** The last line of a row, facts said once: what the row is, then its own particulars. */
function metaOf(r: TriageFeedRow, step: string): ReactNode {
  if (r.kind === "blocker") {
    // The next step names the end of the chain. Keep the immediate dependency if it differs.
    // Compare the whole ticket key before the optional ", which is also blocked" suffix.
    let state = r.question_state ? null : r.decision ? "needs a decision" : r.waiting_on ? `waiting on ${r.waiting_on.id}` : null;
    if (state?.toLowerCase() === step.split(",", 1)[0]) state = null;
    const claim = r.agent?.model ? null : (r.owner ?? "unclaimed");
    const blocks = r.blocks ? `blocks ${r.blocks.id}${r.blocks_more ? ` +${r.blocks_more}` : ""}` : null;
    return [blocks, claim, state].filter((p): p is string => !!p && !repeatsRank(p, r.rank_reason)).join(" · ");
  }
  if (r.kind === "collision") return `${r.members.length} items · ${r.risk}`;
  if (r.kind === "answered") {
    const copy = answeredMetaCopy(r.by, r.answered_by);
    return r.by?.agent ? <span data-testid="answered-meta" className="text-purple">{copy}</span> : copy;
  }
  if (r.kind === "prd_link" || r.kind === "project_link")
    return `${r.from.id} → ${r.to.id} · asked by ${r.by || "anonymous"}`;
  return `↑ ${r.votes} · ${r.by || "anonymous"}${r.duplicate ? ` · ${duplicateHintCopy(r.duplicate.id, r.duplicate.score)}` : ""}`;
}

export function TriageView() {
  const { active } = useProjectCtx();
  const { pathname } = useLocation();
  const projectId = active?.id ?? "";
  const qc = useQueryClient();
  const feedQ = useTriageFeed(projectId);
  const arbiterQ = useArbiter(projectId);
  const lineQ = useMaintenanceLine(projectId || undefined);
  // The subtitle says what a person does here; the mechanics sit behind the (i) (GRPH-2328).
  const [helpOpen, setHelpOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  // A failed read is "unread", not "none": accept stays offered and the server decides.
  const line = lineQ.isError ? "unread" as const : lineQ.isLoading ? undefined : (lineQ.data ?? null);

  // The approved design (GRPH-3344): the page opens on what needs a person, in priority order.
  const [tab, setTab] = useState<TriageViewId>("needs_you");
  const [filters, setFilters] = useState<TriageFilters>(NO_FILTERS);
  // `?item=KEY` (the bell's alert links, GRPH-1527) opens on that row whatever view or filter
  // is on: the deep link clears both, so the row is never hidden by a filter it did not choose.
  const [params] = useSearchParams();
  const linked = params.get("item");
  const [selId, setSelId] = useState<string | null>(linked);
  // Below md the list and the open question are one screen each (GRPH-3662):
  // the list first, then the question at full height with a way back. Wider screens
  // keep both side by side (GRPH-3644).
  const [phonePane, setPhonePane] = useState<"list" | "detail">(linked ? "detail" : "list");
  const [processed, setProcessed] = useState<Processed[]>([]);
  const [confirming, setConfirming] = useState<TriageAction | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // A question chosen to be answered first: the answer is held until the person says whether it
  // means the same as the recommendation (GRPH-3111).
  const [asking, setAsking] = useState<SaysSameNeeded | null>(null);
  const busy = useRef(false);
  // Rows whose answer is being acted out (GRPH-3353): they stay listed until the motion ends.
  // `ok` is the server having accepted the answer.
  const [leaving, setLeaving] = useState<Record<string, { mode: LeaveMode; ok: boolean }>>({});
  const reduced = useReducedMotion();
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  useEffect(() => () => timers.current.forEach(clearTimeout), []);
  const [playing, setPlaying] = useState<string | null>(null);
  // A second bell click while Triage is already open changes only the query string.
  useEffect(() => {
    if (linked) {
      setTab("all");
      setFilters(NO_FILTERS);
      setSelId(linked);
      setPhonePane("detail");
    }
  }, [linked]);

  const hidden = useMemo(
    () => new Set(processed.map((p) => p.row.id).filter((id) => !leaving[id])),
    [processed, leaving],
  );
  // An answered decision comes back as its own receipt row, so answering it here does not hide it.
  const live = useMemo(
    () => (feedQ.data?.rows ?? []).filter((r) => r.kind === "answered" || !hidden.has(r.id)),
    [feedQ.data, hidden],
  );
  const activeFilters = filtersActive(filters);
  const shown = useMemo(
    () => live.filter((r) => inView(r, tab) && matchesFilters(r, filters)),
    [live, tab, filters],
  );
  // The page's number is the Needs-you set — the same one the server's `triage_waiting`
  // counts, which Home's Triage tile and the sidebar badge read (GRPH-2143, GRPH-3344).
  // A ticket key selects the question row that blocks it; a wait key selects itself.
  const resolvedSel = useMemo(() => {
    if (!selId) return null;
    const rows = feedQ.data?.rows ?? [];
    return rows.find((r) => r.id === selId)?.id
      ?? rows.find((r) => (r.kind === "blocker" || r.kind === "answered") && r.blocks?.id === selId)?.id
      ?? selId;
  }, [selId, feedQ.data]);
  const linkMissing = !!linked && !!feedQ.data && !feedQ.isFetching
    && !(feedQ.data.rows).some((r) => r.id === linked || ((r.kind === "blocker" || r.kind === "answered") && r.blocks?.id === linked));
  // A linked key that is not in the feed selects nothing: never a different row (GRPH-1606).
  const listed = shown.find((r) => r.id === resolvedSel) ?? (linkMissing ? null : (shown[0] ?? null));
  // A feed fetched on this visit is the first ticket's opening read. On return, even a
  // cache hit within staleTime can still say looking after the answer was saved. Re-read
  // cached and later openings before showing an unresolved decision. Only an answer that
  // arrives after that opening read plays out (GRPH-3353).
  const shownId = listed?.id ?? null;
  const [openGate, setOpenGate] = useState<{ id: string | null; pending: boolean; gen: number }>(
    { id: null, pending: false, gen: 0 },
  );
  if (shownId !== openGate.id) {
    const needsRead = questionUnresolved(listed) && (openGate.id !== null || !feedQ.isFetchedAfterMount);
    setOpenGate({
      id: shownId,
      pending: needsRead,
      gen: needsRead ? openGate.gen + 1 : openGate.gen,
    });
  }
  const listedDecision = listed?.kind === "blocker" ? listed.decision : undefined;
  const decisionPending = openGate.pending && questionUnresolved(listed) && openGate.id === shownId;
  // While the open question waits, re-read it: often while the arbiter works. A pending open
  // uses its own interval on this render, so the read is not left until the steady watch arms.
  const [watchEvery, setWatchEvery] = useState<number | false>(false);
  const openInterval = !decisionPending ? false : listedDecision?.arbiter_working ? 2000 : 10_000;
  const watchQ = useTriageWatch(
    projectId, openInterval || watchEvery, { data: feedQ.data, updatedAt: feedQ.dataUpdatedAt }, openGate.gen,
  );
  if (shownId === openGate.id && openGate.pending && (!questionUnresolved(listed) || watchSettled(watchQ))) {
    setOpenGate((g) => (g.pending && g.id === shownId ? { ...g, pending: false } : g));
  }
  const sel = useMemo(
    () => overlayDecision(listed, watchQ, feedQ.dataUpdatedAt, decisionPending, openGate.gen > 0),
    [listed, watchQ.isSuccess, watchQ.data, watchQ.dataUpdatedAt, feedQ.dataUpdatedAt, decisionPending, openGate.gen],
  );
  const waitingOn = !decisionPending && sel?.kind === "blocker" && sel.decision
    && !sel.decision.rulings?.length && !sel.decision.arbiter_left_to_person ? sel.decision : null;
  const nextWatch = decisionPending
    ? openInterval
    : (!waitingOn ? false : waitingOn.arbiter_working ? 2000 : 10_000);
  useEffect(() => { setWatchEvery(nextWatch); }, [nextWatch]);
  // The create-the-line notice belongs to the row it was raised on.
  const selRowId = sel?.id ?? null;
  useEffect(() => { setNotice(null); setAsking(null); }, [selRowId]);
  const actions = useMemo(
    () => (decisionPending || !sel ? [] : actionsFor(sel, projectId, line, playing === sel.id))
      // Accept waits for the typed-out answer to finish, the key as well as the button.
      .filter((a) => !(a.acceptsRuling && playing === sel?.id)),
    [decisionPending, sel, projectId, line, playing],
  );

  // An answer or an undo moves the agreement numbers too; a closed panel has no
  // query, so invalidating its key fetches nothing (GRPH-3112).
  const refresh = useCallback(
    () => Promise.all([
      qc.invalidateQueries({ queryKey: ["triage-feed", projectId] }),
      qc.invalidateQueries({ queryKey: keys.rulingsSummary(projectId) }),
    ]),
    [qc, projectId],
  );

  const run = useCallback(
    async (action: TriageAction, reason?: string) => {
      if (!sel || busy.current || leaving[sel.id]) return;
      busy.current = true;
      setConfirming(null);
      setError(null);
      const i = shown.findIndex((r) => r.id === sel.id);
      const next = shown[i + 1] ?? shown[i - 1] ?? null;
      const id = sel.id;
      const from = selId;
      const started = Date.now();
      const agreedOn = sel.kind === "blocker" && askerAnswer(sel) && acceptableRuling(sel) && !askerDiffers(sel)
        ? askerAnswer(sel) : undefined;
      const mode: LeaveMode | null = !action.answers || sel.kind !== "blocker" || reduced ? null
        : agreedOn && (action.acceptsRuling || action.label === agreedOn) ? "agree"
          : action.acceptsRuling ? "accept" : "answer";
      const stay = () => setLeaving(({ [id]: _, ...rest }) => rest);
      if (mode) setLeaving((l) => ({ ...l, [id]: { mode, ok: false } }));
      try {
        const { result, undo, command, drain, itemId } = await action.run(reason);
        if (action.stays) {
          // Create-the-line: the request stays `new` and selected.
          setNotice(result);
          void qc.invalidateQueries({ queryKey: ["line", projectId] });
          return;
        }
        setNotice(null);
        setProcessed((p) => [...p, { row: sel, result, undo, command, drain, itemId }]);
        // An answered decision comes back as its own receipt row, so stay on it (GRPH-1655).
        // Someone who moved to another ticket while this was in flight stays there.
        if (action.answers) setSelId((cur) => (cur === from ? sel.id : cur));
        else setSelId(next?.id ?? null);
        if (mode) {
          setLeaving((l) => ({ ...l, [id]: { mode, ok: true } }));
          timers.current.push(setTimeout(() => { void refresh().finally(stay); },
            Math.max(0, leaveMs(mode) - (Date.now() - started))));
        } else {
          void refresh();
        }
      } catch (e) {
        if (mode) stay();
        if (e instanceof SaysSameNeeded) { setAsking(e); return; }
        // The row stays: a failed action must not look processed.
        setError(`${action.label} failed — ${e instanceof Error ? e.message : "the request failed"}`);
        // Somebody else may have decided the link first: re-read rather than keep offering it.
        if (sel.kind === "prd_link" || sel.kind === "project_link") void refresh();
        // A question edited while it was read: show the new version (GRPH-3111).
        if (sel.kind === "blocker" && sel.decision) void refresh();
      } finally {
        busy.current = false;
        if (sel.kind === "prd_link") {
          void qc.invalidateQueries({ queryKey: ["link-oversight"] });
          void qc.invalidateQueries({ queryKey: ["my-alerts"] });
        }
        if (sel.kind === "project_link") {
          void qc.invalidateQueries({ queryKey: ["project-links", projectId] });
        }
      }
    },
    [sel, selId, shown, leaving, reduced, refresh, qc, projectId],
  );

  const trigger = useCallback(
    (action: TriageAction) => (action.confirm ? setConfirming(action) : void run(action)),
    [run],
  );

  const undo = useCallback(async () => {
    const last = processed[processed.length - 1];
    if (!last || busy.current) return;
    busy.current = true;
    setError(null);
    try {
      await last.undo();
      setProcessed((p) => p.slice(0, -1));
      setTab("all");
      setFilters(NO_FILTERS);
      setSelId(last.row.id);
      void refresh();
    } catch (e) {
      setError(`Undo failed — ${e instanceof Error ? e.message : "the request failed"}`);
    } finally {
      busy.current = false;
    }
  }, [processed, refresh]);

  const move = useCallback(
    (dir: number) => {
      if (!shown.length) return;
      const i = Math.max(0, shown.findIndex((r) => r.id === sel?.id));
      setSelId(shown[Math.min(shown.length - 1, Math.max(0, i + dir))].id);
    },
    [shown, sel],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const t = e.target as HTMLElement | null;
      // Letter keys never fire while focus is in a text field.
      if (t && (/^(input|textarea|select)$/i.test(t.tagName) || t.isContentEditable)) return;
      const k = e.key.toLowerCase();
      if (confirming) {
        if (e.key === "Enter") { if (t?.tagName !== "BUTTON" && !confirming.asksReason) { e.preventDefault(); void run(confirming); } }
        else if (e.key === "Escape") setConfirming(null);
        return;
      }
      if (k === "j" || e.key === "ArrowDown") { move(1); e.preventDefault(); return; }
      if (k === "k" || e.key === "ArrowUp") { move(-1); e.preventDefault(); return; }
      if (e.key === "Backspace") { void undo(); e.preventDefault(); return; }
      const tabHit = VIEWS.find((x) => x.key === e.key);
      if (tabHit) { setTab(tabHit.id); setSelId(null); setPhonePane("list"); return; }
      if (e.key === "Enter") {
        // A focused button handles its own Enter; running the primary too would fire twice.
        if (t?.tagName === "BUTTON") return;
        const primary = actions.find((a) => a.primary);
        if (primary) { e.preventDefault(); trigger(primary); }
        return;
      }
      if (k === "c") {
        const ta = document.querySelector<HTMLTextAreaElement>("textarea[data-triage-comment]");
        if (ta) { ta.focus(); e.preventDefault(); return; }
        if (sel?.kind === "blocker" && sel.decision) {
          window.dispatchEvent(new Event(OPEN_ANSWER_EVENT));
          e.preventDefault();
          return;
        }
      }
      const hit = actions.find((a) => a.key === k || a.alias === k);
      if (hit) { e.preventDefault(); trigger(hit); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [actions, confirming, move, run, trigger, undo, sel]);

  const loading = feedQ.isLoading;
  const failedRead = feedQ.isError && !feedQ.data;
  const failedSources = feedQ.data?.failed_sources ?? [];

  const queueClear = !loading && !failedRead && live.length === 0 && failedSources.length === 0;
  // A phone shows the list or the open question, never both (GRPH-3662). With nothing
  // selected the list stays on screen instead of leaving the pane empty.
  const detailOpen = !!sel && phonePane === "detail";
  const processedCard = processed.length > 0 && (
    <div className="border-t border-line px-3.5 py-2.5">
      <div className="flex items-center gap-2 font-mono text-[11.5px] font-semibold uppercase tracking-[0.07em] text-muted">
        <span className="flex-1">Processed</span>
        <button
          onClick={() => void undo()}
          className="rounded border border-control px-1.5 py-px normal-case tracking-normal text-muted hover:text-fg"
        >
          Undo last <Kbd>⌫</Kbd>
        </button>
      </div>
      <ul className="mt-1.5 space-y-1">
        {processed.slice(-5).reverse().map((p) => (
          <li key={p.row.id} className="text-small text-muted">
            <span className="font-mono text-faint-2">{p.row.id}</span> {p.result}
            {p.itemId && (
              <>
                {" "}
                <Link to={sourceHref("decision", p.itemId, tagFromPath(pathname)) ?? "#"} className="text-purple underline">
                  Open {p.itemId}
                </Link>
              </>
            )}
            {p.drain && p.drain.status !== "live" && (
              <DrainNote compact status={p.drain.status} prd={p.drain.prd} message={p.drain.message} command={p.drain.command ?? p.command} />
            )}
          </li>
        ))}
      </ul>
    </div>
  );

  return (
    // Below lg the page grows and scrolls, so a stacked row is not cut by a nested list
    // scroller. At lg the view fills the frame and the split row is 1fr, so the divider
    // (the list column's border) reaches the panel bottom.
    <div className="flex min-h-full flex-col lg:h-full lg:min-h-0">
      {/* One header row (the approved design): title, the four views as tabs, the keyboard hints. */}
      <div className="flex max-w-full flex-wrap items-center gap-x-4 gap-y-2 border-b border-line px-6 py-3" data-testid="place-header">
        <h1 className="flex items-baseline gap-2.5 text-[21px] font-semibold leading-none text-fg" title="Decide what's waiting on you: blockers, bugs, requests, collisions.">
          Triage
          <span className="font-mono text-body font-normal text-muted" data-testid="place-header-tag">{active?.tag ?? "—"}</span>
        </h1>
        <span className="sr-only">Decide what's waiting on you: blockers, bugs, requests, collisions.</span>
        <button
          type="button"
          aria-label="How Triage works"
          aria-expanded={helpOpen}
          aria-controls="triage-help"
          onClick={() => setHelpOpen((o) => !o)}
          className="inline-flex h-5 w-5 flex-none items-center justify-center rounded-full text-faint-2 hover:text-fg focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
        >
          <Info size={13} aria-hidden="true" />
        </button>
        <div className="flex max-w-full flex-wrap gap-1" role="tablist" aria-label="Triage views"
          onKeyDown={(e) => {
            const focused = (e.target as HTMLElement).id.replace("triage-tab-", "");
            const i = VIEWS.findIndex((x) => x.id === focused);
            if (i < 0) return;
            const j = e.key === "ArrowRight" ? (i + 1) % VIEWS.length
              : e.key === "ArrowLeft" ? (i + VIEWS.length - 1) % VIEWS.length
              : e.key === "Home" ? 0 : e.key === "End" ? VIEWS.length - 1 : -1;
            if (j < 0) return;
            e.preventDefault();
            e.stopPropagation();
            setTab(VIEWS[j].id);
            setSelId(null);
            setPhonePane("list");
            document.getElementById(`triage-tab-${VIEWS[j].id}`)?.focus();
          }}>
          {VIEWS.map((t) => {
            const n = feedQ.data?.counts[t.id];
            const on = tab === t.id;
            return (
              <button
                key={t.id}
                id={`triage-tab-${t.id}`}
                role="tab"
                aria-selected={on}
                aria-controls="triage-panel"
                tabIndex={on ? 0 : -1}
                onClick={() => { setTab(t.id); setSelId(null); setPhonePane("list"); }}
                className={`flex h-[34px] items-center gap-1.5 rounded-md border px-3 text-[13px] ${
                  on ? "border-control bg-surface-3 font-semibold text-fg" : "border-transparent text-muted hover:text-fg-2"
                }`}
              >
                {t.label}
                <span className="font-mono text-[11.5px] text-faint-2">{n ?? "·"}</span>
              </button>
            );
          })}
        </div>
        <span className="flex-1" />
        <span className="flex max-w-full flex-wrap items-center gap-1.5 font-mono text-[11.5px] text-faint-2">
          <Kbd>J</Kbd><Kbd>K</Kbd> move · <Kbd>1–4</Kbd> views · <Kbd>A…H</Kbd> answer · <Kbd>C</Kbd> type an answer · <Kbd>⌫</Kbd> undo
        </span>
      </div>
      {helpOpen && (
        <div id="triage-help" role="note" className="border-b border-line bg-surface-2 px-5 py-2.5 text-[13px] leading-relaxed text-muted">
          One keyboard-driven queue across this project's blockers, bugs, requests and collisions. It opens on
          Needs you — what a person can act on now, in priority order. Number keys switch views, j and k move,
          Enter runs the primary action and Backspace undoes it. Clustering reasons over this project's code graph only — overlaps across repos
          are not computed — a shared package name is a galaxy edge, not a collision.
        </div>
      )}

      {failedSources.length > 0 && (
        <div role="alert" className="border-b border-st-review/30 bg-st-review/[0.07] px-6 py-2 text-small text-st-review">
          Did not answer: {failedSources.join(", ")}. Those rows are missing from this queue —
          it is not clear.
        </div>
      )}
      {notice && (
        <div role="status" data-testid="triage-notice" className="border-b border-line px-6 py-2 text-small text-muted">
          {notice}
        </div>
      )}
      {error && (
        <div role="alert" className="border-b border-st-blocked/30 bg-st-blocked/[0.07] px-6 py-2 text-small text-st-blocked">
          {error}
        </div>
      )}

      {asking && (
        <div role="alertdialog" aria-label="Same answer?" data-testid="says-same"
          className="flex items-center gap-3 border-b border-line px-6 py-2 text-small text-fg-2">
          <span className="min-w-0 flex-1">
            An agent recommended an answer, hidden until you answered. Do you say the same as the recommendation?
          </span>
          {([[true, "Yes, the same"], [false, "No, different"]] as const).map(([same, label]) => (
            <button key={label}
              onClick={() => { const a = asking; setAsking(null);
                void run({ key: "", label: "Send answer", answers: true, run: () => a.retry(same) }); }}
              className="rounded border border-control px-2 py-0.5 hover:bg-surface-3">
              {label}
            </button>
          ))}
        </div>
      )}

      {linkMissing && (
        <div role="status" className="border-b border-line px-6 py-2 text-small text-muted">
          {linked} is not waiting on a person any more.{" "}
          <Link className="text-accent underline-offset-2 hover:underline"
            to={sourceHref("decision", linked, tagFromPath(pathname)) ?? "/tracker"}>Open {linked}</Link>
        </div>
      )}

      {/* The list filters (the approved design): search, Kind, Work, Waiting, recommendation.
          "Clear filters" shows only while one is on. */}
      <div className="flex max-w-full flex-wrap items-center gap-2 px-6 pt-3 text-[13px] text-muted">
        <input
          type="search"
          aria-label="Search the queue"
          placeholder="Search id, title, text…"
          value={filters.text}
          onChange={(e) => setFilters((f) => ({ ...f, text: e.target.value }))}
          className="h-[34px] w-52 max-w-full rounded-md border border-control bg-surface px-2 text-[13px] text-fg placeholder:text-faint-2"
        />
        <label className="flex items-center gap-1">
          Kind
          <select aria-label="Kind" value={filters.kind}
            onChange={(e) => setFilters((f) => ({ ...f, kind: e.target.value }))}
            className="h-[34px] rounded-md border border-control bg-surface px-1.5 text-[13px] text-fg">
            <option value="any">Any</option>
            <option value="bug">Bug</option>
            <option value="feature">Feature</option>
            <option value="enhancement">Enhancement</option>
            <option value="feedback">Feedback</option>
            <option value="blocker">Blocker</option>
            <option value="collision">Collision</option>
            <option value="prd_link">PRD link</option>
            <option value="project_link">Project link</option>
            <option value="answered">Answered</option>
          </select>
        </label>
        <label className="flex items-center gap-1">
          Work
          <select aria-label="Work" value={filters.work}
            onChange={(e) => setFilters((f) => ({ ...f, work: e.target.value }))}
            className="h-[34px] rounded-md border border-control bg-surface px-1.5 text-[13px] text-fg">
            <option value="any">Any</option>
            <option value="feature">Feature</option>
            <option value="maintenance">Maintenance</option>
            <option value="not_filed">Not filed</option>
          </select>
        </label>
        <label className="flex items-center gap-1">
          Waiting
          <select aria-label="Waiting" value={filters.age}
            onChange={(e) => setFilters((f) => ({ ...f, age: e.target.value }))}
            className="h-[34px] rounded-md border border-control bg-surface px-1.5 text-[13px] text-fg">
            <option value="any">Any time</option>
            <option value="7d">Over 7 days</option>
            <option value="30d">Over 30 days</option>
          </select>
        </label>
        <button type="button" aria-pressed={filters.rec}
          onClick={() => setFilters((f) => ({ ...f, rec: !f.rec }))}
          className={`h-[34px] rounded-md border px-3 text-[13px] ${filters.rec ? "border-fg bg-surface-3 font-semibold text-fg" : "border-control bg-surface text-muted hover:text-fg"}`}>
          Has a recommendation
        </button>
        {activeFilters && (
          <button type="button" onClick={() => setFilters(NO_FILTERS)}
            className="h-[34px] rounded-md border border-control px-2 text-[13px] text-muted hover:text-fg">
            Clear filters
          </button>
        )}
        <span className="flex-1" />
        <button type="button" aria-expanded={settingsOpen} aria-controls="arbiter-settings"
          onClick={() => setSettingsOpen((o) => !o)}
          className="h-[34px] rounded-md border border-control bg-surface-2 px-3 text-[13px] text-fg-2 hover:text-fg">
          Arbiter settings · {arbiterQ.data ? (arbiterQ.data.on ? "on" : "off") : "…"} {settingsOpen ? "▾" : "▸"}
        </button>
      </div>

      {settingsOpen && projectId && (
        <div id="arbiter-settings" className="mx-6 mt-2 rounded-lg border border-line bg-surface px-3 py-2.5">
          <ArbiterSwitch projectId={projectId} />
          <RulingsSummary projectId={projectId} />
        </div>
      )}

      <div role="tabpanel" id="triage-panel" aria-labelledby={`triage-tab-${tab}`} className="flex min-h-0 flex-col lg:flex-1">
      {queueClear ? (
        <div className="min-h-0 flex-1 overflow-y-auto p-6 pt-3">
          <ClearCard processed={processed.length} />
          {processedCard}
        </div>
      ) : (
      <div data-testid="triage-split" className="mx-6 mb-6 mt-3 grid rounded-[13px] border border-line bg-surface max-md:flex-none lg:min-h-0 lg:flex-1 lg:grid-cols-[minmax(360px,1fr)_2fr] lg:grid-rows-[minmax(0,1fr)] lg:overflow-hidden">
        <div className={`flex min-w-0 flex-col border-b border-line lg:min-h-0 lg:overflow-hidden lg:border-b-0 lg:border-r ${detailOpen ? "max-md:hidden" : ""}`}>
          <div className="min-w-0 overflow-x-hidden lg:min-h-0 lg:flex-1 lg:overflow-y-auto" role="listbox" aria-label="Triage queue">
            {failedRead ? (
              <PlannerError message={FETCH_FAILED} onRetry={() => void feedQ.refetch()} />
            ) : loading ? (
              <div className="p-2">
                <TriageQueueSkeleton />
              </div>
            ) : shown.length === 0 ? (
              activeFilters ? (
                <div className="px-4 py-6 text-small text-muted" data-testid="filtered-empty">
                  No rows match the filters.{" "}
                  <button type="button" onClick={() => setFilters(NO_FILTERS)}
                    className="text-accent underline-offset-2 hover:underline">Clear filters</button>
                </div>
              ) : (
                <EmptyState tab={tab} partial={failedSources.length > 0} />
              )
            ) : (
              shown.map((r, i) => {
                const on = r.id === sel?.id;
                const tag = tagOf(r);
                const nextStep = leaving[r.id]?.ok ? "Answered" : (r.next_step ?? "Not recorded");
                const step = nextStep.trim().toLowerCase();
                const rank = r.rank_reason?.trim().toLowerCase() === step ? null : r.rank_reason;
                const meta = metaOf(r, step);
                // Needs you is grouped (the approved design); the server orders the rows, the
                // page names each group at its first row.
                const header = tab === "needs_you" && (i === 0 || shown[i - 1].group !== r.group)
                  ? NEEDS_YOU_GROUP_LABEL[r.group ?? "other"] : null;
                const groupCount = header ? shown.filter((x) => x.group === r.group).length : 0;
                return (
                  <Fragment key={r.id}>
                    {header && (
                      <div role="presentation" data-testid="needs-you-group"
                        className="px-3 pb-1 pt-2 font-mono text-[11.5px] font-semibold uppercase tracking-[0.07em] text-muted">
                        {header} · {groupCount}
                      </div>
                    )}
                    <div
                      role="option"
                      aria-selected={on}
                      onClick={() => { setSelId(r.id); setPhonePane("detail"); }}
                      className={`m-1.5 cursor-pointer relative rounded-lg border px-3 py-2 ${on ? "border-control bg-surface-3" : "border-transparent hover:bg-surface-2"}`}
                    >
                                      <div className="flex items-start gap-2.5">
                        <span className={`min-w-0 flex-1 text-lead font-medium leading-snug ${on ? "text-fg" : "text-fg-2"}`}>{rowTitle(r)}</span>
                        <span className="shrink-0 font-mono text-[11.5px] text-faint-2">{formatAge(r.age_seconds)}</span>
                      </div>
                      {/* The approved design's four lines: title and age (above); next step;
                          bot, type of work and PRD; id and why it is ranked here. Each is one
                          line of text, so it wraps as text and not as columns. */}
                      <div className="mt-0.5 text-[13px] text-fg-2" data-testid="row-next-step">
                        {leaving[r.id]?.ok ? <span className="text-st-done">{nextStep}</span> : r.view === "needs_you" ? <span className="text-st-review">{nextStep}</span> : nextStep}
                      </div>
                      <div className="mt-0.5 text-body text-muted" data-testid="row-work">
                        {r.agent?.model && (
                          <span className="mr-1.5 inline-block align-middle">
                            <TriageBot hop={on} move={askerMove(leaving[r.id]?.mode)}>
                              <ThemedAgentFace size={12} vendor={r.agent.vendor} model={r.agent.model} name={r.agent.id} eyes {...workFace(r.work)} />
                            </TriageBot>
                          </span>
                        )}
                        {WORK_WORD[r.work ?? ""] ?? "Not recorded"}
                        {r.prd ? ` · ${r.prd.title ? `${r.prd.id} — ${r.prd.title}` : r.prd.id}` : ""}
                        {r.outpost ? ` · ${r.outpost}` : ""}
                      </div>
                      <div className="mt-0.5 font-mono text-[11.5px] text-faint-2" data-testid="row-meta">
                        {tag.word.toLowerCase() !== step && <><span className={tag.text}>{tag.word}</span> · </>}
                        {r.id}
                        {rank ? ` · ${rank}` : ""}
                        {meta ? <> · {meta}</> : null}
                        {r.kind === "blocker" && r.nobody_alerted && <span className="text-st-blocked"> · nobody alerted</span>}
                        {r.kind === "blocker" && r.also_questions?.length ? " · + a question" : ""}
                      </div>
                    </div>
                  </Fragment>
                );
              })
            )}
          </div>

          {processedCard}
        </div>

        {sel && (
          <div data-testid="triage-detail-pane"
            className={`min-w-0 overflow-x-hidden overflow-y-auto max-md:min-h-[60vh] max-md:overflow-x-visible max-md:overflow-y-visible lg:min-h-0 lg:max-h-full ${detailOpen ? "" : "max-md:hidden"}`}>
            {decisionPending ? (
              <p data-testid="decision-refresh" className="px-4 py-5 text-small text-muted">Reading this question…</p>
            ) : (
              <TriageDetail row={sel} view={tab} actions={actions} onAction={trigger}
                arbiterNotComing={feedQ.data?.arbiter_not_coming ?? null} arbiterOff={arbiterQ.data ? !arbiterQ.data.on : undefined}
                leaving={leaving[sel.id]?.mode} onPlaying={setPlaying}
                onAnswerText={(t) => void run(answerTextAction(sel, t))}
                onOpenRow={(id) => { setTab("all"); setFilters(NO_FILTERS); setSelId(id); setPhonePane("detail"); }}
                onBack={() => setPhonePane("list")} />
            )}
          </div>
        )}
      </div>
      )}
      </div>

      {confirming?.asksReason && (
        <ReasonDialog action={confirming} onCancel={() => setConfirming(null)}
          onSend={(reason) => void run(confirming, reason)} />
      )}
      {confirming && !confirming.asksReason && (
        <div role="dialog" aria-modal="true" aria-label={`Confirm ${confirming.label}`}
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50">
          <div className="w-[380px] rounded-[13px] border border-line-2 bg-surface-2 p-5">
            <div className="text-lead font-semibold">{confirming.label}?</div>
            <p className="mt-2 text-small leading-relaxed text-muted">{confirming.confirm}</p>
            <div className="mt-4 flex justify-end gap-2">
              <button onClick={() => setConfirming(null)}
                className="h-7 rounded-md border border-control px-3 text-small text-muted hover:text-fg">
                Cancel <kbd className="font-mono">esc</kbd>
              </button>
              <button autoFocus onClick={() => void run(confirming)}
                className="h-7 rounded-md bg-accent px-3 text-small font-semibold text-bg">
                {confirming.label} <kbd className="font-mono">↵</kbd>
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

/** The confirm dialog for an action that needs a reason: an empty one is not sent. */
function ReasonDialog({ action, onCancel, onSend }: {
  action: TriageAction;
  onCancel: () => void;
  onSend: (reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const [err, setErr] = useState(false);
  const send = () => (reason.trim() ? onSend(reason.trim()) : setErr(true));
  return (
    <div role="dialog" aria-modal="true" aria-label={`Confirm ${action.label}`}
      // The page's key handler ignores text fields, so Escape is handled here.
      onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); onCancel(); } }}
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50">
      <div className="w-[380px] rounded-[13px] border border-line-2 bg-surface-2 p-5">
        <div className="text-lead font-semibold">{action.label}?</div>
        <p className="mt-2 text-small leading-relaxed text-muted">{action.confirm}</p>
        <label htmlFor="triage-reason" className="mt-3 block font-mono text-[11.5px] uppercase tracking-[0.07em] text-faint-2">
          Reason
        </label>
        <textarea
          id="triage-reason"
          autoFocus
          rows={3}
          value={reason}
          onChange={(e) => { setReason(e.target.value); setErr(false); }}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } }}
          className="mt-1 w-full rounded-md border border-control bg-surface px-2 py-1.5 text-small text-fg"
        />
        {err && <div role="alert" className="mt-1 text-small text-st-blocked">Type a reason first. The requester sees it.</div>}
        <div className="mt-4 flex justify-end gap-2">
          <button onClick={onCancel}
            className="h-7 rounded-md border border-control px-3 text-small text-muted hover:text-fg">
            Cancel <kbd className="font-mono">esc</kbd>
          </button>
          <button onClick={send} className="h-7 rounded-md bg-accent px-3 text-small font-semibold text-bg">
            {action.label} <kbd className="font-mono">↵</kbd>
          </button>
        </div>
      </div>
    </div>
  );
}

const TRIAGE_QUEUE_EMPTY =
  "Everything reported has been triaged. Not the same as nothing having been reported — history lives in the tracker.";

function EmptyState({ tab, partial }: { tab: string; partial: boolean }) {
  if (tab === "needs_you") {
    return (
      <p className="px-4 py-6 text-small text-muted">
        Nothing needs you right now. Work waiting on other agents is in the other views.
      </p>
    );
  }
  if (tab === "waiting") {
    return <p className="px-4 py-6 text-small text-muted">Nothing is waiting on other work.</p>;
  }
  if (tab === "no_reason") {
    return <p className="px-4 py-6 text-small text-muted">No blocked ticket is without a recorded reason.</p>;
  }
  if (partial) {
    return (
      <div className="px-4 py-8 text-center">
        <div className="text-[13px] font-semibold text-fg-2">Nothing to show</div>
        <p className="mx-auto mt-1.5 max-w-[34ch] text-[11.5px] leading-relaxed text-muted">
          Some sources did not answer, so this is not a clear queue.
        </p>
      </div>
    );
  }
  return null;
}

function ClearCard({ processed }: { processed: number }) {
  return (
    <div className="flex max-w-[720px] items-center gap-4 rounded-[13px] border border-st-done/30 bg-st-done/[0.07] px-5 py-4">
      <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-st-done/40 text-st-done" aria-hidden>
        ✓
      </div>
      <div className="min-w-0">
        <div className="text-[13px] font-semibold text-st-done">Triage clear</div>
        <p className="mt-1 text-[11.5px] leading-relaxed text-st-done/80">
          {processed
            ? `You processed ${processed} this session. Nothing else is waiting.`
            : TRIAGE_QUEUE_EMPTY}
        </p>
      </div>
    </div>
  );
}

function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="rounded border border-control bg-surface-3 px-1 font-mono text-small text-muted">{children}</kbd>;
}
